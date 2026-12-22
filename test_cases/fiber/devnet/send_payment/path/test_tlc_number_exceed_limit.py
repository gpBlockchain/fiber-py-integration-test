"""TLC in-flight slot limit error (`TlcNumberExceedLimit`) black-box regressions.

Covers nervosnetwork/fiber#1904 (fixes #1891): distinguishing full in-flight TLC
slots from liquidity failures without poisoning PaymentHistory.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import socket
import time

from framework.basic_fiber import FiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient

CKB = 100_000_000
DIRECT_SLOT_LIMIT_ERRORS = (
    "TlcNumberExceedLimit",
    "The tlc number exceed limit of this channel",
)


def _sha256_hex(preimage_hex: str) -> str:
    raw = bytes.fromhex(preimage_hex.replace("0x", ""))
    return "0x" + hashlib.sha256(raw).hexdigest()


def _calc_forward_fee(amount: int, fee_rate_millionths: int) -> int:
    return (amount * fee_rate_millionths + 999_999) // 1_000_000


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


def _get_channel(fiber, channel_id: str, *, include_closed: bool = True) -> dict:
    channels = _single_try_client(fiber).list_channels(
        {"include_closed": include_closed}
    )["channels"]
    for channel in channels:
        if channel["channel_id"] == channel_id:
            return channel
    raise AssertionError(f"channel {channel_id} not found on port {fiber.rpc_port}")


def _active_tlcs(channel: dict) -> list[dict]:
    return [
        tlc
        for tlc in channel.get("pending_tlcs", [])
        if "Remove" not in str(tlc.get("status", ""))
    ]


def _wait_channel_ready_both(node_a, node_b, before_ids: set[str], timeout: int = 120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chs_a = [
            c
            for c in _single_try_client(node_a).list_channels(
                {"pubkey": node_b.get_pubkey()}
            )["channels"]
            if c["channel_id"] not in before_ids
        ]
        chs_b = [
            c
            for c in _single_try_client(node_b).list_channels(
                {"pubkey": node_a.get_pubkey()}
            )["channels"]
            if c["channel_id"] not in before_ids
        ]
        if (
            chs_a
            and chs_b
            and chs_a[0]["state"]["state_name"] == "ChannelReady"
            and chs_b[0]["state"]["state_name"] == "ChannelReady"
        ):
            return chs_a[0]["channel_id"], chs_a[0]["channel_outpoint"]
        time.sleep(0.5)
    raise TimeoutError(
        f"new channel between {node_a.rpc_port} and {node_b.rpc_port} "
        f"did not reach ChannelReady within {timeout}s"
    )


def _wait_graph_ready(node, expected_channels: int, timeout: int = 60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        channels = _single_try_client(node).graph_channels({})["channels"]
        ready = [
            c
            for c in channels
            if c.get("update_info_of_node1") is not None
            and c.get("update_info_of_node2") is not None
        ]
        if len(ready) >= expected_channels:
            return ready
        time.sleep(0.5)
    raise TimeoutError(
        f"node {node.rpc_port} did not sync {expected_channels} channels "
        f"with both updates within {timeout}s"
    )


def _wait_active_tlc_count(fiber, channel_id: str, expected: int, timeout: int = 60):
    deadline = time.monotonic() + timeout
    last_count = None
    while time.monotonic() < deadline:
        channel = _get_channel(fiber, channel_id, include_closed=False)
        last_count = len(_active_tlcs(channel))
        if last_count == expected:
            return channel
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


def _count_log_occurrences(fiber, needle: str) -> int:
    log_path = Path(fiber.tmp_path) / "node.log"
    if not log_path.exists():
        return 0
    return log_path.read_text(errors="replace").count(needle)


def _wait_log_contains(fiber, needle: str, timeout: int = 15):
    log_path = Path(fiber.tmp_path) / "node.log"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log_path.exists() and needle in log_path.read_text(errors="replace"):
            return
        time.sleep(0.3)
    tail = (
        log_path.read_text(errors="replace")[-2000:]
        if log_path.exists()
        else "<missing>"
    )
    raise AssertionError(
        f"expected {needle!r} in {log_path} within {timeout}s; tail:\n{tail}"
    )


def _assert_direct_slot_limit_error(failed_error: str | None):
    text = str(failed_error or "")
    assert any(
        token in text for token in DIRECT_SLOT_LIMIT_ERRORS
    ), f"expected direct slot-limit error, got: {text!r}"
    assert "no path found" not in text.lower(), f"masked as no path found: {text!r}"
    assert (
        "Failed to build enough routes for MPP payment" not in text
    ), f"masked as MPP route failure: {text!r}"


def _assert_channel_healthy(
    fiber,
    channel_id: str,
    *,
    expected_local: int | None = None,
    expected_offered: int | None = None,
    expected_received: int | None = None,
    expected_active_tlcs: int | None = None,
):
    channel = _get_channel(fiber, channel_id, include_closed=True)
    assert channel["state"]["state_name"] == "ChannelReady", channel
    assert channel.get("shutdown_transaction_hash") is None, channel
    assert channel.get("failure_detail") is None, channel
    if expected_local is not None:
        assert int(channel["local_balance"], 16) == expected_local, channel
    if expected_offered is not None:
        assert int(channel["offered_tlc_balance"], 16) == expected_offered, channel
    if expected_received is not None:
        assert int(channel["received_tlc_balance"], 16) == expected_received, channel
    if expected_active_tlcs is not None:
        assert len(_active_tlcs(channel)) == expected_active_tlcs, channel
    return channel


class TestTlcNumberExceedLimit(FiberTest):
    """Per-method isolated FiberTest suite for TLC slot-limit behaviors.

    Uses `FiberTest` (fresh per-method Fiber data dirs) because every case tests
    clean-slate `PaymentHistory` behavior, custom per-channel `max_tlc_number_in_flight`,
    125-slot saturation, restarts, or channel shutdown that must not leak channels
    or routing history across test methods.
    """

    start_fiber_config = {
        "fiber_auto_accept_channel_ckb_funding_amount": 0,
    }
    _port_offset = 0

    def setup_method(self, method):
        bump = TestTlcNumberExceedLimit._port_offset * 10
        TestTlcNumberExceedLimit._port_offset += 1
        self.fiber1_rpc_port = FiberTest.fiber1_rpc_port + bump
        self.fiber1_p2p_port = FiberTest.fiber1_p2p_port + bump
        self.fiber2_rpc_port = FiberTest.fiber2_rpc_port + bump
        self.fiber2_p2p_port = FiberTest.fiber2_p2p_port + bump
        self.extra_fiber_rpc_port = FiberTest.extra_fiber_rpc_port + bump
        self.extra_fiber_p2p_port = FiberTest.extra_fiber_p2p_port + bump
        super().setup_method(method)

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

    # TEST-MAP: TLCLIM-01
    def test_direct_tlc_slot_limit_does_not_poison_history(self):
        """
        1. 建立直连公开通道 sender -> receiver（receiver 上限 2），用 2 笔 1 CKB 持单占满槽位。
        2. 发送第 3 笔 1 CKB 普通发票，验证失败原因为槽位上限而非无路径，双端状态与余额未受损。
        3. 结算第 1 笔持单释放 1 个槽位后，不重启直接发 2 CKB 普通发票并核对双端余额守恒。
        """
        # 1. 拓扑：sender --(500 CKB / 50 CKB, public, receiver max_tlc=2)--> receiver。
        sender, receiver = self.fiber1, self.fiber2
        before_ids = {
            c["channel_id"]
            for c in _single_try_client(sender).list_channels(
                {"pubkey": receiver.get_pubkey(), "include_closed": True}
            )["channels"]
        }
        temp = sender.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            receiver,
            {
                "temporary_channel_id": temp["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        channel_id, _ = _wait_channel_ready_both(sender, receiver, before_ids)
        _wait_graph_ready(sender, 1)

        snap_sender = _get_channel(sender, channel_id)
        snap_receiver = _get_channel(receiver, channel_id)
        init_sender_bal = int(snap_sender["local_balance"], 16)
        init_receiver_bal = int(snap_receiver["local_balance"], 16)

        holds = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-01 hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sent = sender.get_client().send_payment({"invoice": inv["invoice_address"]})
            assert sent["payment_hash"] == payment_hash
            self.wait_invoice_state(receiver, payment_hash, "Received", 60, 0.5)
            self.wait_payment_state(sender, payment_hash, "Inflight", 60, 0.5)
            holds.append((payment_hash, preimage))
        _wait_active_tlc_count(sender, channel_id, 2)
        _wait_active_tlc_count(receiver, channel_id, 2)

        # 2. 发送第 3 笔 1 CKB 支付，断言明确报槽位上限，双端无扣款与无关闭。
        blocked_preimage = self.generate_random_preimage()
        blocked_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-01 blocked 1ckb",
                "payment_preimage": blocked_preimage,
                "hash_algorithm": "sha256",
            }
        )
        blocked_hash = blocked_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": blocked_inv["invoice_address"]})
        self.wait_payment_state(sender, blocked_hash, "Failed", 60, 0.5)
        blocked_res = _single_try_client(sender).get_payment(
            {"payment_hash": blocked_hash}
        )
        _assert_direct_slot_limit_error(blocked_res.get("failed_error"))
        assert (
            _single_try_client(receiver).get_invoice({"payment_hash": blocked_hash})[
                "status"
            ]
            == "Open"
        )

        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)
        _assert_channel_healthy(
            sender,
            channel_id,
            expected_local=init_sender_bal,
            expected_offered=2 * CKB,
            expected_received=0,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            receiver,
            channel_id,
            expected_local=init_receiver_bal,
            expected_offered=0,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )

        # 3. 结算第 1 笔持单释放槽位，不重启直接发送 2 CKB 更大金额支付并核对双端守恒。
        receiver.get_client().settle_invoice(
            {"payment_hash": holds[0][0], "payment_preimage": holds[0][1]}
        )
        self.wait_payment_state(sender, holds[0][0], "Success", 60, 0.5)
        self.wait_invoice_state(receiver, holds[0][0], "Paid", 60, 0.5)
        _wait_active_tlc_count(sender, channel_id, 1)
        _wait_active_tlc_count(receiver, channel_id, 1)

        next_preimage = self.generate_random_preimage()
        next_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(2 * CKB),
                "currency": "Fibd",
                "description": "tlclim-01 after release 2ckb",
                "payment_preimage": next_preimage,
                "hash_algorithm": "sha256",
            }
        )
        next_hash = next_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": next_inv["invoice_address"]})
        self.wait_payment_state(sender, next_hash, "Success", 60, 0.5)
        self.wait_invoice_state(receiver, next_hash, "Paid", 60, 0.5)
        _wait_active_tlc_count(sender, channel_id, 1)
        _wait_active_tlc_count(receiver, channel_id, 1)
        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)

        _assert_channel_healthy(
            sender,
            channel_id,
            expected_local=init_sender_bal - 3 * CKB,
            expected_offered=1 * CKB,
            expected_received=0,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            receiver,
            channel_id,
            expected_local=init_receiver_bal + 3 * CKB,
            expected_offered=0,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )

    # TEST-MAP: TLCLIM-02
    def test_forwarded_tlc_slot_limit_recovers_without_and_with_restart(self):
        """
        1. 建立三节点 sender -> relay -> receiver（relay->receiver 上限 2、费率 1000）。
        2. 由 relay 自发 2 笔直连持单占满 relay->receiver，验证 sender 发 1 CKB 报 TlcNumberExceedLimit；释放 1 笔后不重启发 2 CKB 成功并核对四视角余额与转发费。
        3. 清空后改由 sender 经 relay 发 2 笔持单占满，再次验证报 TlcNumberExceedLimit；释放 1 笔并重启 sender 后发 2 CKB 仍成功且四视角账本守恒。
        """
        # 1. 拓扑：sender --(500 CKB)--> relay --(500 CKB, receiver max_tlc=2, fee=1000)--> receiver。
        sender, relay = self.fiber1, self.fiber2
        receiver = self.start_new_fiber(self.generate_account(10000))

        temp_ab = sender.get_client().open_channel(
            {
                "pubkey": relay.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            relay,
            {
                "temporary_channel_id": temp_ab["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_ab, _ = _wait_channel_ready_both(sender, relay, set())

        relay.connect_peer(receiver)
        time.sleep(0.5)
        temp_bc = relay.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            receiver,
            {
                "temporary_channel_id": temp_bc["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_bc, _ = _wait_channel_ready_both(relay, receiver, set())
        _wait_graph_ready(sender, 2)
        _wait_graph_ready(relay, 2)

        ab_sender_init = int(_get_channel(sender, ch_ab)["local_balance"], 16)
        ab_relay_init = int(_get_channel(relay, ch_ab)["local_balance"], 16)
        bc_relay_init = int(_get_channel(relay, ch_bc)["local_balance"], 16)
        bc_recv_init = int(_get_channel(receiver, ch_bc)["local_balance"], 16)

        # 2. 分支 (a)：relay 自发 2 笔直连持单占满 B->C，sender 触发转发槽位上限，不重启恢复。
        relay_holds = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            ph = _sha256_hex(preimage)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-02 relay hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            relay.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(receiver, ph, "Received", 60, 0.5)
            self.wait_payment_state(relay, ph, "Inflight", 60, 0.5)
            relay_holds.append((ph, preimage))

        blk_a_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-02 blocked via relay holds",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        blk_a_hash = blk_a_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": blk_a_inv["invoice_address"]})
        self.wait_payment_state(sender, blk_a_hash, "Failed", 60, 0.5)
        blk_a_res = _single_try_client(sender).get_payment({"payment_hash": blk_a_hash})
        assert blk_a_res["failed_error"] == "TlcNumberExceedLimit", blk_a_res
        for peer in (sender, relay, receiver):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            sender, ch_ab, expected_local=ab_sender_init, expected_offered=0
        )
        _assert_channel_healthy(
            relay, ch_ab, expected_local=ab_relay_init, expected_received=0
        )
        _assert_channel_healthy(
            relay,
            ch_bc,
            expected_local=bc_relay_init,
            expected_offered=2 * CKB,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            receiver,
            ch_bc,
            expected_local=bc_recv_init,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )

        # 释放第 1 笔 relay 持单，sender 不重启发 2 CKB。
        receiver.get_client().settle_invoice(
            {"payment_hash": relay_holds[0][0], "payment_preimage": relay_holds[0][1]}
        )
        self.wait_payment_state(relay, relay_holds[0][0], "Success", 60, 0.5)
        _wait_active_tlc_count(relay, ch_bc, 1)
        _wait_active_tlc_count(receiver, ch_bc, 1)

        rec_a_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(2 * CKB),
                "currency": "Fibd",
                "description": "tlclim-02 recover no restart",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        rec_a_hash = rec_a_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": rec_a_inv["invoice_address"]})
        self.wait_payment_state(sender, rec_a_hash, "Success", 60, 0.5)
        self.wait_invoice_state(receiver, rec_a_hash, "Paid", 60, 0.5)
        fee_2ckb = _calc_forward_fee(2 * CKB, 1000)
        rec_a_pay = _single_try_client(sender).get_payment({"payment_hash": rec_a_hash})
        assert int(rec_a_pay["fee"], 16) == fee_2ckb, rec_a_pay

        # 结算第 2 笔 relay 持单并核对四视角已结清余额。
        receiver.get_client().settle_invoice(
            {"payment_hash": relay_holds[1][0], "payment_preimage": relay_holds[1][1]}
        )
        self.wait_payment_state(relay, relay_holds[1][0], "Success", 60, 0.5)
        _wait_active_tlc_count(sender, ch_ab, 0)
        _wait_active_tlc_count(relay, ch_bc, 0)
        _wait_active_tlc_count(receiver, ch_bc, 0)

        ab_sender_mid = ab_sender_init - (2 * CKB + fee_2ckb)
        ab_relay_mid = ab_relay_init + (2 * CKB + fee_2ckb)
        bc_relay_mid = bc_relay_init - 4 * CKB
        bc_recv_mid = bc_recv_init + 4 * CKB
        for peer in (sender, relay, receiver):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            sender,
            ch_ab,
            expected_local=ab_sender_mid,
            expected_offered=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            relay,
            ch_ab,
            expected_local=ab_relay_mid,
            expected_received=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            relay,
            ch_bc,
            expected_local=bc_relay_mid,
            expected_offered=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            receiver,
            ch_bc,
            expected_local=bc_recv_mid,
            expected_received=0,
            expected_active_tlcs=0,
        )

        # 3. 分支 (b)：由 sender 经 relay 发 2 笔持单占满，触发转发槽位上限并重启 sender 后恢复。
        fee_1ckb = _calc_forward_fee(1 * CKB, 1000)
        sender_holds = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            ph = _sha256_hex(preimage)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-02 sender hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(receiver, ph, "Received", 60, 0.5)
            self.wait_payment_state(sender, ph, "Inflight", 60, 0.5)
            sender_holds.append((ph, preimage))

        blk_b_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-02 blocked via sender holds",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        blk_b_hash = blk_b_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": blk_b_inv["invoice_address"]})
        self.wait_payment_state(sender, blk_b_hash, "Failed", 60, 0.5)
        blk_b_res = _single_try_client(sender).get_payment({"payment_hash": blk_b_hash})
        assert blk_b_res["failed_error"] == "TlcNumberExceedLimit", blk_b_res
        assert (
            _single_try_client(receiver).get_invoice({"payment_hash": blk_b_hash})[
                "status"
            ]
            == "Open"
        )
        for peer in (sender, relay, receiver):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            sender,
            ch_ab,
            expected_local=ab_sender_mid,
            expected_offered=2 * (1 * CKB + fee_1ckb),
            expected_received=0,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            relay,
            ch_ab,
            expected_local=ab_relay_mid,
            expected_offered=0,
            expected_received=2 * (1 * CKB + fee_1ckb),
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            relay,
            ch_bc,
            expected_local=bc_relay_mid,
            expected_offered=2 * CKB,
            expected_received=0,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            receiver,
            ch_bc,
            expected_local=bc_recv_mid,
            expected_offered=0,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )

        receiver.get_client().settle_invoice(
            {"payment_hash": sender_holds[0][0], "payment_preimage": sender_holds[0][1]}
        )
        self.wait_payment_state(sender, sender_holds[0][0], "Success", 60, 0.5)
        _wait_active_tlc_count(sender, ch_ab, 1)
        _wait_active_tlc_count(relay, ch_ab, 1)
        _wait_active_tlc_count(relay, ch_bc, 1)
        _wait_active_tlc_count(receiver, ch_bc, 1)

        sender.stop()
        _wait_p2p_port_bindable(sender)
        sender.start(fnn_log_level=self.fnn_log_level)
        sender.connect_peer(relay)
        self.wait_for_channel_state(
            sender.get_client(), relay.get_pubkey(), "ChannelReady", 60
        )
        self.wait_for_channel_state(
            relay.get_client(), sender.get_pubkey(), "ChannelReady", 60
        )
        _wait_graph_ready(sender, 2)

        rec_b_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(2 * CKB),
                "currency": "Fibd",
                "description": "tlclim-02 recover after restart",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        rec_b_hash = rec_b_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": rec_b_inv["invoice_address"]})
        self.wait_payment_state(sender, rec_b_hash, "Success", 60, 0.5)
        self.wait_invoice_state(receiver, rec_b_hash, "Paid", 60, 0.5)
        rec_b_pay = _single_try_client(sender).get_payment({"payment_hash": rec_b_hash})
        assert int(rec_b_pay["fee"], 16) == fee_2ckb, rec_b_pay
        _wait_active_tlc_count(sender, ch_ab, 1)
        _wait_active_tlc_count(relay, ch_ab, 1)
        _wait_active_tlc_count(relay, ch_bc, 1)
        _wait_active_tlc_count(receiver, ch_bc, 1)
        for peer in (sender, relay, receiver):
            _wait_no_pending_channels(peer)

        _assert_channel_healthy(
            sender,
            ch_ab,
            expected_local=ab_sender_mid - (1 * CKB + fee_1ckb) - (2 * CKB + fee_2ckb),
            expected_offered=1 * CKB + fee_1ckb,
            expected_received=0,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            relay,
            ch_ab,
            expected_local=ab_relay_mid + (1 * CKB + fee_1ckb) + (2 * CKB + fee_2ckb),
            expected_offered=0,
            expected_received=1 * CKB + fee_1ckb,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            relay,
            ch_bc,
            expected_local=bc_relay_mid - 3 * CKB,
            expected_offered=1 * CKB,
            expected_received=0,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            receiver,
            ch_bc,
            expected_local=bc_recv_mid + 3 * CKB,
            expected_offered=0,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )

    # TEST-MAP: TLCLIM-03
    def test_default_max_125_tlc_slot_limit_recovers_after_release(self):
        """
        1. 建立默认上限（125）的直连公开通道 sender -> receiver，分批发送 125 笔 1 CKB 持单占满。
        2. 发送第 126 笔 1 CKB 支付，验证报槽位上限而非无路径，双端活跃 TLC 均为 125。
        3. 结算第 1 笔持单释放 1 个槽位后，不重启发送 2 CKB 支付成功并核对双端余额守恒。
        """
        # 1. 拓扑：sender --(500 CKB / 50 CKB, public, 默认 max_tlc=125)--> receiver。
        sender, receiver = self.fiber1, self.fiber2
        temp = sender.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
            }
        )
        self._accept_channel_with_retry(
            receiver,
            {
                "temporary_channel_id": temp["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
            },
        )
        channel_id, _ = _wait_channel_ready_both(sender, receiver, set())
        _wait_graph_ready(sender, 1)

        init_sender_bal = int(_get_channel(sender, channel_id)["local_balance"], 16)
        init_receiver_bal = int(_get_channel(receiver, channel_id)["local_balance"], 16)

        holds = []
        for idx in range(125):
            preimage = self.generate_random_preimage()
            ph = _sha256_hex(preimage)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-03 hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender.get_client().send_payment({"invoice": inv["invoice_address"]})
            holds.append((ph, preimage))
            if (idx + 1) % 10 == 0 or idx == 124:
                self.wait_invoice_state(receiver, ph, "Received", 60, 0.3)
        _wait_active_tlc_count(sender, channel_id, 125, timeout=60)
        _wait_active_tlc_count(receiver, channel_id, 125, timeout=60)

        # 2. 发送第 126 笔 1 CKB 支付，断言明确报槽位上限，双端维持 125 笔持单。
        over_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-03 over 125",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        over_hash = over_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": over_inv["invoice_address"]})
        self.wait_payment_state(sender, over_hash, "Failed", 60, 0.5)
        over_res = _single_try_client(sender).get_payment({"payment_hash": over_hash})
        _assert_direct_slot_limit_error(over_res.get("failed_error"))
        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)
        _assert_channel_healthy(
            sender,
            channel_id,
            expected_local=init_sender_bal,
            expected_offered=125 * CKB,
            expected_active_tlcs=125,
        )
        _assert_channel_healthy(
            receiver,
            channel_id,
            expected_local=init_receiver_bal,
            expected_received=125 * CKB,
            expected_active_tlcs=125,
        )

        # 3. 结算第 1 笔持单后不重启直接发送 2 CKB 支付，验证成功与双端守恒。
        receiver.get_client().settle_invoice(
            {"payment_hash": holds[0][0], "payment_preimage": holds[0][1]}
        )
        self.wait_payment_state(sender, holds[0][0], "Success", 60, 0.5)
        _wait_active_tlc_count(sender, channel_id, 124, timeout=60)
        _wait_active_tlc_count(receiver, channel_id, 124, timeout=60)

        next_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(2 * CKB),
                "currency": "Fibd",
                "description": "tlclim-03 after 125 release 2ckb",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        next_hash = next_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment({"invoice": next_inv["invoice_address"]})
        self.wait_payment_state(sender, next_hash, "Success", 60, 0.5)
        self.wait_invoice_state(receiver, next_hash, "Paid", 60, 0.5)
        _wait_active_tlc_count(sender, channel_id, 124, timeout=60)
        _wait_active_tlc_count(receiver, channel_id, 124, timeout=60)
        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)

        _assert_channel_healthy(
            sender,
            channel_id,
            expected_local=init_sender_bal - 3 * CKB,
            expected_offered=124 * CKB,
            expected_active_tlcs=124,
        )
        _assert_channel_healthy(
            receiver,
            channel_id,
            expected_local=init_receiver_bal + 3 * CKB,
            expected_received=124 * CKB,
            expected_active_tlcs=124,
        )

    # TEST-MAP: TLCLIM-04
    def test_zero_and_asymmetric_tlc_slot_limits_are_direction_independent(self):
        """
        1. 建立零上限通道 A <-> B（A 入站上限 0、B 入站上限 3），验证 B->A 报槽位上限失败且 A->B 成功。
        2. 建立不对称上限通道 A <-> C（A 入站上限 1、C 入站上限 3），占满 C->A 后验证 C->A 第 2 笔失败。
        3. 在 C->A 持续满槽期间，验证 A->C 可独立完成 3 笔在途持单且第 4 笔报槽位上限，双端账本守恒。
        """
        # 1. 拓扑 1：node_a <--(200 CKB / 200 CKB, a_max=0, b_max=3)--> node_b。
        node_a, node_b = self.fiber1, self.fiber2
        node_c = self.start_new_fiber(self.generate_account(10000))

        temp_ab = node_a.get_client().open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(200 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "max_tlc_number_in_flight": hex(0),
            }
        )
        self._accept_channel_with_retry(
            node_b,
            {
                "temporary_channel_id": temp_ab["temporary_channel_id"],
                "funding_amount": hex(200 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(3),
            },
        )
        ch_ab, _ = _wait_channel_ready_both(node_a, node_b, set())
        _wait_graph_ready(node_a, 1)
        _wait_graph_ready(node_b, 1)

        ab_a_init = int(_get_channel(node_a, ch_ab)["local_balance"], 16)
        ab_b_init = int(_get_channel(node_b, ch_ab)["local_balance"], 16)

        inv_ba = node_a.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-04 zero limit B->A",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_ba = inv_ba["invoice"]["data"]["payment_hash"]
        node_b.get_client().send_payment({"invoice": inv_ba["invoice_address"]})
        self.wait_payment_state(node_b, ph_ba, "Failed", 60, 0.5)
        res_ba = _single_try_client(node_b).get_payment({"payment_hash": ph_ba})
        _assert_direct_slot_limit_error(res_ba.get("failed_error"))

        inv_ab = node_b.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-04 reverse A->B",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_ab = inv_ab["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": inv_ab["invoice_address"]})
        self.wait_payment_state(node_a, ph_ab, "Success", 60, 0.5)
        self.wait_invoice_state(node_b, ph_ab, "Paid", 60, 0.5)
        _wait_active_tlc_count(node_a, ch_ab, 0)
        _wait_active_tlc_count(node_b, ch_ab, 0)
        _wait_no_pending_channels(node_a)
        _wait_no_pending_channels(node_b)
        _assert_channel_healthy(
            node_a,
            ch_ab,
            expected_local=ab_a_init - 1 * CKB,
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_b,
            ch_ab,
            expected_local=ab_b_init + 1 * CKB,
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )

        # 2. 拓扑 2：node_a <--(200 CKB / 200 CKB, a_max=1, c_max=3)--> node_c；占满 C->A（1/1）。
        node_a.connect_peer(node_c)
        time.sleep(0.5)
        temp_ac = node_a.get_client().open_channel(
            {
                "pubkey": node_c.get_pubkey(),
                "funding_amount": hex(200 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "max_tlc_number_in_flight": hex(1),
            }
        )
        self._accept_channel_with_retry(
            node_c,
            {
                "temporary_channel_id": temp_ac["temporary_channel_id"],
                "funding_amount": hex(200 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(3),
            },
        )
        ch_ac, _ = _wait_channel_ready_both(node_a, node_c, set())
        _wait_graph_ready(node_a, 2)
        _wait_graph_ready(node_c, 2)

        ac_a_init = int(_get_channel(node_a, ch_ac)["local_balance"], 16)
        ac_c_init = int(_get_channel(node_c, ch_ac)["local_balance"], 16)

        ca_pre = self.generate_random_preimage()
        ca_ph = _sha256_hex(ca_pre)
        ca_inv = node_a.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-04 C->A hold 0",
                "payment_hash": ca_ph,
                "hash_algorithm": "sha256",
            }
        )
        node_c.get_client().send_payment({"invoice": ca_inv["invoice_address"]})
        self.wait_invoice_state(node_a, ca_ph, "Received", 60, 0.5)
        self.wait_payment_state(node_c, ca_ph, "Inflight", 60, 0.5)

        ca_over_inv = node_a.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-04 C->A over limit",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ca_over_ph = ca_over_inv["invoice"]["data"]["payment_hash"]
        node_c.get_client().send_payment({"invoice": ca_over_inv["invoice_address"]})
        self.wait_payment_state(node_c, ca_over_ph, "Failed", 60, 0.5)
        _assert_direct_slot_limit_error(
            _single_try_client(node_c)
            .get_payment({"payment_hash": ca_over_ph})
            .get("failed_error")
        )

        # 3. C->A 满槽时，A->C 独立完成 3 笔持单且第 4 笔报槽位上限。
        for idx in range(3):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = node_c.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-04 A->C hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            node_a.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(node_c, ph, "Received", 60, 0.5)
            self.wait_payment_state(node_a, ph, "Inflight", 60, 0.5)

        ac_over_inv = node_c.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-04 A->C over limit",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ac_over_ph = ac_over_inv["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": ac_over_inv["invoice_address"]})
        self.wait_payment_state(node_a, ac_over_ph, "Failed", 60, 0.5)
        _assert_direct_slot_limit_error(
            _single_try_client(node_a)
            .get_payment({"payment_hash": ac_over_ph})
            .get("failed_error")
        )

        for peer in (node_a, node_b, node_c):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            node_a,
            ch_ac,
            expected_local=ac_a_init,
            expected_offered=3 * CKB,
            expected_received=1 * CKB,
            expected_active_tlcs=4,
        )
        _assert_channel_healthy(
            node_c,
            ch_ac,
            expected_local=ac_c_init,
            expected_offered=1 * CKB,
            expected_received=3 * CKB,
            expected_active_tlcs=4,
        )

    # TEST-MAP: TLCLIM-05
    def test_mpp_single_full_channel_stops_without_binary_poisoning(self):
        """
        1. 建立直连通道 sender -> receiver（receiver 上限 2），用 2 笔 1 CKB 持单占满槽位。
        2. 发送 10 CKB MPP 发票（max_parts=3），验证仅 1 次失败尝试即停机且报槽位上限而非 MPP 路由不足。
        3. 释放 1 笔持单后不重启连续发 10 CKB 与 20 CKB MPP 支付，核对均成功及双端余额守恒。
        """
        # 1. 拓扑：sender --(500 CKB / 50 CKB, public, receiver max_tlc=2)--> receiver。
        sender, receiver = self.fiber1, self.fiber2
        temp = sender.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
            }
        )
        self._accept_channel_with_retry(
            receiver,
            {
                "temporary_channel_id": temp["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
            },
        )
        channel_id, _ = _wait_channel_ready_both(sender, receiver, set())
        _wait_graph_ready(sender, 1)

        init_sender_bal = int(_get_channel(sender, channel_id)["local_balance"], 16)
        init_receiver_bal = int(_get_channel(receiver, channel_id)["local_balance"], 16)

        holds = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            ph = _sha256_hex(preimage)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-05 hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(receiver, ph, "Received", 60, 0.5)
            self.wait_payment_state(sender, ph, "Inflight", 60, 0.5)
            holds.append((ph, preimage))

        # 2. 发送 10 CKB MPP（max_parts=3），断言仅 1 次失败且报槽位上限。
        fails_before = _count_log_occurrences(sender, "Payment failed at node index")
        mpp_blk_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(10 * CKB),
                "currency": "Fibd",
                "description": "tlclim-05 blocked mpp",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": True,
            }
        )
        mpp_blk_hash = mpp_blk_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment(
            {"invoice": mpp_blk_inv["invoice_address"], "max_parts": hex(3)}
        )
        self.wait_payment_state(sender, mpp_blk_hash, "Failed", 60, 0.5)
        mpp_blk_res = _single_try_client(sender).get_payment(
            {"payment_hash": mpp_blk_hash}
        )
        _assert_direct_slot_limit_error(mpp_blk_res.get("failed_error"))
        fails_after = _count_log_occurrences(sender, "Payment failed at node index")
        assert (
            fails_after - fails_before == 1
        ), f"expected 1 failed attempt without binary retries, got {fails_after - fails_before}"
        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)
        _assert_channel_healthy(
            sender,
            channel_id,
            expected_local=init_sender_bal,
            expected_offered=2 * CKB,
            expected_received=0,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            receiver,
            channel_id,
            expected_local=init_receiver_bal,
            expected_offered=0,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )

        # 3. 释放 1 笔持单后不重启连续发 10 CKB 与 20 CKB MPP，断言成功与余额守恒。
        receiver.get_client().settle_invoice(
            {"payment_hash": holds[0][0], "payment_preimage": holds[0][1]}
        )
        self.wait_payment_state(sender, holds[0][0], "Success", 60, 0.5)
        _wait_active_tlc_count(sender, channel_id, 1)
        _wait_active_tlc_count(receiver, channel_id, 1)

        for amt_ckb in (10, 20):
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(amt_ckb * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-05 mpp {amt_ckb}ckb",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                    "allow_mpp": True,
                }
            )
            ph = inv["invoice"]["data"]["payment_hash"]
            sender.get_client().send_payment(
                {"invoice": inv["invoice_address"], "max_parts": hex(3)}
            )
            self.wait_payment_state(sender, ph, "Success", 60, 0.5)
            self.wait_invoice_state(receiver, ph, "Paid", 60, 0.5)

        _wait_active_tlc_count(sender, channel_id, 1)
        _wait_active_tlc_count(receiver, channel_id, 1)
        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)
        _assert_channel_healthy(
            sender,
            channel_id,
            expected_local=init_sender_bal - 31 * CKB,
            expected_offered=1 * CKB,
            expected_received=0,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            receiver,
            channel_id,
            expected_local=init_receiver_bal + 31 * CKB,
            expected_offered=0,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )

    # TEST-MAP: TLCLIM-06
    def test_balance_and_inflight_value_limits_still_reroute(self):
        """
        1. 建立四节点菱形 A-B-C（低费率 100）与 A-D-C（高费率 1000）：B->C 仅 50 CKB 余额，B->A 设 max_tlc_value_in_flight=20 CKB。
        2. A 向 C 发 60 CKB（触发 B->C 余额不足 TlcAmountExceedLimit），验证仍走 TemporaryChannelFailure 自动改道 A->D->C 成功。
        3. C 向 A 发 30 CKB（触发 B->A 在途总额超限 TlcValueInflightExceedLimit），验证仍走 TemporaryChannelFailure 自动改道 C->D->A 成功。
        """
        # 1. 拓扑：A-B（B->A max_value=20 CKB）、B-C（B 出资 50 CKB）、A-D（500/500）、D-C（500/500）。
        node_a, node_b = self.fiber1, self.fiber2
        node_c = self.start_new_fiber(self.generate_account(10000))
        node_d = self.start_new_fiber(self.generate_account(10000))

        # A-B：A 设 max_tlc_value_in_flight=20 CKB 限制 B->A，双方出资 500/500 CKB，费率 100。
        temp_ab = node_a.get_client().open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "max_tlc_value_in_flight": hex(20 * CKB),
                "tlc_fee_proportional_millionths": hex(100),
            }
        )
        self._accept_channel_with_retry(
            node_b,
            {
                "temporary_channel_id": temp_ab["temporary_channel_id"],
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(100),
            },
        )
        ch_ab, _ = _wait_channel_ready_both(node_a, node_b, set())

        # B-C：B 出资 50 CKB、C 出资 500 CKB（使 A->B->C 60 CKB 撞余额不足，C->B 500 CKB 足够），费率 100。
        node_b.connect_peer(node_c)
        time.sleep(0.5)
        temp_bc = node_b.get_client().open_channel(
            {
                "pubkey": node_c.get_pubkey(),
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(100),
            }
        )
        self._accept_channel_with_retry(
            node_c,
            {
                "temporary_channel_id": temp_bc["temporary_channel_id"],
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(100),
            },
        )
        ch_bc, _ = _wait_channel_ready_both(node_b, node_c, set())

        # A-D 与 D-C：双向各 500 CKB，高费率 1000（空闲备选路径）。
        node_a.connect_peer(node_d)
        time.sleep(0.5)
        temp_ad = node_a.get_client().open_channel(
            {
                "pubkey": node_d.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            node_d,
            {
                "temporary_channel_id": temp_ad["temporary_channel_id"],
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_ad, _ = _wait_channel_ready_both(node_a, node_d, set())

        node_d.connect_peer(node_c)
        time.sleep(0.5)
        temp_dc = node_d.get_client().open_channel(
            {
                "pubkey": node_c.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            node_c,
            {
                "temporary_channel_id": temp_dc["temporary_channel_id"],
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_dc, _ = _wait_channel_ready_both(node_d, node_c, set())

        for peer in (node_a, node_b, node_c, node_d):
            _wait_graph_ready(peer, 4)

        ab_a_init = int(_get_channel(node_a, ch_ab)["local_balance"], 16)
        ab_b_init = int(_get_channel(node_b, ch_ab)["local_balance"], 16)
        bc_b_init = int(_get_channel(node_b, ch_bc)["local_balance"], 16)
        bc_c_init = int(_get_channel(node_c, ch_bc)["local_balance"], 16)
        ad_a_init = int(_get_channel(node_a, ch_ad)["local_balance"], 16)
        ad_d_init = int(_get_channel(node_d, ch_ad)["local_balance"], 16)
        dc_d_init = int(_get_channel(node_d, ch_dc)["local_balance"], 16)
        dc_c_init = int(_get_channel(node_c, ch_dc)["local_balance"], 16)

        # 2. A -> C 发 60 CKB：B->C 撞 TlcAmountExceedLimit -> TemporaryChannelFailure -> 改道 A->D->C。
        inv_amt = node_c.get_client().new_invoice(
            {
                "amount": hex(60 * CKB),
                "currency": "Fibd",
                "description": "tlclim-06 balance limit reroute",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_amt = inv_amt["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": inv_amt["invoice_address"]})
        self.wait_payment_state(node_a, ph_amt, "Success", 60, 0.5)
        self.wait_invoice_state(node_c, ph_amt, "Paid", 60, 0.5)
        _wait_log_contains(
            node_b,
            "Generating TlcErr from error TlcAmountExceedLimit to error_code TemporaryChannelFailure",
        )
        fee_60 = _calc_forward_fee(60 * CKB, 1000)
        pay_amt = _single_try_client(node_a).get_payment({"payment_hash": ph_amt})
        assert int(pay_amt["fee"], 16) == fee_60, pay_amt
        for node, ch in (
            (node_a, ch_ab),
            (node_b, ch_ab),
            (node_b, ch_bc),
            (node_c, ch_bc),
            (node_a, ch_ad),
            (node_d, ch_ad),
            (node_d, ch_dc),
            (node_c, ch_dc),
        ):
            _wait_active_tlc_count(node, ch, 0)
        for peer in (node_a, node_b, node_c, node_d):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            node_a, ch_ab, expected_local=ab_a_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch_ab, expected_local=ab_b_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch_bc, expected_local=bc_b_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_c, ch_bc, expected_local=bc_c_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_a,
            ch_ad,
            expected_local=ad_a_init - (60 * CKB + fee_60),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_ad,
            expected_local=ad_d_init + (60 * CKB + fee_60),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_dc,
            expected_local=dc_d_init - 60 * CKB,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_c,
            ch_dc,
            expected_local=dc_c_init + 60 * CKB,
            expected_active_tlcs=0,
        )

        # 3. C -> A 发 30 CKB：B->A 撞 TlcValueInflightExceedLimit -> TemporaryChannelFailure -> 改道 C->D->A。
        inv_val = node_a.get_client().new_invoice(
            {
                "amount": hex(30 * CKB),
                "currency": "Fibd",
                "description": "tlclim-06 value inflight limit reroute",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_val = inv_val["invoice"]["data"]["payment_hash"]
        node_c.get_client().send_payment({"invoice": inv_val["invoice_address"]})
        self.wait_payment_state(node_c, ph_val, "Success", 60, 0.5)
        self.wait_invoice_state(node_a, ph_val, "Paid", 60, 0.5)
        _wait_log_contains(
            node_b,
            "Generating TlcErr from error TlcValueInflightExceedLimit to error_code TemporaryChannelFailure",
        )
        fee_30 = _calc_forward_fee(30 * CKB, 1000)
        pay_val = _single_try_client(node_c).get_payment({"payment_hash": ph_val})
        assert int(pay_val["fee"], 16) == fee_30, pay_val
        for node, ch in (
            (node_a, ch_ab),
            (node_b, ch_ab),
            (node_b, ch_bc),
            (node_c, ch_bc),
            (node_a, ch_ad),
            (node_d, ch_ad),
            (node_d, ch_dc),
            (node_c, ch_dc),
        ):
            _wait_active_tlc_count(node, ch, 0)
        for peer in (node_a, node_b, node_c, node_d):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            node_a, ch_ab, expected_local=ab_a_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch_ab, expected_local=ab_b_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch_bc, expected_local=bc_b_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_c, ch_bc, expected_local=bc_c_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_a,
            ch_ad,
            expected_local=ad_a_init - (60 * CKB + fee_60) + 30 * CKB,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_ad,
            expected_local=ad_d_init + (60 * CKB + fee_60) - 30 * CKB,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_dc,
            expected_local=dc_d_init - 60 * CKB + (30 * CKB + fee_30),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_c,
            ch_dc,
            expected_local=dc_c_init + 60 * CKB - (30 * CKB + fee_30),
            expected_active_tlcs=0,
        )

    # TEST-MAP: TLCLIM-07
    def test_mpp_partial_slot_exhaustion_preserves_channel_safety(self):
        """
        1. 建立直连双通道 sender ==(ch1: 100 CKB 上限 10; ch2: 100 CKB 上限 2)==> receiver，显式占满 ch2。
        2. 发送 150 CKB MPP 发票（max_parts=3），观察 Part 1 落地 ch1 且 Part 2 在 ch2 撞 TlcNumberExceedLimit，确认双通道健康且 ch2 原持单不受影响。
        3. 取消该部分到达的 MPP 发票验证 Part 1 全额退回、在途清零，随后释放 ch2 1 个槽位并成功完成 150 CKB MPP 支付。
        """
        # 1. 拓扑：sender ==(ch1: 100 CKB, max_tlc=10; ch2: 100 CKB, max_tlc=2)==> receiver。
        sender, receiver = self.fiber1, self.fiber2
        temp1 = sender.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "funding_amount": hex(100 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
            }
        )
        self._accept_channel_with_retry(
            receiver,
            {
                "temporary_channel_id": temp1["temporary_channel_id"],
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(10),
            },
        )
        ch1, _ = _wait_channel_ready_both(sender, receiver, set())

        temp2 = sender.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "funding_amount": hex(100 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
            }
        )
        self._accept_channel_with_retry(
            receiver,
            {
                "temporary_channel_id": temp2["temporary_channel_id"],
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
            },
        )
        ch2, ch2_outpoint = _wait_channel_ready_both(sender, receiver, {ch1})
        _wait_graph_ready(sender, 2)

        ch1_sender_init = int(_get_channel(sender, ch1)["local_balance"], 16)
        ch2_sender_init = int(_get_channel(sender, ch2)["local_balance"], 16)
        ch1_recv_init = int(_get_channel(receiver, ch1)["local_balance"], 16)
        ch2_recv_init = int(_get_channel(receiver, ch2)["local_balance"], 16)

        ch2_holds = []
        for idx in range(2):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-07 ch2 hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            router = sender.get_client().build_router(
                {
                    "amount": hex(1 * CKB),
                    "hops_info": [
                        {
                            "pubkey": receiver.get_pubkey(),
                            "channel_outpoint": ch2_outpoint,
                        }
                    ],
                }
            )["router_hops"]
            sender.get_client().send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": router}
            )
            self.wait_invoice_state(receiver, ph, "Received", 60, 0.5)
            ch2_holds.append((ph, pre))
        _wait_active_tlc_count(receiver, ch2, 2)

        # 2. 发送 150 CKB MPP：Part 1 落地 ch1，Part 2 在 ch2 撞 TlcNumberExceedLimit。
        partial_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(150 * CKB),
                "currency": "Fibd",
                "description": "tlclim-07 partial mpp 150ckb",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": True,
            }
        )
        partial_hash = partial_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment(
            {"invoice": partial_inv["invoice_address"], "max_parts": hex(3)}
        )
        _wait_active_tlc_count(receiver, ch1, 1, timeout=60)
        _wait_log_contains(sender, "error_code: TlcNumberExceedLimit", timeout=30)

        observed = _single_try_client(sender).get_payment(
            {"payment_hash": partial_hash}
        )
        self.logger.info(
            "[OBS TLCLIM-07] status=%s failed_error=%r",
            observed.get("status"),
            observed.get("failed_error"),
        )
        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)
        _assert_channel_healthy(sender, ch1, expected_active_tlcs=1)
        _assert_channel_healthy(receiver, ch1, expected_active_tlcs=1)
        _assert_channel_healthy(
            sender,
            ch2,
            expected_local=ch2_sender_init,
            expected_offered=2 * CKB,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            receiver,
            ch2,
            expected_local=ch2_recv_init,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )

        # 3. 取消该部分到达的 MPP 发票释放 Part 1，随后释放 ch2 槽位并成功完成 150 CKB MPP 支付。
        receiver.get_client().cancel_invoice({"payment_hash": partial_hash})
        self.wait_payment_state(sender, partial_hash, "Failed", 60, 0.5)
        self.wait_invoice_state(receiver, partial_hash, "Cancelled", 60, 0.5)
        _wait_active_tlc_count(sender, ch1, 0, timeout=60)
        _wait_active_tlc_count(receiver, ch1, 0, timeout=60)
        _assert_channel_healthy(
            sender, ch1, expected_local=ch1_sender_init, expected_offered=0
        )
        _assert_channel_healthy(
            receiver, ch1, expected_local=ch1_recv_init, expected_received=0
        )

        receiver.get_client().settle_invoice(
            {"payment_hash": ch2_holds[0][0], "payment_preimage": ch2_holds[0][1]}
        )
        self.wait_payment_state(sender, ch2_holds[0][0], "Success", 60, 0.5)
        _wait_active_tlc_count(sender, ch2, 1, timeout=60)
        _wait_active_tlc_count(receiver, ch2, 1, timeout=60)

        ok_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(150 * CKB),
                "currency": "Fibd",
                "description": "tlclim-07 recovered mpp 150ckb",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": True,
            }
        )
        ok_hash = ok_inv["invoice"]["data"]["payment_hash"]
        sender.get_client().send_payment(
            {"invoice": ok_inv["invoice_address"], "max_parts": hex(3)}
        )
        self.wait_payment_state(sender, ok_hash, "Success", 60, 0.5)
        self.wait_invoice_state(receiver, ok_hash, "Paid", 60, 0.5)
        _wait_active_tlc_count(sender, ch1, 0, timeout=60)
        _wait_active_tlc_count(receiver, ch1, 0, timeout=60)
        _wait_active_tlc_count(sender, ch2, 1, timeout=60)
        _wait_active_tlc_count(receiver, ch2, 1, timeout=60)
        _wait_no_pending_channels(sender)
        _wait_no_pending_channels(receiver)

        ch1_s_after = _assert_channel_healthy(
            sender,
            ch1,
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )
        ch1_r_after = _assert_channel_healthy(
            receiver,
            ch1,
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )
        ch2_s_after = _assert_channel_healthy(
            sender,
            ch2,
            expected_offered=1 * CKB,
            expected_received=0,
            expected_active_tlcs=1,
        )
        ch2_r_after = _assert_channel_healthy(
            receiver,
            ch2,
            expected_offered=0,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )
        ch1_s_delta = ch1_sender_init - int(ch1_s_after["local_balance"], 16)
        ch1_r_delta = int(ch1_r_after["local_balance"], 16) - ch1_recv_init
        ch2_s_delta = ch2_sender_init - int(ch2_s_after["local_balance"], 16)
        ch2_r_delta = int(ch2_r_after["local_balance"], 16) - ch2_recv_init
        assert ch1_s_delta == ch1_r_delta, (ch1_s_delta, ch1_r_delta)
        assert ch2_s_delta == ch2_r_delta, (ch2_s_delta, ch2_r_delta)
        total_sender_deducted = ch1_s_delta + ch2_s_delta
        total_recv_gain = ch1_r_delta + ch2_r_delta
        assert (
            total_sender_deducted == 151 * CKB
        ), f"expected 151 CKB sender deduction, got {total_sender_deducted}"
        assert (
            total_recv_gain == 151 * CKB
        ), f"expected 151 CKB receiver gain, got {total_recv_gain}"

    # TEST-MAP: TLCLIM-08
    def test_parallel_direct_channel_and_remote_alternate_route_slot_limit(self):
        """
        1. 建立直连双并行通道 A-B（ch1 600 CKB 上限 1；ch2 200 CKB 上限 5），占满 ch1 后验证第 2 笔直连自动走空闲 ch2 成功。
        2. 扩展四节点菱形 A-B-C（低费率 100，B->C 上限 2 被 B 自发持单占满）与 A-D-C（高费率 1000 空闲）。
        3. 验证当前实现下 A 连续两笔均明确报 TlcNumberExceedLimit 且不损通道与余额，释放 B->C 1 个槽位后 A 发 2 CKB 立即经低费率 A->B->C 成功。
        """
        # 1. 直连双并行通道 A ==(ch1: 600 CKB, max=1; ch2: 200 CKB, max=5)==> B。
        node_a, node_b = self.fiber1, self.fiber2
        node_c = self.start_new_fiber(self.generate_account(10000))
        node_d = self.start_new_fiber(self.generate_account(10000))

        temp1 = node_a.get_client().open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(600 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(100),
            }
        )
        self._accept_channel_with_retry(
            node_b,
            {
                "temporary_channel_id": temp1["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(1),
                "tlc_fee_proportional_millionths": hex(100),
            },
        )
        ch1, ch1_outpoint = _wait_channel_ready_both(node_a, node_b, set())

        temp2 = node_a.get_client().open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(200 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(100),
            }
        )
        self._accept_channel_with_retry(
            node_b,
            {
                "temporary_channel_id": temp2["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(5),
                "tlc_fee_proportional_millionths": hex(100),
            },
        )
        ch2, _ = _wait_channel_ready_both(node_a, node_b, {ch1})
        _wait_graph_ready(node_a, 2)

        ch1_a_before = int(_get_channel(node_a, ch1)["local_balance"], 16)
        ch1_b_before = int(_get_channel(node_b, ch1)["local_balance"], 16)
        ch2_a_before = int(_get_channel(node_a, ch2)["local_balance"], 16)
        ch2_b_before = int(_get_channel(node_b, ch2)["local_balance"], 16)
        pre_h = self.generate_random_preimage()
        ph_h = _sha256_hex(pre_h)
        inv_h = node_b.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-08 direct ch1 hold",
                "payment_hash": ph_h,
                "hash_algorithm": "sha256",
            }
        )
        ch1_router = node_a.get_client().build_router(
            {
                "amount": hex(1 * CKB),
                "hops_info": [
                    {
                        "pubkey": node_b.get_pubkey(),
                        "channel_outpoint": ch1_outpoint,
                    }
                ],
            }
        )["router_hops"]
        node_a.get_client().send_payment_with_router(
            {"invoice": inv_h["invoice_address"], "router": ch1_router}
        )
        self.wait_invoice_state(node_b, ph_h, "Received", 60, 0.5)
        self.wait_payment_state(node_a, ph_h, "Inflight", 60, 0.5)
        # 显式确认 ch1 已达上限 1/1、ch2 仍空闲 0/5，再发第 2 笔直连自动路由支付。
        _wait_active_tlc_count(node_a, ch1, 1, timeout=60)
        _wait_active_tlc_count(node_b, ch1, 1, timeout=60)
        _wait_active_tlc_count(node_a, ch2, 0, timeout=60)
        _wait_active_tlc_count(node_b, ch2, 0, timeout=60)

        inv_direct2 = node_b.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-08 direct via idle ch2",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_direct2 = inv_direct2["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": inv_direct2["invoice_address"]})
        self.wait_payment_state(node_a, ph_direct2, "Success", 60, 0.5)
        self.wait_invoice_state(node_b, ph_direct2, "Paid", 60, 0.5)
        _wait_active_tlc_count(node_a, ch2, 0, timeout=60)
        _wait_active_tlc_count(node_b, ch2, 0, timeout=60)
        _wait_no_pending_channels(node_a)
        _wait_no_pending_channels(node_b)
        _assert_channel_healthy(
            node_a,
            ch1,
            expected_local=ch1_a_before,
            expected_offered=1 * CKB,
            expected_received=0,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            node_b,
            ch1,
            expected_local=ch1_b_before,
            expected_offered=0,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            node_a,
            ch2,
            expected_local=ch2_a_before - 1 * CKB,
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_b,
            ch2,
            expected_local=ch2_b_before + 1 * CKB,
            expected_offered=0,
            expected_received=0,
            expected_active_tlcs=0,
        )
        # 结清 ch1 持单，避免 Part 1 遗留占槽干扰 Part 2 远端菱形验证。
        node_b.get_client().settle_invoice(
            {"payment_hash": ph_h, "payment_preimage": pre_h}
        )
        self.wait_payment_state(node_a, ph_h, "Success", 60, 0.5)
        _wait_active_tlc_count(node_a, ch1, 0, timeout=60)
        _wait_active_tlc_count(node_b, ch1, 0, timeout=60)

        # 2. 扩展远端菱形：B->C（低费率 100，上限 2）与 A->D->C（高费率 1000，空闲）。
        node_b.connect_peer(node_c)
        time.sleep(0.5)
        temp_bc = node_b.get_client().open_channel(
            {
                "pubkey": node_c.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(100),
            }
        )
        self._accept_channel_with_retry(
            node_c,
            {
                "temporary_channel_id": temp_bc["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
                "tlc_fee_proportional_millionths": hex(100),
            },
        )
        ch_bc, _ = _wait_channel_ready_both(node_b, node_c, set())

        node_a.connect_peer(node_d)
        time.sleep(0.5)
        temp_ad = node_a.get_client().open_channel(
            {
                "pubkey": node_d.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            node_d,
            {
                "temporary_channel_id": temp_ad["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_ad, _ = _wait_channel_ready_both(node_a, node_d, set())

        node_d.connect_peer(node_c)
        time.sleep(0.5)
        temp_dc = node_d.get_client().open_channel(
            {
                "pubkey": node_c.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            node_c,
            {
                "temporary_channel_id": temp_dc["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_dc, _ = _wait_channel_ready_both(node_d, node_c, set())

        _wait_graph_ready(node_a, 5)
        _wait_graph_ready(node_b, 5)

        ch1_a_mid = int(_get_channel(node_a, ch1)["local_balance"], 16)
        ch1_b_mid = int(_get_channel(node_b, ch1)["local_balance"], 16)
        ch2_a_mid = int(_get_channel(node_a, ch2)["local_balance"], 16)
        ch2_b_mid = int(_get_channel(node_b, ch2)["local_balance"], 16)
        bc_b_before = int(_get_channel(node_b, ch_bc)["local_balance"], 16)
        bc_c_before = int(_get_channel(node_c, ch_bc)["local_balance"], 16)
        ad_a_before = int(_get_channel(node_a, ch_ad)["local_balance"], 16)
        ad_d_before = int(_get_channel(node_d, ch_ad)["local_balance"], 16)
        dc_d_before = int(_get_channel(node_d, ch_dc)["local_balance"], 16)
        dc_c_before = int(_get_channel(node_c, ch_dc)["local_balance"], 16)
        bc_holds = []
        for idx in range(2):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = node_c.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-08 B->C hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            node_b.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(node_c, ph, "Received", 60, 0.5)
            bc_holds.append((ph, pre))
        _wait_active_tlc_count(node_b, ch_bc, 2, timeout=60)
        _wait_active_tlc_count(node_c, ch_bc, 2, timeout=60)

        # 3. 按 PR #1904 当前实现：两笔自动付款均报 TlcNumberExceedLimit，释放后第 3 笔经 B->C 成功。
        for attempt_idx in range(2):
            inv = node_c.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-08 remote full pay {attempt_idx}",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                }
            )
            ph = inv["invoice"]["data"]["payment_hash"]
            node_a.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_payment_state(node_a, ph, "Failed", 60, 0.5)
            res = _single_try_client(node_a).get_payment({"payment_hash": ph})
            self.logger.info(
                "[OBS TLCLIM-08] pay=%d status=%s failed_error=%r",
                attempt_idx,
                res.get("status"),
                res.get("failed_error"),
            )
            assert res["failed_error"] == "TlcNumberExceedLimit", res

        for peer in (node_a, node_b, node_c, node_d):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            node_a, ch1, expected_local=ch1_a_mid, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch1, expected_local=ch1_b_mid, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_a, ch2, expected_local=ch2_a_mid, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch2, expected_local=ch2_b_mid, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b,
            ch_bc,
            expected_local=bc_b_before,
            expected_offered=2 * CKB,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            node_c,
            ch_bc,
            expected_local=bc_c_before,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            node_a, ch_ad, expected_local=ad_a_before, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_d, ch_ad, expected_local=ad_d_before, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_d, ch_dc, expected_local=dc_d_before, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_c, ch_dc, expected_local=dc_c_before, expected_active_tlcs=0
        )

        node_c.get_client().settle_invoice(
            {"payment_hash": bc_holds[0][0], "payment_preimage": bc_holds[0][1]}
        )
        self.wait_payment_state(node_b, bc_holds[0][0], "Success", 60, 0.5)
        _wait_active_tlc_count(node_b, ch_bc, 1, timeout=60)
        _wait_active_tlc_count(node_c, ch_bc, 1, timeout=60)

        rec_inv = node_c.get_client().new_invoice(
            {
                "amount": hex(2 * CKB),
                "currency": "Fibd",
                "description": "tlclim-08 after B->C release 2ckb",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        rec_ph = rec_inv["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": rec_inv["invoice_address"]})
        self.wait_payment_state(node_a, rec_ph, "Success", 60, 0.5)
        self.wait_invoice_state(node_c, rec_ph, "Paid", 60, 0.5)
        fee_2ckb = _calc_forward_fee(2 * CKB, 100)
        rec_pay = _single_try_client(node_a).get_payment({"payment_hash": rec_ph})
        assert int(rec_pay["fee"], 16) == fee_2ckb, rec_pay
        for node, ch in (
            (node_a, ch1),
            (node_b, ch1),
            (node_a, ch2),
            (node_b, ch2),
            (node_a, ch_ad),
            (node_d, ch_ad),
            (node_d, ch_dc),
            (node_c, ch_dc),
        ):
            _wait_active_tlc_count(node, ch, 0, timeout=60)
        _wait_active_tlc_count(node_b, ch_bc, 1, timeout=60)
        _wait_active_tlc_count(node_c, ch_bc, 1, timeout=60)
        for peer in (node_a, node_b, node_c, node_d):
            _wait_no_pending_channels(peer)

        ch1_a_end = _assert_channel_healthy(node_a, ch1, expected_active_tlcs=0)
        ch1_b_end = _assert_channel_healthy(node_b, ch1, expected_active_tlcs=0)
        ch2_a_end = _assert_channel_healthy(node_a, ch2, expected_active_tlcs=0)
        ch2_b_end = _assert_channel_healthy(node_b, ch2, expected_active_tlcs=0)
        ab_a_paid = (ch1_a_mid + ch2_a_mid) - (
            int(ch1_a_end["local_balance"], 16) + int(ch2_a_end["local_balance"], 16)
        )
        ab_b_recv = (
            int(ch1_b_end["local_balance"], 16) + int(ch2_b_end["local_balance"], 16)
        ) - (ch1_b_mid + ch2_b_mid)
        assert ab_a_paid == 2 * CKB + fee_2ckb, ab_a_paid
        assert ab_b_recv == 2 * CKB + fee_2ckb, ab_b_recv
        _assert_channel_healthy(
            node_b,
            ch_bc,
            expected_local=bc_b_before - 3 * CKB,
            expected_offered=1 * CKB,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            node_c,
            ch_bc,
            expected_local=bc_c_before + 3 * CKB,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            node_a, ch_ad, expected_local=ad_a_before, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_d, ch_ad, expected_local=ad_d_before, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_d, ch_dc, expected_local=dc_d_before, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_c, ch_dc, expected_local=dc_c_before, expected_active_tlcs=0
        )

    # TEST-MAP: TLCLIM-09
    def test_tlc_slot_limit_preserves_existing_liquidity_history(self):
        """
        1. 建立四节点菱形 A-B-C（B->C 余额 50 CKB、上限 2、低费率 100）与 A-D-C（500 CKB、高费率 1000）。
        2. A 发 80 CKB 触发 B->C 真实余额不足并改道 A->D->C 成功，使 A 记住 B->C 无法承接 80 CKB。
        3. B 占满 B->C 槽位后由 A 显式路由探测 B->C 触发 TlcNumberExceedLimit，释放槽位后再分别发 80 CKB 与 10 CKB，验证 80 CKB 仍避开 B->C 走 D->C 而 10 CKB 走 B->C。
        """
        # 1. 拓扑：A-B（500 CKB）、B-C（50 CKB, c_max=2, fee=100）、A-D（500 CKB）、D-C（500 CKB, fee=1000）。
        node_a, node_b = self.fiber1, self.fiber2
        node_c = self.start_new_fiber(self.generate_account(10000))
        node_d = self.start_new_fiber(self.generate_account(10000))

        temp_ab = node_a.get_client().open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(100),
            }
        )
        self._accept_channel_with_retry(
            node_b,
            {
                "temporary_channel_id": temp_ab["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(100),
            },
        )
        ch_ab, ab_outpoint = _wait_channel_ready_both(node_a, node_b, set())

        node_b.connect_peer(node_c)
        time.sleep(0.5)
        temp_bc = node_b.get_client().open_channel(
            {
                "pubkey": node_c.get_pubkey(),
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(100),
            }
        )
        self._accept_channel_with_retry(
            node_c,
            {
                "temporary_channel_id": temp_bc["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
                "tlc_fee_proportional_millionths": hex(100),
            },
        )
        ch_bc, bc_outpoint = _wait_channel_ready_both(node_b, node_c, set())

        node_a.connect_peer(node_d)
        time.sleep(0.5)
        temp_ad = node_a.get_client().open_channel(
            {
                "pubkey": node_d.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            node_d,
            {
                "temporary_channel_id": temp_ad["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_ad, _ = _wait_channel_ready_both(node_a, node_d, set())

        node_d.connect_peer(node_c)
        time.sleep(0.5)
        temp_dc = node_d.get_client().open_channel(
            {
                "pubkey": node_c.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            node_c,
            {
                "temporary_channel_id": temp_dc["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_dc, _ = _wait_channel_ready_both(node_d, node_c, set())

        for peer in (node_a, node_b, node_c, node_d):
            _wait_graph_ready(peer, 4)

        ab_a_init = int(_get_channel(node_a, ch_ab)["local_balance"], 16)
        ab_b_init = int(_get_channel(node_b, ch_ab)["local_balance"], 16)
        bc_b_init = int(_get_channel(node_b, ch_bc)["local_balance"], 16)
        bc_c_init = int(_get_channel(node_c, ch_bc)["local_balance"], 16)
        ad_a_init = int(_get_channel(node_a, ch_ad)["local_balance"], 16)
        ad_d_init = int(_get_channel(node_d, ch_ad)["local_balance"], 16)
        dc_d_init = int(_get_channel(node_d, ch_dc)["local_balance"], 16)
        dc_c_init = int(_get_channel(node_c, ch_dc)["local_balance"], 16)

        # 2. A 发 80 CKB：撞 B->C 余额不足并记住 80 CKB 流动性失败，改道 D->C 成功。
        fee_80 = _calc_forward_fee(80 * CKB, 1000)
        inv_80_a = node_c.get_client().new_invoice(
            {
                "amount": hex(80 * CKB),
                "currency": "Fibd",
                "description": "tlclim-09 initial 80ckb",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_80_a = inv_80_a["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": inv_80_a["invoice_address"]})
        self.wait_payment_state(node_a, ph_80_a, "Success", 60, 0.5)
        self.wait_invoice_state(node_c, ph_80_a, "Paid", 60, 0.5)
        pay_80_a = _single_try_client(node_a).get_payment({"payment_hash": ph_80_a})
        assert int(pay_80_a["fee"], 16) == fee_80, pay_80_a
        for node, ch in (
            (node_a, ch_ab),
            (node_b, ch_ab),
            (node_b, ch_bc),
            (node_c, ch_bc),
            (node_a, ch_ad),
            (node_d, ch_ad),
            (node_d, ch_dc),
            (node_c, ch_dc),
        ):
            _wait_active_tlc_count(node, ch, 0, timeout=60)
        for peer in (node_a, node_b, node_c, node_d):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            node_a, ch_ab, expected_local=ab_a_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch_ab, expected_local=ab_b_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch_bc, expected_local=bc_b_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_c, ch_bc, expected_local=bc_c_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_a,
            ch_ad,
            expected_local=ad_a_init - (80 * CKB + fee_80),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_ad,
            expected_local=ad_d_init + (80 * CKB + fee_80),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_dc,
            expected_local=dc_d_init - 80 * CKB,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_c,
            ch_dc,
            expected_local=dc_c_init + 80 * CKB,
            expected_active_tlcs=0,
        )

        # 3. B 占满 B->C（2/2）后 A 显式探测 B->C 触发 TlcNumberExceedLimit，释放后验证既有历史仍保留。
        bc_holds = []
        for idx in range(2):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = node_c.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-09 bc hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            node_b.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(node_c, ph, "Received", 60, 0.5)
            bc_holds.append((ph, pre))
        _wait_active_tlc_count(node_b, ch_bc, 2, timeout=60)
        _wait_active_tlc_count(node_c, ch_bc, 2, timeout=60)

        probe_inv = node_c.get_client().new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "tlclim-09 explicit slot probe",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        probe_ph = probe_inv["invoice"]["data"]["payment_hash"]
        probe_route = node_a.get_client().build_router(
            {
                "amount": hex(1 * CKB),
                "hops_info": [
                    {"pubkey": node_b.get_pubkey(), "channel_outpoint": ab_outpoint},
                    {"pubkey": node_c.get_pubkey(), "channel_outpoint": bc_outpoint},
                ],
            }
        )["router_hops"]
        node_a.get_client().send_payment_with_router(
            {"invoice": probe_inv["invoice_address"], "router": probe_route}
        )
        self.wait_payment_state(node_a, probe_ph, "Failed", 60, 0.5)
        probe_res = _single_try_client(node_a).get_payment({"payment_hash": probe_ph})
        assert probe_res["failed_error"] == "TlcNumberExceedLimit", probe_res
        for peer in (node_a, node_b, node_c, node_d):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            node_a, ch_ab, expected_local=ab_a_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b, ch_ab, expected_local=ab_b_init, expected_active_tlcs=0
        )
        _assert_channel_healthy(
            node_b,
            ch_bc,
            expected_local=bc_b_init,
            expected_offered=2 * CKB,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            node_c,
            ch_bc,
            expected_local=bc_c_init,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )

        node_c.get_client().settle_invoice(
            {"payment_hash": bc_holds[0][0], "payment_preimage": bc_holds[0][1]}
        )
        self.wait_payment_state(node_b, bc_holds[0][0], "Success", 60, 0.5)
        _wait_active_tlc_count(node_b, ch_bc, 1, timeout=60)
        _wait_active_tlc_count(node_c, ch_bc, 1, timeout=60)

        b_amt_before_second_80 = _count_log_occurrences(node_b, "TlcAmountExceedLimit")
        inv_80_b = node_c.get_client().new_invoice(
            {
                "amount": hex(80 * CKB),
                "currency": "Fibd",
                "description": "tlclim-09 second 80ckb avoids B->C",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_80_b = inv_80_b["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": inv_80_b["invoice_address"]})
        self.wait_payment_state(node_a, ph_80_b, "Success", 60, 0.5)
        self.wait_invoice_state(node_c, ph_80_b, "Paid", 60, 0.5)
        pay_80_b = _single_try_client(node_a).get_payment({"payment_hash": ph_80_b})
        assert int(pay_80_b["fee"], 16) == fee_80, pay_80_b
        assert (
            _count_log_occurrences(node_b, "TlcAmountExceedLimit")
            == b_amt_before_second_80
        ), "80 CKB should still avoid B->C based on preserved liquidity history"

        # 10 CKB 小额仍可经低费率 A->B->C 成功。
        fee_10 = _calc_forward_fee(10 * CKB, 100)
        inv_10 = node_c.get_client().new_invoice(
            {
                "amount": hex(10 * CKB),
                "currency": "Fibd",
                "description": "tlclim-09 small 10ckb via B->C",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        ph_10 = inv_10["invoice"]["data"]["payment_hash"]
        node_a.get_client().send_payment({"invoice": inv_10["invoice_address"]})
        self.wait_payment_state(node_a, ph_10, "Success", 60, 0.5)
        self.wait_invoice_state(node_c, ph_10, "Paid", 60, 0.5)
        pay_10 = _single_try_client(node_a).get_payment({"payment_hash": ph_10})
        assert int(pay_10["fee"], 16) == fee_10, pay_10
        for node, ch in (
            (node_a, ch_ab),
            (node_b, ch_ab),
            (node_a, ch_ad),
            (node_d, ch_ad),
            (node_d, ch_dc),
            (node_c, ch_dc),
        ):
            _wait_active_tlc_count(node, ch, 0, timeout=60)
        _wait_active_tlc_count(node_b, ch_bc, 1, timeout=60)
        _wait_active_tlc_count(node_c, ch_bc, 1, timeout=60)
        for peer in (node_a, node_b, node_c, node_d):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            node_a,
            ch_ab,
            expected_local=ab_a_init - (10 * CKB + fee_10),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_b,
            ch_ab,
            expected_local=ab_b_init + (10 * CKB + fee_10),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_b,
            ch_bc,
            expected_local=bc_b_init - 11 * CKB,
            expected_offered=1 * CKB,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            node_c,
            ch_bc,
            expected_local=bc_c_init + 11 * CKB,
            expected_received=1 * CKB,
            expected_active_tlcs=1,
        )
        _assert_channel_healthy(
            node_a,
            ch_ad,
            expected_local=ad_a_init - 2 * (80 * CKB + fee_80),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_ad,
            expected_local=ad_d_init + 2 * (80 * CKB + fee_80),
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_d,
            ch_dc,
            expected_local=dc_d_init - 160 * CKB,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            node_c,
            ch_dc,
            expected_local=dc_c_init + 160 * CKB,
            expected_active_tlcs=0,
        )

    # TEST-MAP: TLCLIM-10
    def test_concurrent_slot_contention_interleaved_settlement_and_shutdown(self):
        """
        1. 建立三节点 sender -> relay -> receiver（B->C 上限 2），用 2 笔 1 CKB 持单占满 B->C。
        2. 满槽期间并发发起 2 笔 1 CKB 支付，验证均报 TlcNumberExceedLimit 且零扣款。
        3. 交错结算 hold_0 与取消 hold_1 并并发发起 2 笔 2 CKB 支付，核对三端余额与转发费精确守恒及活跃 TLC 归零。
        4. 协作关闭 B->C 通道并核对双端进入 Closed 且无异常残留。
        """
        # 1. 拓扑：sender --(500 CKB)--> relay --(500 CKB, receiver max_tlc=2, fee=1000)--> receiver。
        sender, relay = self.fiber1, self.fiber2
        receiver = self.start_new_fiber(self.generate_account(10000))

        temp_ab = sender.get_client().open_channel(
            {
                "pubkey": relay.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            relay,
            {
                "temporary_channel_id": temp_ab["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_ab, _ = _wait_channel_ready_both(sender, relay, set())

        relay.connect_peer(receiver)
        time.sleep(0.5)
        temp_bc = relay.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "funding_amount": hex(500 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        self._accept_channel_with_retry(
            receiver,
            {
                "temporary_channel_id": temp_bc["temporary_channel_id"],
                "funding_amount": hex(50 * CKB + DEFAULT_MIN_DEPOSIT_CKB),
                "max_tlc_number_in_flight": hex(2),
                "tlc_fee_proportional_millionths": hex(1000),
            },
        )
        ch_bc, _ = _wait_channel_ready_both(relay, receiver, set())
        _wait_graph_ready(sender, 2)
        _wait_graph_ready(relay, 2)

        ab_sender_init = int(_get_channel(sender, ch_ab)["local_balance"], 16)
        ab_relay_init = int(_get_channel(relay, ch_ab)["local_balance"], 16)
        bc_relay_init = int(_get_channel(relay, ch_bc)["local_balance"], 16)
        bc_recv_init = int(_get_channel(receiver, ch_bc)["local_balance"], 16)

        holds = []
        for idx in range(2):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-10 hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender.get_client().send_payment({"invoice": inv["invoice_address"]})
            self.wait_invoice_state(receiver, ph, "Received", 60, 0.5)
            self.wait_payment_state(sender, ph, "Inflight", 60, 0.5)
            holds.append((ph, pre))

        # 2. 满槽期间并发发起 2 笔 1 CKB 支付，断言均报 TlcNumberExceedLimit。
        contend_invs = [
            receiver.get_client().new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-10 concurrent blocked {idx}",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                }
            )
            for idx in range(2)
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(
                    _single_try_client(sender).send_payment,
                    {"invoice": inv["invoice_address"]},
                )
                for inv in contend_invs
            ]
            for fut in futs:
                fut.result()
        for inv in contend_invs:
            ph = inv["invoice"]["data"]["payment_hash"]
            self.wait_payment_state(sender, ph, "Failed", 60, 0.5)
            res = _single_try_client(sender).get_payment({"payment_hash": ph})
            assert res["failed_error"] == "TlcNumberExceedLimit", res
        fee_1ckb = _calc_forward_fee(1 * CKB, 1000)
        for peer in (sender, relay, receiver):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            sender,
            ch_ab,
            expected_local=ab_sender_init,
            expected_offered=2 * (1 * CKB + fee_1ckb),
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            relay,
            ch_ab,
            expected_local=ab_relay_init,
            expected_received=2 * (1 * CKB + fee_1ckb),
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            relay,
            ch_bc,
            expected_local=bc_relay_init,
            expected_offered=2 * CKB,
            expected_active_tlcs=2,
        )
        _assert_channel_healthy(
            receiver,
            ch_bc,
            expected_local=bc_recv_init,
            expected_received=2 * CKB,
            expected_active_tlcs=2,
        )

        # 3. 交错结算 hold_0、取消 hold_1 并并发发起 2 笔 2 CKB 支付，校验精确守恒。
        receiver.get_client().settle_invoice(
            {"payment_hash": holds[0][0], "payment_preimage": holds[0][1]}
        )
        receiver.get_client().cancel_invoice({"payment_hash": holds[1][0]})
        self.wait_payment_state(sender, holds[0][0], "Success", 60, 0.5)
        self.wait_payment_state(sender, holds[1][0], "Failed", 60, 0.5)
        self.wait_invoice_state(receiver, holds[0][0], "Paid", 60, 0.5)
        self.wait_invoice_state(receiver, holds[1][0], "Cancelled", 60, 0.5)
        _wait_active_tlc_count(receiver, ch_bc, 0, timeout=60)

        rec_invs = [
            receiver.get_client().new_invoice(
                {
                    "amount": hex(2 * CKB),
                    "currency": "Fibd",
                    "description": f"tlclim-10 post-release concurrent {idx}",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                }
            )
            for idx in range(2)
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(
                    _single_try_client(sender).send_payment,
                    {"invoice": inv["invoice_address"]},
                )
                for inv in rec_invs
            ]
            for fut in futs:
                fut.result()
        for inv in rec_invs:
            ph = inv["invoice"]["data"]["payment_hash"]
            self.wait_payment_state(sender, ph, "Success", 60, 0.5)
            self.wait_invoice_state(receiver, ph, "Paid", 60, 0.5)

        _wait_active_tlc_count(sender, ch_ab, 0, timeout=60)
        _wait_active_tlc_count(relay, ch_ab, 0, timeout=60)
        _wait_active_tlc_count(relay, ch_bc, 0, timeout=60)
        _wait_active_tlc_count(receiver, ch_bc, 0, timeout=60)
        for peer in (sender, relay, receiver):
            _wait_no_pending_channels(peer)

        # 净结算：hold_0 (1 CKB) + 2 * 2 CKB = 5 CKB；hold_1 (1 CKB) 取消全额退回。
        total_principal = 5 * CKB
        total_fee = _calc_forward_fee(1 * CKB, 1000) + 2 * _calc_forward_fee(
            2 * CKB, 1000
        )
        _assert_channel_healthy(
            sender,
            ch_ab,
            expected_local=ab_sender_init - total_principal - total_fee,
            expected_offered=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            relay,
            ch_ab,
            expected_local=ab_relay_init + total_principal + total_fee,
            expected_received=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            relay,
            ch_bc,
            expected_local=bc_relay_init - total_principal,
            expected_offered=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            receiver,
            ch_bc,
            expected_local=bc_recv_init + total_principal,
            expected_received=0,
            expected_active_tlcs=0,
        )

        # 4. 协作关闭 B->C 通道并核对双端均完成链上关闭。
        relay.get_client().shutdown_channel(
            {
                "channel_id": ch_bc,
                "close_script": self.get_account_script(relay.account_private),
                "fee_rate": "0x3fc",
            }
        )
        self.wait_for_channel_state(
            relay.get_client(),
            receiver.get_pubkey(),
            "Closed",
            timeout=120,
            include_closed=True,
            channel_id=ch_bc,
        )
        self.wait_for_channel_state(
            receiver.get_client(),
            relay.get_pubkey(),
            "Closed",
            timeout=120,
            include_closed=True,
            channel_id=ch_bc,
        )
        closed_relay = _get_channel(relay, ch_bc, include_closed=True)
        closed_recv = _get_channel(receiver, ch_bc, include_closed=True)
        assert closed_relay["state"]["state_name"] == "Closed", closed_relay
        assert closed_recv["state"]["state_name"] == "Closed", closed_recv
        assert closed_relay["shutdown_transaction_hash"] is not None, closed_relay
        assert (
            closed_relay["shutdown_transaction_hash"]
            == closed_recv["shutdown_transaction_hash"]
        )
        for peer in (sender, relay, receiver):
            _wait_no_pending_channels(peer)
        _assert_channel_healthy(
            sender,
            ch_ab,
            expected_local=ab_sender_init - total_principal - total_fee,
            expected_offered=0,
            expected_active_tlcs=0,
        )
        _assert_channel_healthy(
            relay,
            ch_ab,
            expected_local=ab_relay_init + total_principal + total_fee,
            expected_received=0,
            expected_active_tlcs=0,
        )
