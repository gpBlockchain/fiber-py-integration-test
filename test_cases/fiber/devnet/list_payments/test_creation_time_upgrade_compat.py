"""nervosnetwork/fiber#1945: v0.11.0-rc3 原地升级迁移与回滚保护、v0.9.1 过旧库版本提示及新旧节点混跑互通回归。"""

import os
from pathlib import Path
import socket
import subprocess
import time

from framework.basic_fiber import FiberTest
from framework.helper.fiber_ops import (
    FiberExitedBeforeRpc,
    calculate_payment_hash,
    start_with_confirm,
)
from framework.test_fiber import Fiber, FiberConfigPath
from framework.util import get_project_root

CKB = 100_000_000
HOLD_FINAL_EXPIRY_DELTA = 16 * 60 * 60 * 1000


def _wait_p2p_port_bindable(fiber, timeout=75):
    """等待停机节点的 P2P 监听端口退出 TIME_WAIT 并可重新绑定。"""
    p2p_port = int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", p2p_port))
                return
            except OSError:
                pass
        time.sleep(0.5)
    raise TimeoutError(f"P2P port {p2p_port} not bindable within {timeout}s")


def _run_fnn_cmd(fiber, binary_enum, extra_args=(), stdin_text=None, timeout=60):
    """以运维方式执行指定版本 fnn 二进制并返回 CompletedProcess。"""
    bin_path = Path(get_project_root()) / binary_enum.fiber_bin_path
    cmd = [
        str(bin_path),
        "-c",
        fiber.fiber_config_path,
        "-d",
        fiber.tmp_path,
        *extra_args,
    ]
    return subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        env={**os.environ, "FIBER_SECRET_KEY_PASSWORD": "password0", **fiber.extra_env},
        timeout=timeout,
    )


