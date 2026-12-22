"""TLC slot-limit error (`TlcNumberExceedLimit`) store upgrade, persistence & downgrade rejection.

Covers nervosnetwork/fiber#1904 (`mig_20261221_tlc_error_code.rs`, DB version 20261221000001).
"""

import hashlib
import logging
import socket
from tempfile import TemporaryDirectory
import time

from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient
from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    get_channel,
    start_with_confirm,
)
from framework.test_fiber import FiberConfigPath

from ._helpers import MigrationFiberTest, read_node_log, start_blocking

LOGGER = logging.getLogger(__name__)
CKB = 100_000_000
DIRECT_SLOT_LIMIT_ERRORS = (
    "TlcNumberExceedLimit",
    "The tlc number exceed limit of this channel",
)


def _sha256_hex(preimage_hex: str) -> str:
    raw = bytes.fromhex(preimage_hex.replace("0x", ""))
    return "0x" + hashlib.sha256(raw).hexdigest()


def _single_try_client(fiber) -> FiberRPCClient:
    client = FiberRPCClient(fiber.client.url)
    client.try_count = 1
    client.timeout = 10
    return client


def _wait_p2p_port_bindable(fiber, timeout: int = 90):
    p2p_port = int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", p2p_port))
                return
            except OSError:
                time.sleep(0.5)
    raise TimeoutError(f"P2P port {p2p_port} still busy after {timeout}s")


def _active_tlcs(channel: dict) -> list[dict]:
    return [
        tlc
        for tlc in channel.get("pending_tlcs", [])
        if "Remove" not in str(tlc.get("status", ""))
    ]


def _wait_active_tlc_count(fiber, channel_id: str, expected: int, timeout: int = 60):
    deadline = time.monotonic() + timeout
    last_count = None
    while time.monotonic() < deadline:
        ch = get_channel(fiber, channel_id)
        last_count = len(_active_tlcs(ch))
        if last_count == expected:
            return ch
        time.sleep(0.3)
    raise TimeoutError(
        f"channel {channel_id} on port {fiber.rpc_port} stayed at "
        f"{last_count} active TLCs (expected {expected}) after {timeout}s"
    )


def _wait_no_pending_channels(fiber, timeout: int = 30):
    deadline = time.monotonic() + timeout
    last_pending = None
    while time.monotonic() < deadline:
        last_pending = _single_try_client(fiber).list_channels({"only_pending": True})[
            "channels"
        ]
        if not last_pending:
            return
        time.sleep(0.5)
    raise AssertionError(
        f"unexpected pending channels on port {fiber.rpc_port}: {last_pending}"
    )


def _assert_channel_state(
    fiber,
    channel_id: str,
    *,
    expected_local: int,
    expected_offered: int,
    expected_received: int,
    expected_active_tlcs: int,
):
    ch = get_channel(fiber, channel_id)
    assert ch["state"]["state_name"] == "ChannelReady", ch
    assert ch.get("shutdown_transaction_hash") is None, ch
    assert ch.get("failure_detail") is None, ch
    assert int(ch["local_balance"], 16) == expected_local, ch
    assert int(ch["offered_tlc_balance"], 16) == expected_offered, ch
    assert int(ch["received_tlc_balance"], 16) == expected_received, ch
    assert len(_active_tlcs(ch)) == expected_active_tlcs, ch
    return ch


