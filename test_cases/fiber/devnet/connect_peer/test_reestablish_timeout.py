"""CURRENT_DEV 对迁移或新建 V2 通道的重连超时、恢复及资金回收；跳过的 08 保留 Legacy 路径。"""

from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
from pathlib import Path
import re
import secrets
import shutil
import socket
import time

import pytest
from parameterized import parameterized

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB, DEFAULT_MIN_LEDGER_DEPOSIT_CKB
from framework.helper.channel_settlement import (
    commitment_hash_without_deps,
    unpack_channel_outpoint,
)
from framework.helper.channel_upgrade import state_flags
from framework.helper.fiber_ops import consistent_backup, start_with_confirm
from framework.helper.settlement_witness import (
    SettlementWitness,
    assert_commitment_args,
)
from framework.test_fiber import FiberConfigPath
from framework.util import get_project_root
from test_cases.fiber.devnet.compatibility.contract_upgrade_support import (
    tlc_is_terminal,
)

ROOT = Path(get_project_root())
CKB = 100_000_000


def starts_on(build, **node_config):
    """选择 A、B 第一次启动的版本；不替代测试方法中的实际升级操作。"""

    def mark(method):
        method.initial_fiber_version = build
        method.node_config = node_config
        return method

    return mark


class TestReestablishTimeout(FiberTest):
    fiber_version = FiberConfigPath.V091_DEV
    tmp_path_name = "tmp-reestablish-timeout"
    # 长时间观察同一条链；避免其他默认 devnet 在观察窗口中途复用绑定端口。
    ckb_rpc_port, ckb_p2p_port = 44091, 44092
    fiber1_rpc_port, fiber1_p2p_port = 44101, 44102
    fiber2_rpc_port, fiber2_p2p_port = 44103, 44104
    extra_fiber_rpc_port, extra_fiber_p2p_port = 44105, 44106
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 2}

    @classmethod
    def setup_class(cls):
        assert not (ROOT / cls.tmp_path_name).exists(), "保留并检查已有测试目录"
        for port in (
            cls.ckb_rpc_port,
            cls.ckb_p2p_port,
            cls.fiber1_rpc_port,
            cls.fiber1_p2p_port,
            cls.fiber2_rpc_port,
            cls.fiber2_p2p_port,
            cls.extra_fiber_rpc_port,
            cls.extra_fiber_p2p_port,
        ):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        super().setup_class()

    def setup_method(self, method):
        self.fiber_version = getattr(
            method, "initial_fiber_version", self.fiber_version
        )
        self.start_fiber_config = {
            **self.start_fiber_config,
            **getattr(method, "node_config", {}),
        }
        try:
            super().setup_method(method)
            self.ckb = self.node.getClient()
            self.ckb.try_count, self.ckb.timeout = 1, 120
            self.pubkeys = [f.get_pubkey() for f in self.fibers]
            self.locks = [
                self.get_account_script(f.account_private) for f in self.fibers
            ]
            for fiber in self.fibers:
                fiber.get_client().try_count = 1
                fiber.get_client().timeout = 10
            self.backups = ROOT / self.tmp_path_name / "case-backups"
            self.backups.mkdir()
            self.udt = None
            self.amount = 0
        except Exception:
            for fiber in reversed(getattr(self, "fibers", [])):
                fiber.stop()
                fiber.clean()
            raise

    def teardown_method(self, method):
        for fiber in reversed(self.fibers):
            fiber.stop()
            fiber.clean()
        shutil.rmtree(self.backups)

    @classmethod
    def teardown_class(cls):
        super().teardown_class()
        shutil.rmtree(ROOT / cls.tmp_path_name, ignore_errors=True)

    # TEST-MAP: PR1711-01
    @parameterized.expand([("ckb",), ("udt",)])
    @starts_on(FiberConfigPath.V0101_DEV)
    def test_lost_peer_closes_only_its_channel(self, asset):
        """
        1. v0.10.1 的 A–B 建公开 V2 通道并双向付款。
        2. CURRENT_DEV 接管原库再双向付款；另建 A–C 健康 CKB 通道。
        3. B 同身份丢库重连；在 A–C 双向付款时独立观察 A 花费原 funding 的时间。
        4. 从 A 的实际链上所得核对本金、资产和手续费，再验证健康通道。
        """
        # 1. 拓扑：B — A — C。先开 A 出资的 A–B，再由已升级的 A 开 A–C。
        owner, peer = self.fiber1, self.fiber2
        unit = 100_000_000  # CKB 用 Shannon；测试 UDT 的付款也按最小单位传入。
        self.udt = (
            self.get_account_udt_script(owner.account_private)
            if asset == "udt"
            else None
        )
        config = {"public": True}
        if self.udt:
            # open_channel 默认把 CKB 预留加到 funding_amount；代币出资单独指定。
            config["funding_amount"] = hex(500 * unit)
        self.channel_id = self.open_channel(
            owner,
            peer,
            fiber1_balance=500 * unit,
            fiber2_balance=0,
            udt=self.udt,
            other_config=config,
        )
        self.expected = [
            int(
                self.wait_channel_tlcs_settled(f, self.channel_id, timeout=120)[
                    "local_balance"
                ],
                16,
            )
            for f in (owner, peer)
        ]
        self._pay_between(owner, peer, 100 * unit, self.udt)
        self._pay_between(peer, owner, unit, self.udt)
        self.expected[0] -= 99 * unit
        self.expected[1] += 99 * unit
        self._assert_balances()
        self.funding_point = unpack_channel_outpoint(
            self._channel(owner)["channel_outpoint"]
        )
        assert self.funding_point["index"] == "0x0"
        self.funding = self.ckb.get_transaction(self.funding_point["tx_hash"])[
            "transaction"
        ]
        assert self.funding["outputs"][0]["type"] == self.udt

        # 2. 两端换当前版本，升级前后的往返均走原通道；健康 C 也是当前版本。
        self._upgrade_channel_peers(FiberConfigPath.CURRENT_DEV)
        self._pay_between(owner, peer, unit, self.udt)
        self.wait_channel_tlcs_settled(
            owner,
            self.channel_id,
            timeout=120,
            expected_local_balance=self.expected[0] - unit,
        )
        self._pay_between(peer, owner, unit, self.udt)
        self._assert_balances()
        self.latest_commitment = self._channel(owner)[
            "latest_commitment_transaction_hash"
        ]
        assert self.latest_commitment

        healthy = self.start_new_fiber(
            self.generate_account(1000), fiber_version=FiberConfigPath.CURRENT_DEV
        )
        healthy.get_client().try_count, healthy.get_client().timeout = 1, 10
        healthy_id = self.open_channel(
            owner,
            healthy,
            fiber1_balance=300 * CKB,
            fiber2_balance=0,
            udt=None,
            other_config={"public": True},
        )
        assert (
            self._channel(owner, healthy_id)["channel_outpoint"]
            != self._channel(owner)["channel_outpoint"]
        )
        self._pay_between(owner, healthy, 5 * CKB)
        healthy_balances = [
            int(
                self.wait_channel_tlcs_settled(f, healthy_id, timeout=120)[
                    "local_balance"
                ],
                16,
            )
            for f in (owner, healthy)
        ]

        # 3. 只移走 B 的通道库；从双方确认重连起算，健康付款不阻塞按秒查链。
        self._lose_peer_data()
        self.wallet_before = self._wallet_assets()
        started = self._start_peer()
        assert (
            unpack_channel_outpoint(self._channel(owner)["channel_outpoint"])
            == self.funding_point
        )
        self._assert_unspent()

        def observe_broadcast():
            commitment = self._wait_auto_close(started, maximum=390)
            return commitment, time.monotonic()

        def pay_both_ways():
            for sender, receiver, delta in ((owner, healthy, CKB), (healthy, owner, 0)):
                self._pay_between(sender, receiver, CKB)
                for node, expected in (
                    (owner, healthy_balances[0] - delta),
                    (healthy, healthy_balances[1] + delta),
                ):
                    self.wait_channel_tlcs_settled(
                        node, healthy_id, timeout=120, expected_local_balance=expected
                    )

        with ThreadPoolExecutor(max_workers=1) as observer:
            closed = observer.submit(observe_broadcast)
            while not closed.done():
                pay_both_ways()
                wait([closed], timeout=30)
            commitment, observed_at = closed.result()

        # 4. v1 是全哈希的链上布局，不是对端的协议版本；660 秒从观察到广播起算。
        self._check_funds(commitment, observed_at + 660, layout="v1")
        pay_both_ways()

    # TEST-MAP: PR1711-02
    @starts_on(FiberConfigPath.V0101_DEV)
    def test_offline_time_is_excluded_from_cumulative_reconnect(self):
        """
        1. A–B 的旧 V2 升级后仍可双向付款；空库 B 重连 150 秒。
        2. B 停机 390 秒，原 funding 保持未花费。
        3. 再连后只补足累计在线窗口；A 在链上收回本金。
        """
        # 1. A 出资 500 CKB 的公开 A–B；同一原库在新旧版本都双向付款。
        owner, peer = self.fiber1, self.fiber2
        self.channel_id = self.open_channel(
            owner, peer, 500 * CKB, 0, other_config={"public": True}
        )
        self._record_open_funding()
        self._pay_on_channel(owner, peer, 100 * CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._upgrade_channel_peers(FiberConfigPath.CURRENT_DEV)
        self._pay_on_channel(owner, peer, CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._lose_peer_data()
        self.wallet_before = self._wallet_assets()
        first_connected = self._start_peer()
        self._observe(150, connected=True)
        first_online = time.monotonic() - first_connected
        assert 150 <= first_online < 290, first_online

        # 2. A 不重启；不把停止、离线和启动耗时计入在线时间。
        self._stop_peer()
        self._observe(390, connected=False)

        # 3. 对第二次连接只给剩余时间；按原 funding 的实际消费判断。
        reconnected = self._start_peer()
        commitment = self._wait_auto_close(
            reconnected, minimum=290 - first_online, maximum=390 - first_online
        )
        observed = time.monotonic()
        print(f"累计在线：{first_online:.2f} + {observed-reconnected:.2f} 秒")
        self._check_funds(commitment, observed + 660, layout="v1")

    # TEST-MAP: PR1711-03
    @starts_on(FiberConfigPath.V0101_DEV)
    def test_local_restart_preserves_channel_and_starts_new_window(self):
        """
        1. A–B 的旧 V2 升级后，空库 B 在线 150 秒，原通道未关。
        2. A 正常重启，确认原身份、通道、账本及承诺，双方重新连上。
        3. 从本次重连起 290–390 秒观察原 funding 消费，并核对 A 本金只退一次。
        """
        # 1. 公开 A–B，无在途款；升级前后都在原通道上支付。
        owner, peer = self.fiber1, self.fiber2
        self.channel_id = self.open_channel(
            owner, peer, 500 * CKB, 0, other_config={"public": True}
        )
        self._record_open_funding()
        self._pay_on_channel(owner, peer, 100 * CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._upgrade_channel_peers(FiberConfigPath.CURRENT_DEV)
        self._pay_on_channel(owner, peer, CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._lose_peer_data()
        self.wallet_before = self._wallet_assets()
        self._start_peer()
        self._observe(150, connected=True)
        before = self._channel(owner)

        # 2. 不回滚目录。计时从双方重新确认连接起算，而不是从启动命令起算。
        owner.stop()
        owner.start(timeout=120)
        owner.connect_peer(peer)
        self._wait("A 重启后双方重连", self._connected)
        reconnected = time.monotonic()
        assert owner.get_pubkey() == self.pubkeys[0]
        assert (
            peer.get_client().list_channels({"include_closed": True})["channels"] == []
        )
        after = self._channel(owner)
        for key in (
            "channel_id",
            "channel_outpoint",
            "local_balance",
            "remote_balance",
            "latest_commitment_transaction_hash",
        ):
            assert after[key] == before[key], (key, before[key], after[key])
        self._assert_unspent()

        # 3. A 重启后是完整新窗口，不能沿用停机前的 150 秒。
        commitment = self._wait_auto_close(reconnected, maximum=390)
        self._check_funds(commitment, time.monotonic() + 660, layout="v1")

    # TEST-MAP: PR1711-04
    @starts_on(FiberConfigPath.V0101_DEV)
    def test_healthy_recovery_fulfills_hold_on_upgraded_v2(self):
        """
        1. A–B 的旧 V2 升级且双向可付，B→A 的一笔持单稳定 60 秒。
        2. B 完好离线 390 秒，再用原目录恢复，提交原像结算持单。
        3. 继续观察 390 秒不误关；双方余额只变一次，双向新付款成功。
        """
        # 1. A 出资 500 CKB；升级后 B 付给 A，A 暂不交原像。
        owner, peer = self.fiber1, self.fiber2
        self.channel_id = self.open_channel(
            owner, peer, 500 * CKB, 0, other_config={"public": True}
        )
        self._record_open_funding()
        self._pay_on_channel(owner, peer, 100 * CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._upgrade_channel_peers(FiberConfigPath.CURRENT_DEV)
        self._pay_on_channel(owner, peer, CKB)
        self._pay_on_channel(peer, owner, CKB)
        invoice = self._new_hold_invoice(owner, 2 * CKB + 17)
        payment = peer.get_client().send_payment(
            {
                "invoice": invoice,
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
                "timeout": hex(1800),
            }
        )
        self._wait_stable_hold(payment["payment_hash"])

        # 2. B 完好停机；同身份从原库重连，在原通道结算同一张发票。
        self._stop_peer()
        self._observe(390, connected=False)
        self._start_peer(empty=False)
        self._wait("原持单恢复", self._both_have_hold)
        owner.get_client().settle_invoice(
            {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
        )
        self._check_paid_hold()

        # 3. 等满一个误关窗口，再用同一通道双向付款并核对两端账本。
        self._observe(390, connected=True, state="ChannelReady")
        self._assert_balances()
        self._pay_on_channel(owner, peer, CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._assert_unspent()

    # TEST-MAP: PR1711-04
    @starts_on(FiberConfigPath.CURRENT_DEV)
    def test_healthy_recovery_fulfills_hold_without_force_close_v2(self):
        """
        1. 用两个 CURRENT_DEV 新建公开 V2 通道，B→A 的一笔持单稳定 60 秒。
        2. B 完好离线 390 秒，再用原目录恢复，提交原像结算持单。
        3. 继续观察 390 秒不误关；双方余额只变一次，双向新付款成功。
        """
        # 1. 新建 A–B，不走升级；与原库升级变体验证同一恢复行为。
        owner, peer = self.fiber1, self.fiber2
        self.channel_id = self.open_channel(
            owner, peer, 500 * CKB, 0, other_config={"public": True}
        )
        self._record_open_funding()
        self._pay_on_channel(owner, peer, 100 * CKB)
        self._pay_on_channel(peer, owner, CKB)
        invoice = self._new_hold_invoice(owner, 2 * CKB + 17)
        payment = peer.get_client().send_payment(
            {
                "invoice": invoice,
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
                "timeout": hex(1800),
            }
        )
        self._wait_stable_hold(payment["payment_hash"])

        # 2. B 完好停机；同身份从原库重连，在原通道结算同一张发票。
        self._stop_peer()
        self._observe(390, connected=False)
        self._start_peer(empty=False)
        self._wait("原持单恢复", self._both_have_hold)
        owner.get_client().settle_invoice(
            {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
        )
        self._check_paid_hold()

        # 3. 等满一个误关窗口，再用同一通道双向付款并核对两端账本。
        self._observe(390, connected=True, state="ChannelReady")
        self._assert_balances()
        self._pay_on_channel(owner, peer, CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._assert_unspent()

    # TEST-MAP: PR1711-05
    @parameterized.expand([("ckb",), ("udt",)])
    @starts_on(FiberConfigPath.V0101_DEV)
    def test_cooperative_close_with_lost_peer_recovers_hold(self, asset):
        """
        1. 旧 V2 的 A–B 升级，B→A 一笔 CKB 或 UDT 持单稳定 60 秒。
        2. A 请求合作关闭；双方都已收发 Shutdown 且仍在等原持单，再让 B 丢库重连。
        3. 观察原 funding 被自动强关消费后才交原像，核对本金、持单款、费用和发票。
        """
        # 1. A 出资的公开 A–B；UDT 的出资和付款按最小单位计，不混入 CKB 预留。
        owner, peer = self.fiber1, self.fiber2
        unit = 100_000_000
        config = {"public": True}
        if asset == "udt":
            self.udt = self.get_account_udt_script(owner.account_private)
            config["funding_amount"] = hex(500 * unit)
        self.channel_id = self.open_channel(
            owner, peer, 500 * unit, 0, udt=self.udt, other_config=config
        )
        self._record_open_funding()
        self._pay_on_channel(owner, peer, 100 * unit)
        self._pay_on_channel(peer, owner, unit)
        self._upgrade_channel_peers(FiberConfigPath.CURRENT_DEV)
        self._pay_on_channel(owner, peer, unit)
        self._pay_on_channel(peer, owner, unit)
        invoice = self._new_hold_invoice(owner, 2 * unit + 17)
        payment = peer.get_client().send_payment(
            {
                "invoice": invoice,
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
                "timeout": hex(1800),
            }
        )
        self._wait_stable_hold(payment["payment_hash"])

        # 2. 双方已交换 Shutdown，尚未在等交易上链；不是仅见本端 ShuttingDown。
        owner.get_client().shutdown_channel(
            {"channel_id": self.channel_id, "force": False}
        )
        self._wait("双方均已收发 Shutdown 且仍在等持单", self._both_waiting_for_hold)
        assert self._both_have_hold()
        assert (
            owner.get_client().get_invoice({"payment_hash": self.payment_hash})[
                "status"
            ]
            == "Received"
        )
        self._assert_unspent()
        self.latest_commitment = self._channel(owner)[
            "latest_commitment_transaction_hash"
        ]
        self._lose_peer_data()
        self.wallet_before = self._wallet_assets()
        reconnected = self._start_peer()

        # 3. 不手工强关；660 秒的资金期限从观察到广播起算，而不是从提交原像起算。
        commitment = self._wait_auto_close(reconnected, maximum=390)
        deadline = time.monotonic() + 660
        owner.get_client().settle_invoice(
            {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
        )
        self._check_funds(commitment, deadline, layout="v1")

    # TEST-MAP: PR1711-06
    @starts_on(FiberConfigPath.CURRENT_DEV, fiber_enable_admin_rpc=True)
    def test_old_directory_never_broadcasts_revoked_commitment(self):
        """
        1. 两个 CURRENT_DEV 节点建 V2 通道；A 正式备份后再付三笔，留存最新账本。
        2. B 离线时用 --restore 恢复 A，核对原通道已隔离，恢复的确实是旧承诺。
        3. 带最新账本的 B 重连 390 秒；区分 A 的发布尝试与 B 的合法关闭。
        4. 若 funding 始终未花，用 A 的最新原目录恢复原通道并双向付款。
        """
        # 1. A 出资的公开 CKB 通道；备份固定在三笔付款之前，之后不再更新。
        owner, peer = self.fiber1, self.fiber2
        self.channel_id = self.open_channel(
            owner, peer, 500 * CKB, 0, other_config={"public": True}
        )
        self._record_open_funding()
        self._pay_on_channel(owner, peer, 100 * CKB)
        self._pay_on_channel(peer, owner, CKB)
        old_a = self._channel(owner)["latest_commitment_transaction_hash"]
        checkpoint = shutil.copytree(
            consistent_backup(owner), self.backups / "a-old-checkpoint"
        )
        for _ in range(3):
            self._pay_on_channel(owner, peer, CKB)
        latest_a, latest_b = (
            channel["latest_commitment_transaction_hash"]
            for channel in self._channels()
        )
        assert old_a and latest_a and latest_b and old_a != latest_a
        latest_balance = self.expected.copy()

        # 2. B 保持离线，以免在检查恢复结果之前交换任何通道消息。
        self._stop_peer()
        log_paths = [Path(node.tmp_path) / "node.log" for node in (owner, peer)]
        offsets = [path.stat().st_size for path in log_paths]
        latest_dir = self.backups / "a-latest-directory"
        self.restore_fiber_from_backup(
            owner, checkpoint, self.backups / "a-keys", preserve_stopped_dir=latest_dir
        )
        assert not self._peer_present()
        assert owner.get_pubkey() == self.pubkeys[0]
        restored = self._channel(owner)
        assert (
            unpack_channel_outpoint(restored["channel_outpoint"]) == self.funding_point
        )
        assert restored["state"]["state_name"] == "Stale", restored
        assert restored["latest_commitment_transaction_hash"] == old_a != latest_a
        self._assert_unspent()

        # 3. B 用未替换的最新原库上线；即使 B 的交易先入池，也要看满观察窗口。
        connected_at = self._start_peer(empty=False)
        assert self._channel(peer)["latest_commitment_transaction_hash"] == latest_b
        peer_close = self._observe_restored_owner(
            connected_at, log_paths, offsets, latest_b
        )
        if peer_close is not None:
            return  # 已核实 B 最新承诺消费了原 funding，不再用关闭的通道付款。

        # 4. 本分支原 funding 仍 live；用干净停机留下的最新原目录校验账本及付款。
        owner.stop()
        shutil.move(owner.tmp_path, self.backups / "a-restored-after-observation")
        shutil.move(latest_dir, owner.tmp_path)
        owner.start(timeout=120)
        owner.connect_peer(peer)
        self._wait("最新副本恢复连接", self._connected)
        assert owner.get_pubkey() == self.pubkeys[0]
        assert (
            unpack_channel_outpoint(self._channel(owner)["channel_outpoint"])
            == self.funding_point
        )
        self.expected = latest_balance
        self._assert_balances()
        self._pay_on_channel(peer, owner, CKB)
        self._pay_on_channel(owner, peer, CKB)
        self._assert_unspent()

    # TEST-MAP: PR1711-07
    @starts_on(FiberConfigPath.V0101_DEV)
    def test_cli_restored_stale_channel_waits_without_force_close(self):
        """
        1. 升级 A–B 的旧 V2 并双向付款；B 离线，由当前 A 生成完整备份。
        2. 用当前 CLI 恢复 A，在 B 仍离线时核对原身份、原 funding 与 Stale。
        3. 同身份空库 B 重连，观察 390 秒，A 的 RPC 正常、原通道仍 Stale 且未花费。
        """
        # 1. 公开 A–B，备份来自升级后的最新目录，不用升级前的冷拷贝。
        owner, peer = self.fiber1, self.fiber2
        self.channel_id = self.open_channel(
            owner, peer, 500 * CKB, 0, other_config={"public": True}
        )
        self._record_open_funding()
        self._pay_on_channel(owner, peer, 100 * CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._upgrade_channel_peers(FiberConfigPath.CURRENT_DEV)
        self._pay_on_channel(owner, peer, CKB)
        self._pay_on_channel(peer, owner, CKB)
        self._stop_peer()
        owner.stop()
        backup_dir = Path(owner.tmp_path) / "fiber/backups"
        previous = set(backup_dir.glob("*"))
        owner.start(timeout=120)
        assert self._channel(owner)["channel_id"] == self.channel_id

        def new_complete_backup():
            return next(
                (
                    path
                    for path in sorted(set(backup_dir.glob("*")) - previous)
                    if all(
                        (path / name).is_file() for name in ("db/CURRENT", "sk", "key")
                    )
                ),
                None,
            )

        backup = self._wait(
            "本次启动后生成含库和两份密钥的完整备份", new_complete_backup
        )

        # 2. CLI 跟随 owner 正在使用的 CURRENT_DEV；空库对端还未上线。
        self.restore_fiber_from_backup(owner, backup, self.backups / "a-before-restore")
        assert not self._peer_present()
        assert owner.get_pubkey() == self.pubkeys[0]
        restored = self._channel(owner)
        assert restored["state"]["state_name"] == "Stale", restored
        assert (
            unpack_channel_outpoint(restored["channel_outpoint"]) == self.funding_point
        )
        self._assert_unspent()

        # 3. 双方确认重连后观察完整窗口；按原 ID 查询状态并在链和池中检查同一 outpoint。
        self._move_peer_store()
        self._start_peer()
        self._observe(390, connected=True, state="Stale")

    # TEST-MAP: PR1711-08
    @pytest.mark.skip(reason="反复重连会重置恢复计时，按用户要求暂时跳过")
    def test_inbound_settlement_exits_despite_repeated_reconnects(self):
        """
        1. 升级 Legacy CKB 通道，唯一 B→A 持单稳定 60 秒。
        2. B 保留身份丢库重连，A 提交原像；按 150＋150＋90 秒窗口反复重连。
        3. 累计在线 390 秒内须自动强关，随后 660 秒内核对本金和应收款到账。
        """
        # 1. 保留原先的累计期限要求。
        self._prepare_channel()
        self._hold_inbound()
        # 2. 离线暂停，后续窗口只补足累计 390 秒。
        self._lose_peer_data()
        self.wallet_before = self._wallet_assets()
        online = 0.0
        commitment = None
        for round_index, limit in enumerate((150, 300, 390)):
            self._start_peer()
            started = time.monotonic()
            if round_index == 0:
                self._settle_hold()
            commitment = self._observe(
                max(0, limit - online), connected=True, allow_close=True
            )
            elapsed = time.monotonic() - started
            assert elapsed < 300, "场景构造失败：单次连接达到完整超时"
            online += elapsed
            print(
                "reconnect window:",
                round_index + 1,
                "online:",
                elapsed,
                "total:",
                online,
            )
            if commitment or round_index == 2:
                break
            self._stop_peer()
            commitment = self._observe(10, connected=False, allow_close=True)
            if commitment:
                break
        # 3. 超时仍悬挂保持失败，不能用尾部长连接改判。
        assert commitment is not None, f"累计在线 {online:.2f}s 后仍未自动广播强关"
        assert online <= 392, online
        self._check_funds(commitment, time.monotonic() + 660)

    def _wait(self, description, observe, timeout=120):
        deadline = time.monotonic() + timeout
        while True:
            value = observe()
            if value:
                return value
            assert (
                time.monotonic() < deadline
            ), f"{description}，{timeout:.1f}s 超时：{value}"
            time.sleep(0.5)

    def _channel(self, fiber, channel_id=None):
        channel_id = channel_id or self.channel_id
        rows = fiber.get_client().list_channels({"include_closed": True})["channels"]
        return next(c for c in rows if c["channel_id"] == channel_id)

    def _channels(self):
        return [self._channel(f) for f in (self.fiber1, self.fiber2)]

    def _peer_present(self):
        return any(
            p["pubkey"] == self.pubkeys[1]
            for p in self.fiber1.get_client().list_peers()["peers"]
        )

    def _connected(self):
        return self._peer_present() and any(
            p["pubkey"] == self.pubkeys[0]
            for p in self.fiber2.get_client().list_peers()["peers"]
        )

    def _assert_balances(self):
        def balances_match():
            return all(
                c["state"]["state_name"] == "ChannelReady"
                and int(c["local_balance"], 16) == self.expected[i]
                and int(c["remote_balance"], 16) == self.expected[1 - i]
                and int(c["offered_tlc_balance"], 16) == 0
                and int(c["received_tlc_balance"], 16) == 0
                and not c["pending_tlcs"]
                for i, c in enumerate(self._channels())
            )

        self._wait("付款账本及 TLC 清空", balances_match, 120)

    def _record_open_funding(self):
        """只记录已开通的原 funding 和双方初始账本；不发起付款。"""
        rows = [
            self.wait_channel_tlcs_settled(f, self.channel_id, timeout=120)
            for f in (self.fiber1, self.fiber2)
        ]
        assert rows[0]["channel_outpoint"] == rows[1]["channel_outpoint"]
        self.expected = [int(row["local_balance"], 16) for row in rows]
        self.funding_point = unpack_channel_outpoint(rows[0]["channel_outpoint"])
        assert self.funding_point["index"] == "0x0"
        self.funding = self.ckb.get_transaction(self.funding_point["tx_hash"])[
            "transaction"
        ]
        assert self.funding["outputs"][0]["type"] == self.udt

    def _pay_on_channel(self, sender, receiver, amount):
        """单次真实付款，以已记录的余额加减；不重试被测付款。"""
        self._pay_between(sender, receiver, amount, self.udt)
        sender_index = 0 if sender is self.fiber1 else 1
        self.expected[sender_index] -= amount
        self.expected[1 - sender_index] += amount
        self._assert_balances()
        self.latest_commitment = self._channel(self.fiber1)[
            "latest_commitment_transaction_hash"
        ]
        assert self.latest_commitment

    def _pay(self, sender_index, amount):
        sender, receiver = (self.fiber1, self.fiber2)[sender_index], (
            self.fiber1,
            self.fiber2,
        )[1 - sender_index]
        self._pay_between(sender, receiver, amount, self.udt)
        self.expected[sender_index] -= amount
        self.expected[1 - sender_index] += amount
        self._assert_balances()

    def _pay_between(self, sender, receiver, amount, udt=None):
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_preimage": "0x" + secrets.token_hex(32),
                "hash_algorithm": "sha256",
                "final_expiry_delta": hex(86_400_000),
                "udt_type_script": udt,
            }
        )
        payment = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        self.wait_payment_state(sender, payment["payment_hash"], "Success", timeout=120)
        self.wait_invoice_state(receiver, payment["payment_hash"], "Paid", timeout=60)

    def _upgrade_channel_peers(self, target):
        """两端从停机备份的原目录升级；只核对原通道，不创建通道或付款。"""
        peers = (self.fiber1, self.fiber2)
        before = self._channels()
        for peer in peers:
            peer.stop()
        for peer in peers:
            shutil.copytree(peer.tmp_path, self.backups / str(peer.rpc_port))
            peer.fiber_config_enum = target
            start_with_confirm(peer, confirm="y", timeout=120)
        assert [peer.get_pubkey() for peer in peers] == self.pubkeys
        self.fiber1.connect_peer(self.fiber2)
        self._wait("升级后双方连接", self._connected)
        self._assert_balances()
        for old, new in zip(before, self._channels()):
            for key in (
                "channel_id",
                "channel_outpoint",
                "local_balance",
                "remote_balance",
                "latest_commitment_transaction_hash",
            ):
                assert old[key] == new[key], (key, old[key], new[key])

    def _prepare_channel(self, udt=False):
        self.udt = (
            self.get_account_udt_script(self.fiber1.account_private) if udt else None
        )
        if udt:
            self.fiber1.get_client().open_channel(
                {
                    "pubkey": self.pubkeys[1],
                    "funding_amount": hex(500 * CKB),
                    "funding_udt_type_script": self.udt,
                    "public": True,
                }
            )
            self.channel_id = self.wait_for_new_channel_state(
                self.fiber1.get_client(),
                self.pubkeys[1],
                "ChannelReady",
                set(),
                timeout=120,
            )
        else:
            self.channel_id = self.open_channel(self.fiber1, self.fiber2, 500 * CKB, 0)
        self._wait(
            "双方通道 Ready",
            lambda: all(
                c["state"]["state_name"] == "ChannelReady" for c in self._channels()
            ),
        )
        self.expected = [int(c["local_balance"], 16) for c in self._channels()]
        self._pay(0, 100 * CKB)
        self._pay(1, CKB)
        before = self._channels()
        point = bytes.fromhex(before[0]["channel_outpoint"][2:])
        self.funding_point = {
            "tx_hash": "0x" + point[:32].hex(),
            "index": hex(int.from_bytes(point[32:], "little")),
        }
        assert self.funding_point["index"] == "0x0"
        self.funding = self.ckb.get_transaction(self.funding_point["tx_hash"])[
            "transaction"
        ]
        if self.fiber_version == FiberConfigPath.V091_DEV:
            # v0.11 只支持 V2。用 v0.10.1 打开原 Legacy 库，保留资金和重连计时的旧协议语义。
            self._upgrade_channel_peers(FiberConfigPath.V0101_DEV)
            self._pay(0, CKB)
            self._pay(1, CKB)
        self.latest_commitment = self._channel(self.fiber1)[
            "latest_commitment_transaction_hash"
        ]

    def _new_hold_invoice(self, receiver, amount):
        self.amount = amount
        self.preimage = "0x" + secrets.token_hex(32)
        self.payment_hash = (
            "0x" + hashlib.sha256(bytes.fromhex(self.preimage[2:])).hexdigest()
        )
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "hash_algorithm": "sha256",
                "payment_hash": self.payment_hash,
                "expiry": hex(3600),
                "final_expiry_delta": hex(86_400_000),
                "udt_type_script": self.udt,
            }
        )
        return invoice["invoice_address"]

    def _both_have_hold(self):
        for channel, direction, offered, received in zip(
            self._channels(),
            ("Inbound", "Outbound"),
            (0, self.amount),
            (self.amount, 0),
        ):
            live = [tlc for tlc in channel["pending_tlcs"] if not tlc_is_terminal(tlc)]
            if len(live) != 1:
                return False
            tlc = live[0]
            if (
                tlc["payment_hash"] != self.payment_hash
                or int(tlc["amount"], 16) != self.amount
                or tlc["status"] != {direction: "Committed"}
                or int(channel["offered_tlc_balance"], 16) != offered
                or int(channel["received_tlc_balance"], 16) != received
            ):
                return False
            # 在途到期扣除链上安全窗口后，仍覆盖整个场景的墙钟上限。
            assert (
                int(tlc["expiry"], 16) - time.time() * 1000 - 9_660_000 > 28 * 60_000
            ), tlc
        return True

    def _wait_stable_hold(self, payment_hash):
        assert payment_hash == self.payment_hash
        self.wait_invoice_state(self.fiber1, payment_hash, "Received", timeout=60)
        self.wait_payment_state(self.fiber2, payment_hash, "Inflight", timeout=60)
        self._wait("双方承诺同一笔持单", self._both_have_hold)
        until = time.monotonic() + 60
        while True:
            assert self._both_have_hold(), self._channels()
            assert (
                self.fiber1.get_client().get_invoice({"payment_hash": payment_hash})[
                    "status"
                ]
                == "Received"
            )
            if time.monotonic() >= until:
                break
            time.sleep(min(1, max(0, until - time.monotonic())))
        self.latest_commitment = self._channel(self.fiber1)[
            "latest_commitment_transaction_hash"
        ]

    def _hold_inbound(self):
        # Legacy 08 保留原有的单笔入站持单步骤。
        invoice = self._new_hold_invoice(self.fiber1, 2 * CKB + 17)
        payment = self.fiber2.get_client().send_payment(
            {
                "invoice": invoice,
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
                "timeout": hex(1800),
            }
        )
        self._wait_stable_hold(payment["payment_hash"])

    def _settle_hold(self):
        self.fiber1.get_client().settle_invoice(
            {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
        )

    def _check_paid_hold(self):
        self.wait_invoice_state(self.fiber1, self.payment_hash, "Paid", timeout=120)
        self.wait_payment_state(self.fiber2, self.payment_hash, "Success", timeout=120)
        payment = self.fiber2.get_client().get_payment(
            {"payment_hash": self.payment_hash}
        )
        assert payment["payment_preimage"] == self.preimage
        self.expected[0] += self.amount
        self.expected[1] -= self.amount
        self._assert_balances()
        self._assert_unspent()

    def _both_waiting_for_hold(self):
        for channel in self._channels():
            flags = state_flags(channel)
            exchanged = {
                "OUR_SHUTDOWN_SENT",
                "THEIR_SHUTDOWN_SENT",
            } <= flags or "AWAITING_PENDING_TLCS" in flags
            if (
                channel["state"]["state_name"] != "ShuttingDown"
                or not exchanged
                or flags & {"DROPPING_PENDING", "WAITING_COMMITMENT_CONFIRMATION"}
            ):
                return False
        return True

    def _stop_peer(self):
        self.fiber2.stop()
        self._wait("A 观察到 B 离线", lambda: not self._peer_present(), 30)

    def _move_peer_store(self):
        shutil.move(
            str(Path(self.fiber2.tmp_path) / "fiber/store"),
            str(self.backups / "b-before-loss"),
        )

    def _lose_peer_data(self):
        self._stop_peer()
        self._move_peer_store()

    def _start_peer(self, empty=True):
        started = time.monotonic()
        self.fiber2.start(timeout=120)
        assert self.fiber2.get_pubkey() == self.pubkeys[1]
        self.fiber1.connect_peer(self.fiber2)
        self._wait(
            "双方恢复连接", self._connected, max(1, 120 - (time.monotonic() - started))
        )
        connected_at = time.monotonic()
        assert connected_at - started < 120
        assert (
            unpack_channel_outpoint(self._channel(self.fiber1)["channel_outpoint"])
            == self.funding_point
        )
        if empty:
            assert (
                self.fiber2.get_client().list_channels({"include_closed": True})[
                    "channels"
                ]
                == []
            )
        else:
            assert (
                unpack_channel_outpoint(self._channel(self.fiber2)["channel_outpoint"])
                == self.funding_point
            )
        return connected_at

    def _spender(self, previous):
        point = {"tx_hash": previous["hash"], "index": "0x0"}
        pool = self.ckb.get_raw_tx_pool()
        candidates = set(pool["pending"] + pool["proposed"])
        rows = self.ckb.get_transactions(
            {
                "script": previous["outputs"][0]["lock"],
                "script_type": "lock",
                "script_search_mode": "exact",
            },
            "asc",
            "0xff",
            None,
        )
        candidates.update(
            r["tx_hash"] for r in rows["objects"] if r["io_type"] == "input"
        )
        for tx_hash in candidates:
            result = self.ckb.get_transaction(tx_hash)
            if result and result["tx_status"]["status"] in (
                "pending",
                "proposed",
                "committed",
            ):
                tx = result["transaction"]
                if any(i["previous_output"] == point for i in tx["inputs"]):
                    return tx
        return None

    def _assert_unspent(self):
        assert self._spender(self.funding) is None, "原 funding 已有消费交易"
        assert (
            self.ckb.get_live_cell("0x0", self.funding["hash"], False)["status"]
            == "live"
        )

    def _observe(
        self, seconds, connected, state=None, allow_close=False, known_commitments=None
    ):
        deadline = time.monotonic() + seconds
        while True:
            commitment = self._spender(self.funding)
            if commitment:
                if allow_close:
                    return commitment
                matches = []
                if known_commitments:
                    packed = self.ckb.get_transaction(commitment["hash"], "0x0")[
                        "transaction"
                    ]
                    actual = commitment_hash_without_deps(packed)
                    matches = [
                        label
                        for label, value in known_commitments.items()
                        if value == actual
                    ]
                pytest.fail(
                    f"原 funding 在观察期被消费：{commitment['hash']}；匹配的已记录承诺：{matches}"
                )
            assert (
                self._connected() if connected else not self._peer_present()
            ), "观察窗口连接状态不符合前提"
            assert (
                self.ckb.get_live_cell("0x0", self.funding["hash"], False)["status"]
                == "live"
            )
            channel = self._channel(self.fiber1)
            if state:
                assert channel["state"]["state_name"] == state, channel
            if time.monotonic() >= deadline:
                return None
            time.sleep(max(0, min(1, deadline - time.monotonic())))

    def _observe_restored_owner(
        self, connected_at, log_paths, offsets, latest_peer_hash
    ):
        """观察满 390 秒；返回 B 最新承诺的实际 txid，未花费则返回 None。"""
        channel = self.channel_id.encode()

        def new_close_txids(log):
            # 日志可能正在追加；把最后一条不完整的行留给下次读取。
            while True:
                pos = log.tell()
                line = log.readline()
                if not line.endswith(b"\n"):
                    log.seek(pos)
                    return
                if channel in line and b"Broadcasting closing transaction" in line:
                    txid = re.search(rb"is closed Byte32\((0x[0-9a-f]{64})\)", line)
                    assert txid, line
                    yield txid[1].decode()

        deadline = connected_at + 390
        seen_peer = set()
        checked_spend = None
        with log_paths[0].open("rb") as a_log, log_paths[1].open("rb") as b_log:
            for log, offset in zip((a_log, b_log), offsets):
                log.seek(offset)
                assert any(
                    b"Starting node with git version" in line for line in log
                ), f"缺少本轮节点启动日志：{log.name}"
            while True:
                assert self._connected(), "观察期间 A 或 B 离线"
                spend = self._spender(self.funding)
                if (
                    spend is None
                    and self.ckb.get_live_cell("0x0", self.funding["hash"], False)[
                        "status"
                    ]
                    != "live"
                ):
                    # 链头与索引器可短暂不同步；未识别的消费不能当作保护成功。
                    spend = self._wait(
                        "索引原 funding 的消费", lambda: self._spender(self.funding), 10
                    )
                if spend is None:
                    assert checked_spend is None, "已观察到的 funding 消费消失"
                    assert self._channel(self.fiber1)["state"]["state_name"] == "Stale"
                elif checked_spend != spend["hash"]:
                    assert checked_spend is None, "原 funding 出现不同的消费交易"
                    packed = self.ckb.get_transaction(spend["hash"], "0x0")[
                        "transaction"
                    ]
                    assert (
                        commitment_hash_without_deps(packed) == latest_peer_hash
                    ), f"原 funding 消费不是事前记录的 B 最新承诺：{spend['hash']}"
                    checked_spend = spend["hash"]

                local = list(new_close_txids(a_log))
                assert not local, f"已隔离的 A 仍尝试广播关闭交易：{local}"
                seen_peer.update(new_close_txids(b_log))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    assert seen_peer == (
                        {checked_spend} if checked_spend else set()
                    ), f"B 的实际广播 {seen_peer} 与 funding 的消费 {checked_spend} 不符"
                    return checked_spend
                time.sleep(min(1, remaining))

    def _wait_auto_close(self, started, minimum=290, *, maximum=390):
        while True:
            assert self._connected(), "自动强关观察期间发生意外断连"
            commitment = self._spender(self.funding)
            elapsed = time.monotonic() - started
            if commitment:
                assert elapsed >= minimum, f"自动强关过早：{elapsed:.2f}s"
                assert elapsed <= maximum, f"自动强关超过观察上限：{elapsed:.2f}s"
                print(
                    "automatic close after:",
                    round(elapsed, 2),
                    "seconds",
                    commitment["hash"],
                )
                return commitment
            assert (
                elapsed < maximum
            ), f"本次在线 {elapsed:.2f}s（上限 {maximum:.2f}s）仍未自动广播强关：{self._channel(self.fiber1)}"
            # 过了下限即可合法消费：两个 RPC 之间恰好出块时，继续查实际的消费交易。
            if elapsed < minimum:
                status = self.ckb.get_live_cell("0x0", self.funding["hash"], False)[
                    "status"
                ]
                assert status == "live", (
                    f"{elapsed:.2f}s 未查到原 funding 的消费交易，"
                    f"但 get_live_cell 返回 {status}（预期 live）：{self.funding_point}"
                )
            time.sleep(min(1, max(0, maximum - elapsed)))

    def _wallet_assets(self):
        capacity = int(
            self.ckb.get_cells_capacity(
                {
                    "script": self.locks[0],
                    "script_type": "lock",
                    "script_search_mode": "exact",
                }
            )["capacity"],
            16,
        )
        tokens = (
            self.udtContract.balance(
                self.ckb, self.locks[0]["args"], self.locks[0]["args"]
            )
            if self.udt
            else 0
        )
        return capacity, tokens

    def _check_funds(self, commitment, deadline, *, layout="legacy"):
        self._wait(
            "承诺交易确认",
            lambda: self.ckb.get_transaction(commitment["hash"])["tx_status"]["status"]
            == "committed",
            max(1, deadline - time.monotonic()),
        )
        packed = self.ckb.get_transaction(commitment["hash"], "0x0")["transaction"]
        assert commitment_hash_without_deps(packed) == self.latest_commitment
        output = commitment["outputs"][0]
        assert (
            output["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            and output["type"] == self.udt
        )
        args = bytes.fromhex(output["lock"]["args"][2:])
        assert_commitment_args(args, layout, derived=False)
        # V2 通道使用全哈希的 v1 承诺锁布局；Legacy 的预留相差 1 CKB。
        reserve = (
            DEFAULT_MIN_LEDGER_DEPOSIT_CKB
            if layout == "legacy"
            else DEFAULT_MIN_DEPOSIT_CKB
        )
        commitment_fee = self.get_tx_message(commitment["hash"])["fee"]
        assert 0 < commitment_fee < 10_000
        principal = self.expected[0] + (0 if self.udt else reserve)
        claimed_principal, claimed_tlc = False, self.amount == 0
        total_fees = 0
        current = commitment
        while not (claimed_principal and claimed_tlc):
            # 通过公开 devnet 出块推进真实相对锁定期，不修改节点超时或系统时间。
            self.ckb.generate_epochs("0x2")
            tx = self._wait(
                "A 的链上资金兑现",
                lambda: self._spender(current),
                max(1, deadline - time.monotonic()),
            )
            self._wait(
                "结算交易确认",
                lambda: self.ckb.get_transaction(tx["hash"])["tx_status"]["status"]
                == "committed",
                max(1, deadline - time.monotonic()),
            )
            witness = SettlementWitness.from_hex(tx["witnesses"][0], version=layout)
            if self.amount == 0:
                witness.assert_pending_tlcs([])
            inputs = [
                self.ckb.get_transaction(i["previous_output"]["tx_hash"])[
                    "transaction"
                ]["outputs"][int(i["previous_output"]["index"], 16)]
                for i in tx["inputs"]
            ]
            assert tx["inputs"][0]["previous_output"] == {
                "tx_hash": current["hash"],
                "index": "0x0",
            }
            assert all(c["lock"] == self.locks[0] for c in inputs[1:])
            fee = sum(int(c["capacity"], 16) for c in inputs) - sum(
                int(c["capacity"], 16) for c in tx["outputs"]
            )
            assert 0 < fee < 10_000
            total_fees += fee
            released, principal_step = 0, False
            for unlock in witness.unlocks:
                if unlock.unlock_type < 0xFE:
                    assert not claimed_tlc
                    witness.assert_pending_tlcs([(self.payment_hash, self.amount)])
                    assert unlock.preimage == bytes.fromhex(self.preimage[2:])
                    assert witness.tlcs[unlock.unlock_type].amount == self.amount
                    claimed_tlc = True
                    released += self.amount
                else:
                    assert unlock.unlock_type == 0xFE and not claimed_principal
                    assert witness.remote_amount == principal
                    claimed_principal, principal_step = True, True
                    released += principal
            remaining = [
                c
                for c in tx["outputs"]
                if c["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            ]
            assert len(remaining) == 1 and tx["outputs"][0] == remaining[0]
            assert all(
                c["lock"] == self.locks[0] or c in remaining for c in tx["outputs"]
            )
            net_capacity = sum(
                int(c["capacity"], 16)
                for c in tx["outputs"]
                if c["lock"] == self.locks[0]
            ) - sum(int(c["capacity"], 16) for c in inputs[1:])
            if self.udt:
                occupied = (
                    8
                    + 32
                    + 1
                    + len(args)
                    + 32
                    + 1
                    + len(bytes.fromhex(self.udt["args"][2:]))
                    + 16
                ) * CKB
                capacity_release = (
                    int(current["outputs"][0]["capacity"], 16) - occupied
                    if principal_step
                    else 0
                )
                before_tokens = int.from_bytes(
                    bytes.fromhex(current["outputs_data"][0][2:]), "little"
                )
                after_tokens = int.from_bytes(
                    bytes.fromhex(tx["outputs_data"][0][2:]), "little"
                )
                assert before_tokens - after_tokens == released
                assert all(c["type"] in (None, self.udt) for c in inputs[1:])
                net_tokens = sum(
                    int.from_bytes(bytes.fromhex(d[2:]), "little")
                    for c, d in zip(tx["outputs"], tx["outputs_data"])
                    if c["lock"] == self.locks[0] and c["type"] == self.udt
                )
                for i, c in zip(tx["inputs"][1:], inputs[1:]):
                    if c["type"] == self.udt:
                        previous = self.ckb.get_transaction(
                            i["previous_output"]["tx_hash"]
                        )["transaction"]
                        net_tokens -= int.from_bytes(
                            bytes.fromhex(
                                previous["outputs_data"][
                                    int(i["previous_output"]["index"], 16)
                                ][2:]
                            ),
                            "little",
                        )
                assert net_tokens == released
            else:
                capacity_release = released
            assert net_capacity == capacity_release - fee, (
                net_capacity,
                capacity_release,
                fee,
            )
            assert (
                int(current["outputs"][0]["capacity"], 16)
                - int(remaining[0]["capacity"], 16)
                == capacity_release
            )
            print("settlement:", tx["hash"], "released:", released, "fee:", fee)
            current = tx
            assert time.monotonic() < deadline, "资金回收超出 660 秒"
        if self.udt:
            expected_capacity = (
                int(commitment["outputs"][0]["capacity"], 16) - occupied - total_fees
            )
            expected_tokens = self.expected[0] + self.amount
            assert (
                int.from_bytes(bytes.fromhex(current["outputs_data"][0][2:]), "little")
                == self.expected[1] - self.amount
            )
        else:
            expected_capacity, expected_tokens = principal + self.amount - total_fees, 0
            assert (
                int(current["outputs"][0]["capacity"], 16)
                == self.expected[1] - self.amount + reserve - commitment_fee
            )
        print(
            "wallet:",
            self.wallet_before,
            "current:",
            self._wallet_assets(),
            "expected delta:",
            (expected_capacity, expected_tokens),
        )
        self._wait(
            "A 钱包实际到账",
            lambda: tuple(
                a - b for a, b in zip(self._wallet_assets(), self.wallet_before)
            )
            == (expected_capacity, expected_tokens),
            max(1, deadline - time.monotonic()),
        )
        if self.amount:
            self._wait(
                "链上兑现后发票 Paid 且本方 TLC 终态",
                lambda: self.fiber1.get_client().get_invoice(
                    {"payment_hash": self.payment_hash}
                )["status"]
                == "Paid"
                and all(
                    tlc_is_terminal(t)
                    for t in self._channel(self.fiber1)["pending_tlcs"]
                ),
                max(1, deadline - time.monotonic()),
            )
        assert time.monotonic() <= deadline, "资金回收超出 660 秒"