class TestListCreationTimeUpgradeCompat(FiberTest):
    """验证旧版原地升级回填创建时间索引、旧版回滚拒绝、v0.9.1 过旧库提示及新旧节点混跑互通。"""

    fiber_version = FiberConfigPath.V0110_RC3_DEV

    def setup_method(self, method):
        offset = 200
        self.fiber1_rpc_port = FiberTest.fiber1_rpc_port + offset
        self.fiber1_p2p_port = FiberTest.fiber1_p2p_port + offset
        self.fiber2_rpc_port = FiberTest.fiber2_rpc_port + offset
        self.fiber2_p2p_port = FiberTest.fiber2_p2p_port + offset
        super().setup_method(method)

    # TEST-MAP: LIST-TIME-08
    def test_in_place_upgrade_migration_rollback_and_too_old_db(self):
        """
        1. 用升级前旧版节点（v0.11.0-rc3）建立双节点通道并写入全 5 态发票（含 Received 持单）及 Success / Inflight 支付，停机前记录完整快照。
        2. 切至 CURRENT_DEV 依次执行 --check-validate、拒绝确认（n）中止、确认（y）原地升级，验证两节点历史发票与支付按创建时间完整回填且既有持单可正常结清，升级后 --check-validate 通过。
        3. 停机后尝试用 v0.11.0-rc3 回滚启动已迁移目录，确认明确报数据库版本过新（20261230000001）并拒绝启动。
        4. 另起一对低于 INIT_DB_VERSION 的 v0.9.1 节点写入历史支付后停机，验证 CURRENT_DEV 在 --check-validate 与启动时均明确报版本过旧（需先升级至 20260925120000）而非解码崩溃。
        """
        # 1. 拓扑：sender(fiber1, v0.11.0-rc3) --(500 CKB, 公开)--> receiver(fiber2, v0.11.0-rc3)
        self.open_channel(
            self.fiber1,
            self.fiber2,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()

        pre_paid = self.generate_random_preimage()
        inv_paid = receiver.new_invoice(
            {
                "amount": hex(1_000_000),
                "currency": "Fibd",
                "payment_preimage": pre_paid,
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )
        sender.send_payment({"invoice": inv_paid["invoice_address"]})
        self.wait_payment_state(
            self.fiber1, inv_paid["invoice"]["data"]["payment_hash"], "Success", 60
        )
        time.sleep(0.025)

        receiver.new_invoice(
            {
                "amount": hex(1_000_000),
                "currency": "Fibd",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )
        time.sleep(0.025)

        inv_cancel = receiver.new_invoice(
            {
                "amount": hex(1_000_000),
                "currency": "Fibd",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )
        receiver.cancel_invoice(
            {"payment_hash": inv_cancel["invoice"]["data"]["payment_hash"]}
        )
        time.sleep(0.025)

        receiver.new_invoice(
            {
                "amount": hex(1_000_000),
                "currency": "Fibd",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "expiry": hex(1),
            }
        )
        time.sleep(2.0)

        hold_pre = self.generate_random_preimage()
        hold_hash = calculate_payment_hash(hold_pre, "sha256")
        inv_hold = receiver.new_invoice(
            {
                "amount": hex(2_000_000),
                "currency": "Fibd",
                "payment_hash": hold_hash,
                "hash_algorithm": "sha256",
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "expiry": hex(3600),
            }
        )
        sender.send_payment({"invoice": inv_hold["invoice_address"]})
        self.wait_invoice_state(self.fiber2, hold_hash, "Received", 60, 1)
        self.wait_payment_state(self.fiber1, hold_hash, "Inflight", 60)

        pre_invs = {
            x["invoice"]["data"]["payment_hash"]: int(
                x["invoice"]["data"]["timestamp"], 16
            )
            for x in receiver.list_invoices({"limit": hex(100)})["invoices"]
        }
        pre_pays = {
            x["payment_hash"]: int(x["created_at"], 16)
            for x in sender.list_payments({"limit": hex(100)})["payments"]
        }
        assert len(pre_invs) == 5
        assert len(pre_pays) >= 2

        self.fiber1.stop()
        self.fiber2.stop()
        _wait_p2p_port_bindable(self.fiber1)
        _wait_p2p_port_bindable(self.fiber2)

        # 2. CURRENT_DEV 预检、拒绝中止、确认升级回填索引、结清旧持单及升级后预检。
        chk_pre = _run_fnn_cmd(
            self.fiber2, FiberConfigPath.CURRENT_DEV, ("--check-validate",)
        )
        assert chk_pre.returncode == 0, chk_pre.stdout + chk_pre.stderr

        self.fiber2.fiber_config_enum = FiberConfigPath.CURRENT_DEV
        declined = False
        try:
            start_with_confirm(self.fiber2, confirm="n", timeout=30)
        except FiberExitedBeforeRpc as exc:
            declined = exc.returncode != 0 and "cancelled" in str(exc).lower()
        assert declined, "declining migration confirmation must abort cleanly"

        self.fiber1.fiber_config_enum = FiberConfigPath.CURRENT_DEV
        start_with_confirm(self.fiber1, confirm="y", timeout=90)
        start_with_confirm(self.fiber2, confirm="y", timeout=90)
        self.fiber1.connect_peer(self.fiber2)
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )

        got_invs = [
            x["invoice"]["data"]["payment_hash"]
            for x in self.fiber2.get_client().list_invoices({"limit": hex(100)})[
                "invoices"
            ]
        ]
        got_pays = [
            x["payment_hash"]
            for x in self.fiber1.get_client().list_payments({"limit": hex(100)})[
                "payments"
            ]
        ]
        expected_invs = [
            k
            for k, _ in sorted(
                pre_invs.items(), key=lambda kv: (kv[1], kv[0]), reverse=True
            )
        ]
        expected_pays = [
            k
            for k, _ in sorted(
                pre_pays.items(), key=lambda kv: (kv[1], kv[0]), reverse=True
            )
        ]
        assert got_invs == expected_invs
        assert got_pays == expected_pays

        self.fiber2.get_client().settle_invoice(
            {"payment_hash": hold_hash, "payment_preimage": hold_pre}
        )
        self.wait_invoice_state(self.fiber2, hold_hash, "Paid", 60, 1)
        self.wait_payment_state(self.fiber1, hold_hash, "Success", 60)

        self.fiber2.stop()
        _wait_p2p_port_bindable(self.fiber2)
        chk_post = _run_fnn_cmd(
            self.fiber2, FiberConfigPath.CURRENT_DEV, ("--check-validate",)
        )
        assert chk_post.returncode == 0, chk_post.stdout + chk_post.stderr

        # 3. 回滚保护：用 v0.11.0-rc3 启动已迁移目录必须报 DatabaseTooNew。
        self.fiber2.fiber_config_enum = FiberConfigPath.V0110_RC3_DEV
        rollback_rejected = False
        try:
            start_with_confirm(self.fiber2, confirm="y", timeout=30)
        except FiberExitedBeforeRpc as exc:
            err_msg = str(exc).lower()
            rollback_rejected = (
                exc.returncode != 0
                and "20261230000001" in err_msg
                and "newer" in err_msg
            )
        assert rollback_rejected, "old binary must reject migrated DB (DatabaseTooNew)"

        # 4. 低于 INIT_DB_VERSION 的 v0.9.1 含历史支付数据目录必须明确报版本过旧，而非解码崩溃。
        v091_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V091_DEV
        )
        v091_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V091_DEV
        )
        v091_a.connect_peer(v091_b)
        self.open_channel(v091_a, v091_b, 500 * CKB, 0, other_config={"public": True})
        self.send_invoice_payment(v091_a, v091_b, 2_000_000)
        v091_a.stop()
        v091_b.stop()
        _wait_p2p_port_bindable(v091_a)

        old_chk = _run_fnn_cmd(
            v091_a, FiberConfigPath.CURRENT_DEV, ("--check-validate",)
        )
        old_chk_out = (old_chk.stdout + "\n" + old_chk.stderr).lower()
        assert old_chk.returncode != 0
        assert "unsupported database version" in old_chk_out, old_chk_out

        old_start = _run_fnn_cmd(
            v091_a, FiberConfigPath.CURRENT_DEV, stdin_text="y\n", timeout=30
        )
        old_start_out = (old_start.stdout + "\n" + old_start.stderr).lower()
        assert old_start.returncode != 0
        assert (
            "too old" in old_start_out and "20260925120000" in old_start_out
        ), old_start_out

    # TEST-MAP: LIST-TIME-10
    def test_mixed_version_bidirectional_and_hold_interop(self):
        """
        1. 启动旧版（v0.11.0-rc3）与新版（CURRENT_DEV）混合双节点并建立双边余额通道。
        2. 执行双向普通发票付款、持单发票付款与结算，以及失败后同哈希重试付款。
        3. 验证新版节点 list_invoices 与 list_payments 准确反映全部往来单据与终态。
        """
        # 1. 拓扑：old_peer(fiber1, v0.11.0-rc3) <--(500/200 CKB, 公开)--> new_peer(CURRENT_DEV)
        new_peer = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.CURRENT_DEV
        )
        self.fiber1.connect_peer(new_peer)
        self.open_channel(
            self.fiber1,
            new_peer,
            500 * CKB,
            200 * CKB,
            other_config={"public": True},
        )

        # 2. 双向普通付款 + 持单结算 + 失败后同哈希重试
        p_old_to_new = self.send_invoice_payment(self.fiber1, new_peer, 5_000_000)
        p_new_to_old = self.send_invoice_payment(new_peer, self.fiber1, 3_000_000)

        hold_pre = self.generate_random_preimage()
        hold_hash = calculate_payment_hash(hold_pre, "sha256")
        hold_inv = new_peer.get_client().new_invoice(
            {
                "amount": hex(2_000_000),
                "currency": "Fibd",
                "payment_hash": hold_hash,
                "hash_algorithm": "sha256",
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "expiry": hex(3600),
            }
        )
        self.fiber1.get_client().send_payment({"invoice": hold_inv["invoice_address"]})
        self.wait_invoice_state(new_peer, hold_hash, "Received", 60, 1)
        new_peer.get_client().settle_invoice(
            {"payment_hash": hold_hash, "payment_preimage": hold_pre}
        )
        self.wait_invoice_state(new_peer, hold_hash, "Paid", 60, 1)
        self.wait_payment_state(self.fiber1, hold_hash, "Success", 60)

        retry_pre = self.generate_random_preimage()
        retry_hash = calculate_payment_hash(retry_pre, "sha256")
        retry_inv = self.fiber1.get_client().new_invoice(
            {
                "amount": hex(2_000_000),
                "currency": "Fibd",
                "payment_preimage": retry_pre,
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )
        new_peer.get_client().send_payment(
            {
                "target_pubkey": self.fiber1.get_pubkey(),
                "amount": hex(1),
                "payment_hash": retry_hash,
            }
        )
        self.wait_payment_state(new_peer, retry_hash, "Failed", 60)
        time.sleep(0.05)
        new_peer.get_client().send_payment({"invoice": retry_inv["invoice_address"]})
        self.wait_payment_state(new_peer, retry_hash, "Success", 60)

        # 3. 验证新版节点列表准确记录所有发票与支付（且重试支付仅出现 1 次且为 Success）。
        new_paid_invs = {
            x["invoice"]["data"]["payment_hash"]
            for x in new_peer.get_client().list_invoices(
                {"statuses": ["Paid"], "limit": hex(50)}
            )["invoices"]
        }
        assert {p_old_to_new, hold_hash}.issubset(new_paid_invs)

        new_pays = new_peer.get_client().list_payments(
            {"statuses": ["Success"], "limit": hex(50)}
        )["payments"]
        new_pay_hashes = [p["payment_hash"] for p in new_pays]
        assert p_new_to_old in new_pay_hashes
        assert new_pay_hashes.count(retry_hash) == 1