class TestTlcNumberExceedLimitMigration(MigrationFiberTest):
    """Store upgrade (`V0101_DEV -> CURRENT_DEV`), restart persistence, and downgrade rejection."""

    start_fiber_config = {
        "fiber_auto_accept_channel_ckb_funding_amount": 0,
    }

    def _accept_channel_with_retry(
        self, acceptor, accept_params: dict, timeout: int = 20
    ):
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            try:
                return _single_try_client(acceptor).accept_channel(accept_params)
            except Exception as exc:
                last_err = exc
                time.sleep(0.3)
        raise AssertionError(f"accept_channel failed after {timeout}s: {last_err}")

    # TEST-MAP: TLCLIM-11
    def test_tlc_slot_limit_upgrade_restart_persistence_and_downgrade_rejection(self):
        """
        1. 用 V0101_DEV 启动 node_a 与 node_b，建立上限为 2 的公开 V2 通道并在旧库上产生 1 笔满槽失败支付记录。
        2. 停机备份后经 CURRENT_DEV 预检并原地升级迁移至 20261221000001，验证旧失败记录与原通道完整保留。
        3. 在 CURRENT_DEV 上占满 2 个槽位产生新的槽位上限失败记录，重启 node_a 确认无二次迁移、记录持久化不变且释放槽位后 2 CKB 支付成功。
        4. 停机后尝试用旧版 V0101_DEV 打开已升级目录，验证以非零退出码干净拒绝且明确报告数据库版本过新。
        """
        # 1. 拓扑：node_a (V0101_DEV) --(500 CKB / 50 CKB, public, b_max=2)--> node_b (V0101_DEV)。
        node_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_a.connect_peer(node_b)
        time.sleep(0.5)
        temp = node_a.get_client().open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
            }
        )
        self._accept_channel_with_retry(
            node_b,
            {
                "temporary_channel_id": temp["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
            },
        )
        channel_id = self.wait_for_channel_state(
            node_a.get_client(), node_b.get_pubkey(), "ChannelReady", 120
        )
        self.wait_for_channel_state(
            node_b.get_client(),
            node_a.get_pubkey(),
            "ChannelReady",
            120,
            channel_id=channel_id,
        )
        self.wait_graph_channels_sync(node_a, 1)

        old_holds = []
        for idx in range(2):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = node_b.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-11 old hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            node_a.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(node_b, ph, "Received", 60, 0.5)
            self.wait_payment_state(node_a, ph, "Inflight", 60, 0.5)
            old_holds.append((ph, pre))

        old_fail_inv = node_b.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-11 pre-upgrade failed payment",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        old_fail_hash = old_fail_inv["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": old_fail_inv["invoice_address"]})
        self.wait_payment_state(node_a, old_fail_hash, "Failed", 60, 0.5)
        old_fail_before = _single_try_client(node_a).get_payment(
            {"payment_hash": old_fail_hash}
        )
        assert old_fail_before["status"] == "Failed", old_fail_before
        assert old_fail_before.get("failed_error"), old_fail_before

        for ph, pre in old_holds:
            node_b.get_client().settle_invoice(
                {"payment_hash": ph, "payment_preimage": pre}
            )
            self.wait_payment_state(node_a, ph, "Success", 60, 0.5)
        self.wait_channel_tlcs_settled(node_a, channel_id, timeout=60)
        self.wait_channel_tlcs_settled(node_b, channel_id, timeout=60)
        snap_a = get_channel(node_a, channel_id)
        snap_b = get_channel(node_b, channel_id)

        # 2. 停机备份后用 CURRENT_DEV 预检并原地升级迁移至 20261221000001。
        node_a.stop()
        time.sleep(1)
        node_b.stop()
        _wait_p2p_port_bindable(node_a)
        _wait_p2p_port_bindable(node_b)
        with TemporaryDirectory(prefix="tlclim-11-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            mig_a = migrate_stopped_store(node_a, FiberConfigPath.CURRENT_DEV)
            mig_b = migrate_stopped_store(node_b, FiberConfigPath.CURRENT_DEV)
        for mig_log in (mig_a, mig_b):
            assert b"20261221000001" in mig_log, mig_log[-3000:]
            assert b"Migration complete" in mig_log, mig_log[-3000:]

        node_a.connect_peer(node_b)
        self.wait_for_channel_state(
            node_a.get_client(),
            node_b.get_pubkey(),
            "ChannelReady",
            120,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            node_b.get_client(),
            node_a.get_pubkey(),
            "ChannelReady",
            120,
            channel_id=channel_id,
        )
        assert (
            get_channel(node_a, channel_id)["channel_outpoint"]
            == snap_a["channel_outpoint"]
        )
        assert (
            get_channel(node_b, channel_id)["channel_outpoint"]
            == snap_b["channel_outpoint"]
        )
        _wait_no_pending_channels(node_a)
        _wait_no_pending_channels(node_b)
        _assert_channel_state(
            node_a,
            channel_id,
            expected_local=int(snap_a["local_balance"], 16),
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )
        _assert_channel_state(
            node_b,
            channel_id,
            expected_local=int(snap_b["local_balance"], 16),
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )

        old_fail_after = _single_try_client(node_a).get_payment(
            {"payment_hash": old_fail_hash}
        )
        assert old_fail_after["status"] == "Failed", old_fail_after
        assert old_fail_after["failed_error"] == old_fail_before["failed_error"], (
            old_fail_before,
            old_fail_after,
        )

        # 3. 在 CURRENT_DEV 上触发槽位上限失败记录，重启 node_a 核对持久化及释放后大额支付恢复。
        new_holds = []
        for idx in range(2):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = node_b.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-11 new hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            node_a.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(node_b, ph, "Received", 60, 0.5)
            self.wait_payment_state(node_a, ph, "Inflight", 60, 0.5)
            new_holds.append((ph, pre))

        slot_inv = node_b.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-11 new slot limit fail",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        slot_hash = slot_inv["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": slot_inv["invoice_address"]})
        self.wait_payment_state(node_a, slot_hash, "Failed", 60, 0.5)
        slot_before_restart = _single_try_client(node_a).get_payment(
            {"payment_hash": slot_hash}
        )
        assert any(
            token in str(slot_before_restart.get("failed_error") or "")
            for token in DIRECT_SLOT_LIMIT_ERRORS
        ), slot_before_restart

        node_a.stop()
        _wait_p2p_port_bindable(node_a)
        log_before_restart = len(read_node_log(node_a))
        start_with_confirm(node_a, confirm="n", fnn_log_level="info", timeout=90)
        second_boot_log = read_node_log(node_a)[log_before_restart:]
        assert "Database migration required" not in second_boot_log, second_boot_log[
            -2000:
        ]

        node_a.connect_peer(node_b)
        self.wait_for_channel_state(
            node_a.get_client(),
            node_b.get_pubkey(),
            "ChannelReady",
            60,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            node_b.get_client(),
            node_a.get_pubkey(),
            "ChannelReady",
            60,
            channel_id=channel_id,
        )
        _wait_no_pending_channels(node_a)
        _wait_no_pending_channels(node_b)
        slot_after_restart = _single_try_client(node_a).get_payment(
            {"payment_hash": slot_hash}
        )
        assert slot_after_restart["status"] == "Failed", slot_after_restart
        assert (
            slot_after_restart["failed_error"] == slot_before_restart["failed_error"]
        ), (slot_before_restart, slot_after_restart)

        node_b.get_client().settle_invoice(
            {"payment_hash": new_holds[0][0], "payment_preimage": new_holds[0][1]}
        )
        self.wait_payment_state(node_a, new_holds[0][0], "Success", 60, 0.5)
        self.wait_invoice_state(node_b, new_holds[0][0], "Paid", 60, 0.5)
        _wait_active_tlc_count(node_a, channel_id, 1, timeout=60)
        _wait_active_tlc_count(node_b, channel_id, 1, timeout=60)

        post_inv = node_b.get_client().new_invoice(
            {
                "amount": hex(2 * CKB),
                "currency": "Fibd",
                "description": "tlclim-11 post-restart 2ckb",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        post_hash = post_inv["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": post_inv["invoice_address"]})
        self.wait_payment_state(node_a, post_hash, "Success", 60, 0.5)
        self.wait_invoice_state(node_b, post_hash, "Paid", 60, 0.5)
        _wait_active_tlc_count(node_a, channel_id, 1, timeout=60)
        _wait_active_tlc_count(node_b, channel_id, 1, timeout=60)
        _wait_no_pending_channels(node_a)
        _wait_no_pending_channels(node_b)
        _assert_channel_state(
            node_a,
            channel_id,
            expected_local=int(snap_a["local_balance"], 16) - 3 * CKB,
            expected_offered=1 * CKB,
            expected_received=0,
            expected_active_tlcs=1,
        )
        _assert_channel_state(
            node_b,
            channel_id,
            expected_local=int(snap_b["local_balance"], 16) + 3 * CKB,
            expected_offered=0,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )

        # 4. 停机后验证旧版 V0101_DEV 拒绝 20261221000001 新库并报数据库版本过新，且已升级通道库不被破坏。
        # (a) 全新 CURRENT_DEV 节点落盘 20261221000001 后用 V0101_DEV 启动，验证明确报 DatabaseTooNew 诊断。
        node_fresh = self.start_new_fiber(
            self.generate_account(1000), fiber_version=FiberConfigPath.CURRENT_DEV
        )
        node_fresh.stop()
        _wait_p2p_port_bindable(node_fresh)
        fresh_log_offset = len(read_node_log(node_fresh))
        node_fresh.fiber_config_enum = FiberConfigPath.V0101_DEV
        fresh_exit_code, fresh_output = start_blocking(
            node_fresh, confirm="y", timeout=60
        )
        fresh_diag = fresh_output + "\n" + read_node_log(node_fresh)[fresh_log_offset:]
        LOGGER.info(
            "[OBS TLCLIM-11] fresh_downgrade rc=%s diag=%r",
            fresh_exit_code,
            fresh_output.strip(),
        )
        assert (
            fresh_exit_code != 0
        ), "older binary must refuse to start on 20261221000001 store"
        assert "20261221000001" in fresh_diag and (
            "newer" in fresh_diag.lower() or "too new" in fresh_diag.lower()
        ), f"expected DatabaseTooNew diagnostic for 20261221000001, got:\n{fresh_diag[-2000:]}"

        # (b) 已升级且含活跃通道的 node_a 目录同样被 V0101_DEV 拒绝，随后 CURRENT_DEV 仍能干净重开。
        node_a.stop()
        _wait_p2p_port_bindable(node_a)
        node_a_log_offset = len(read_node_log(node_a))
        node_a.fiber_config_enum = FiberConfigPath.V0101_DEV
        exit_code, output = start_blocking(node_a, confirm="y", timeout=60)
        downgrade_diag = output + "\n" + read_node_log(node_a)[node_a_log_offset:]
        LOGGER.info(
            "[OBS TLCLIM-11] upgraded_channel_downgrade rc=%s diag=%r",
            exit_code,
            output.strip(),
        )
        assert (
            exit_code != 0
        ), "older binary must refuse to start on upgraded 20261221000001 store"
        assert (
            downgrade_diag.strip()
        ), "expected non-empty downgrade rejection diagnostic"

        node_a.fiber_config_enum = FiberConfigPath.CURRENT_DEV
        _wait_p2p_port_bindable(node_a)
        start_with_confirm(node_a, confirm="n", fnn_log_level="info", timeout=90)
        node_a.connect_peer(node_b)
        self.wait_for_channel_state(
            node_a.get_client(),
            node_b.get_pubkey(),
            "ChannelReady",
            60,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            node_b.get_client(),
            node_a.get_pubkey(),
            "ChannelReady",
            60,
            channel_id=channel_id,
        )
        _wait_no_pending_channels(node_a)
        _wait_no_pending_channels(node_b)
        _assert_channel_state(
            node_a,
            channel_id,
            expected_local=int(snap_a["local_balance"], 16) - 3 * CKB,
            expected_offered=1 * CKB,
            expected_received=0,
            expected_active_tlcs=1,
        )
        _assert_channel_state(
            node_b,
            channel_id,
            expected_local=int(snap_b["local_balance"], 16) + 3 * CKB,
            expected_offered=0,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )
        assert (
            _single_try_client(node_a).get_payment({"payment_hash": slot_hash})[
                "failed_error"
            ]
            == slot_before_restart["failed_error"]
        )
