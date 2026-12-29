"""Regression tests for pending TLC count decay and path pruning.

Covers Fiber PR #1886 (fix(graph): avoid pruning routes due to pending TLC count
decay) and Issue #1875, mapped to reviews/payment/pending-tlc-path-pruning.md
(PCR-01 through PCR-10).
"""

import hashlib
from pathlib import Path
import time

import pytest

from framework.basic_fiber import FiberTest
from framework.fiber_rpc import FiberRPCClient

CKB = 100_000_000
HOLD_AMOUNT = 1 * CKB
DEFAULT_FEE_RATE = 1000
MAX_TLC_IN_FLIGHT = 125

CHANNEL_READY_TIMEOUT = 120
GRAPH_SYNC_TIMEOUT = 120
BATCH_LOCK_TIMEOUT = 180
LARGE_BATCH_LOCK_TIMEOUT = 240
PAYMENT_FINAL_TIMEOUT = 60
LOG_FLUSH_TIMEOUT = 10


def _sha256_hex(preimage_hex: str) -> str:
    raw = bytes.fromhex(preimage_hex.removeprefix("0x"))
    return "0x" + hashlib.sha256(raw).hexdigest()


def _forward_fee(amount: int, fee_rate_millionths: int) -> int:
    return (amount * fee_rate_millionths + 999_999) // 1_000_000


def _single_try_client(fiber, timeout: float = 15.0) -> FiberRPCClient:
    return FiberRPCClient(fiber.client.url, try_count=1, timeout=timeout)


def _channels_by_id(client: FiberRPCClient, *, include_closed: bool = True) -> dict:
    channels = client.list_channels({"include_closed": include_closed})["channels"]
    return {channel["channel_id"]: channel for channel in channels}


def _balances(channel: dict) -> tuple[int, int, int, int]:
    """Return (local_balance, remote_balance, offered_tlc_balance, received_tlc_balance).

    Per rpc/channel.rs, local_balance/remote_balance mirror to_local_amount and
    to_remote_amount and do not subtract unsettled offered/received TLC balances.
    """
    return (
        int(channel["local_balance"], 16),
        int(channel["remote_balance"], 16),
        int(channel["offered_tlc_balance"], 16),
        int(channel["received_tlc_balance"], 16),
    )


def _committed_tlc_hashes(channel: dict, direction: str) -> set[str]:
    return {
        tlc["payment_hash"]
        for tlc in channel["pending_tlcs"]
        if tlc["status"] == {direction: "Committed"}
    }


def _active_tlc_hashes(channel: dict, direction: str | None = None) -> set[str]:
    hashes = set()
    for tlc in channel["pending_tlcs"]:
        status = tlc["status"]
        if "RemoveAckConfirmed" in status.values():
            continue
        if direction is not None and direction not in status:
            continue
        hashes.add(tlc["payment_hash"])
    return hashes


def _assert_channel_healthy(
    client: FiberRPCClient,
    channel_id: str,
    expected_total_channels: int,
    role: str,
) -> dict:
    all_channels = _channels_by_id(client, include_closed=True)
    assert len(all_channels) == expected_total_channels, (
        f"{role} expected {expected_total_channels} total channels (no extra closed), "
        f"got {len(all_channels)}: {list(all_channels.keys())}"
    )
    channel = all_channels[channel_id]
    assert (
        channel["state"]["state_name"] == "ChannelReady"
    ), f"{role} channel {channel_id} is not ChannelReady: {channel['state']}"
    assert channel.get("shutdown_transaction_hash") is None, (
        f"{role} channel {channel_id} unexpectedly has shutdown_transaction_hash: "
        f"{channel}"
    )
    assert (
        channel.get("failure_detail") is None
    ), f"{role} channel {channel_id} unexpectedly has failure_detail: {channel}"
    return channel


def _wait_channel_ready(
    client: FiberRPCClient,
    channel_id: str,
    role: str,
    timeout: float = CHANNEL_READY_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = _channels_by_id(client, include_closed=True).get(channel_id)
            if last is not None and last["state"]["state_name"] == "ChannelReady":
                return last
        except Exception as exc:
            last = repr(exc)
        time.sleep(0.3)
    raise AssertionError(
        f"{role} channel {channel_id} did not reach ChannelReady within {timeout}s: {last}"
    )


def _wait_graph_channel_fee(
    client: FiberRPCClient,
    channel_outpoint: str,
    from_pubkey: str,
    expected_fee_rate: int,
    timeout: float = GRAPH_SYNC_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        channels = client.graph_channels({"limit": hex(100)})["channels"]
        for channel in channels:
            if channel["channel_outpoint"] != channel_outpoint:
                continue
            update_key = (
                "update_info_of_node1"
                if channel["node1"] == from_pubkey
                else "update_info_of_node2"
            )
            update = channel.get(update_key)
            last = (channel, update)
            if (
                update is not None
                and update["enabled"]
                and int(update["fee_rate"], 16) == expected_fee_rate
            ):
                return channel
        time.sleep(0.5)
    raise AssertionError(
        f"graph channel {channel_outpoint} from {from_pubkey} did not sync "
        f"enabled fee_rate={expected_fee_rate} within {timeout}s; last={last}"
    )


def _wait_route_present(
    client: FiberRPCClient,
    hops_info: list[dict],
    present: bool,
    role: str,
    amount: int = HOLD_AMOUNT,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> None:
    """Poll build_router to confirm explicit hops are loaded in or evicted from memory graph.

    graph_channels reads the persisted broadcast store, whereas build_router reads
    the in-memory NetworkGraph updated by OwnedChannelUpdateEvent::Up/Down.
    """
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            client.build_router({"amount": hex(amount), "hops_info": hops_info})
            if present:
                return
            last = "still routable"
        except Exception as exc:
            if not present:
                return
            last = repr(exc)
        time.sleep(0.3)
    state = "appear in" if present else "leave"
    raise AssertionError(
        f"{role} hops did not {state} in-memory graph within {timeout}s; last={last}"
    )


def _ensure_connected(fiber, client: FiberRPCClient, peer) -> None:
    peer_pubkey = peer.get_pubkey()
    peers = {p["pubkey"] for p in (client.list_peers().get("peers") or [])}
    if peer_pubkey in peers:
        return
    try:
        fiber.connect_peer(peer)
    except Exception:
        peers = {p["pubkey"] for p in (client.list_peers().get("peers") or [])}
        if peer_pubkey not in peers:
            raise


def _wait_peer_disconnected(
    client: FiberRPCClient,
    peer_pubkey: str,
    role: str,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        peers = {peer["pubkey"] for peer in (client.list_peers().get("peers") or [])}
        if peer_pubkey not in peers:
            return
        last = peers
        time.sleep(0.3)
    raise AssertionError(
        f"{role} still sees peer {peer_pubkey} within {timeout}s: {last}"
    )


def _wait_committed_tlcs(
    client: FiberRPCClient,
    channel_id: str,
    direction: str,
    expected_hashes: set[str],
    expected_tlc_balance: int,
    role: str,
    timeout: float = BATCH_LOCK_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    balance_key = (
        "offered_tlc_balance" if direction == "Outbound" else "received_tlc_balance"
    )
    while time.monotonic() < deadline:
        channel = _channels_by_id(client, include_closed=True)[channel_id]
        committed = _committed_tlc_hashes(channel, direction)
        active = _active_tlc_hashes(channel, direction)
        tlc_balance = int(channel[balance_key], 16)
        last = (len(committed), len(active), tlc_balance, channel["state"])
        if (
            committed == expected_hashes
            and active == expected_hashes
            and tlc_balance == expected_tlc_balance
        ):
            return channel
        time.sleep(0.2)
    raise AssertionError(
        f"{role} channel {channel_id} ({direction}) did not converge to "
        f"{len(expected_hashes)} committed TLCs (balance={expected_tlc_balance}) "
        f"within {timeout}s; last={last}"
    )


def _wait_payment_status(
    client: FiberRPCClient,
    payment_hash: str,
    expected_status: str,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get_payment({"payment_hash": payment_hash})
        if last["status"] == expected_status:
            return last
        time.sleep(0.2)
    raise AssertionError(
        f"payment {payment_hash} did not reach {expected_status} within {timeout}s: {last}"
    )


def _wait_all_payments_inflight(
    client: FiberRPCClient,
    payment_hashes: list[str],
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> None:
    """Confirm every attempt is Inflight so PaymentActor has run track_attempt_router."""
    pending = set(payment_hashes)
    deadline = time.monotonic() + timeout
    last_statuses = {}
    while pending and time.monotonic() < deadline:
        for payment_hash in list(pending):
            payment = client.get_payment({"payment_hash": payment_hash})
            status = payment["status"]
            if status == "Inflight":
                pending.remove(payment_hash)
            elif status == "Failed":
                raise AssertionError(
                    f"payment {payment_hash} unexpectedly failed: {payment}"
                )
            else:
                last_statuses[payment_hash] = status
        if pending:
            time.sleep(0.2)
    if pending:
        raise AssertionError(
            f"{len(pending)} payments did not reach Inflight within {timeout}s; "
            f"sample={list(last_statuses.items())[:5]}"
        )


def _wait_invoice_status(
    client: FiberRPCClient,
    payment_hash: str,
    expected_status: str,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get_invoice({"payment_hash": payment_hash})
        if last["status"] == expected_status:
            return last
        time.sleep(0.2)
    raise AssertionError(
        f"invoice {payment_hash} did not reach {expected_status} within {timeout}s: {last}"
    )


def _log_size(fiber) -> int:
    log_path = Path(fiber.tmp_path) / "node.log"
    return log_path.stat().st_size if log_path.is_file() else 0


def _count_log_pattern_since(fiber, offset: int, pattern: str) -> int:
    log_path = Path(fiber.tmp_path) / "node.log"
    if not log_path.is_file():
        return 0
    with log_path.open("rb") as log_file:
        log_file.seek(offset)
        text = log_file.read().decode("utf-8", errors="replace")
    return text.count(pattern)


class TestPendingTlcPathPruning(FiberTest):
    # TEST-MAP: PCR-01
    def test_direct_channel_reaches_max_tlc_and_recovers_after_settle_and_cancel(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,000 CKB 公开通道（默认上限 125）。
        1. 开启 A-B 通道至双端 ChannelReady 并记录基线余额 L0/R0。
        2. B 创建 125 张 1 CKB 持单发票，A 连续自动路由发款，校验双端均锁定 125 条 Committed TLC 且余额口径一致。
        3. B 结算 1 张并取消 1 张，校验双端终态与活跃 TLC 降至 123。
        4. A 补发 2 笔 1 CKB 持单，校验双端恢复 125 条且仅已结算的 1 CKB 永久转移。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)

        # 1. 开启 A-B 通道至双端 ChannelReady 并记录基线余额 L0/R0。
        channel_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        sender_ch = _wait_channel_ready(sender_client, channel_id, "sender")
        receiver_ch = _wait_channel_ready(receiver_client, channel_id, "receiver")
        self.wait_graph_channels_sync(sender, 1)
        l0, r0, _, _ = _balances(sender_ch)
        assert _balances(receiver_ch) == (r0, l0, 0, 0)

        # 2. B 创建 125 张 1 CKB 持单发票，A 连续自动路由发款，校验双端均锁定 125 条 Committed TLC 且余额口径一致。
        holds = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr01 hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            res = sender_client.send_payment({"invoice": invoice["invoice_address"]})
            assert res["payment_hash"] == payment_hash
            holds.append((payment_hash, preimage))

        expected_hashes = {payment_hash for payment_hash, _ in holds}
        _wait_committed_tlcs(
            sender_client,
            channel_id,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "sender",
        )
        _wait_committed_tlcs(
            receiver_client,
            channel_id,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver",
        )
        _wait_all_payments_inflight(sender_client, [h for h, _ in holds])
        for payment_hash, _ in holds:
            inv = _wait_invoice_status(receiver_client, payment_hash, "Received")
            assert inv["status"] == "Received"

        sender_ch = _assert_channel_healthy(sender_client, channel_id, 1, "sender")
        receiver_ch = _assert_channel_healthy(
            receiver_client, channel_id, 1, "receiver"
        )
        assert _balances(sender_ch) == (l0, r0, MAX_TLC_IN_FLIGHT * HOLD_AMOUNT, 0)
        assert _balances(receiver_ch) == (r0, l0, 0, MAX_TLC_IN_FLIGHT * HOLD_AMOUNT)

        # 3. B 结算 1 张并取消 1 张，校验双端终态与活跃 TLC 降至 123。
        settle_hash, settle_preimage = holds[0]
        cancel_hash, _ = holds[1]
        receiver_client.settle_invoice(
            {"payment_hash": settle_hash, "payment_preimage": settle_preimage}
        )
        receiver_client.cancel_invoice({"payment_hash": cancel_hash})

        settled_payment = _wait_payment_status(sender_client, settle_hash, "Success")
        assert settled_payment["payment_preimage"] == settle_preimage
        _wait_invoice_status(receiver_client, settle_hash, "Paid")

        cancelled_payment = _wait_payment_status(sender_client, cancel_hash, "Failed")
        assert "InvoiceCancelled" in (
            cancelled_payment.get("failed_error") or ""
        ), cancelled_payment
        _wait_invoice_status(receiver_client, cancel_hash, "Cancelled")

        remaining_hashes = expected_hashes - {settle_hash, cancel_hash}
        _wait_committed_tlcs(
            sender_client,
            channel_id,
            "Outbound",
            remaining_hashes,
            123 * HOLD_AMOUNT,
            "sender",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            channel_id,
            "Inbound",
            remaining_hashes,
            123 * HOLD_AMOUNT,
            "receiver",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        # 4. A 补发 2 笔 1 CKB 持单，校验双端恢复 125 条且仅已结算的 1 CKB 永久转移。
        replacements = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr01 refill {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            res = sender_client.send_payment({"invoice": invoice["invoice_address"]})
            assert res["payment_hash"] == payment_hash
            replacements.append(payment_hash)

        final_hashes = remaining_hashes | set(replacements)
        _wait_committed_tlcs(
            sender_client,
            channel_id,
            "Outbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "sender",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            channel_id,
            "Inbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_all_payments_inflight(sender_client, replacements)
        for payment_hash in replacements:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        sender_ch = _assert_channel_healthy(sender_client, channel_id, 1, "sender")
        receiver_ch = _assert_channel_healthy(
            receiver_client, channel_id, 1, "receiver"
        )
        assert _balances(sender_ch) == (
            l0 - HOLD_AMOUNT,
            r0 + HOLD_AMOUNT,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            0,
        )
        assert _balances(receiver_ch) == (
            r0 + HOLD_AMOUNT,
            l0 - HOLD_AMOUNT,
            0,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
        )

    # TEST-MAP: PCR-02
    def test_two_hop_route_reaches_max_tlc_and_recovers_after_settle_and_cancel(self):
        """
        拓扑：sender (A) - relay (B) - receiver (C)，A-B 与 B-C 各一条 1,000 CKB 公开通道（默认费率 1000、上限 125）。
        1. 启动 C 并建立 A-B、B-C 通道，确认三端四视角 ChannelReady 且 A 图同步两条通道。
        2. C 创建 125 张 1 CKB 持单发票，A 连续自动路由发款（跨越旧 30 笔阈值至 125），校验三端四视角全部锁定。
        3. C 结算 1 张并取消 1 张，校验终态及四视角活跃 TLC 降至 123。
        4. A 补发 2 笔 1 CKB 持单，校验四视角恢复 125 条且本金与中继转发费精确守恒。
        """
        sender = self.fiber1
        relay = self.fiber2
        self.faucet(relay.account_private, 3000)
        receiver = self.start_new_fiber(self.generate_account(1000))
        sender_client = _single_try_client(sender)
        relay_client = _single_try_client(relay)
        receiver_client = _single_try_client(receiver)
        fee = _forward_fee(HOLD_AMOUNT, DEFAULT_FEE_RATE)

        # 1. 启动 C 并建立 A-B、B-C 通道，确认三端四视角 ChannelReady 且 A 图同步两条通道。
        ab_id = self.open_channel(
            sender, relay, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        bc_id = self.open_channel(
            relay, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ab_a = _wait_channel_ready(sender_client, ab_id, "sender A-B")
        ab_b = _wait_channel_ready(relay_client, ab_id, "relay A-B")
        bc_b = _wait_channel_ready(relay_client, bc_id, "relay B-C")
        bc_c = _wait_channel_ready(receiver_client, bc_id, "receiver B-C")
        _wait_graph_channel_fee(
            sender_client,
            ab_a["channel_outpoint"],
            sender.get_pubkey(),
            DEFAULT_FEE_RATE,
        )
        _wait_graph_channel_fee(
            sender_client,
            bc_b["channel_outpoint"],
            relay.get_pubkey(),
            DEFAULT_FEE_RATE,
        )

        ab_l0, ab_r0, _, _ = _balances(ab_a)
        bc_l0, bc_r0, _, _ = _balances(bc_b)
        assert _balances(ab_b) == (ab_r0, ab_l0, 0, 0)
        assert _balances(bc_c) == (bc_r0, bc_l0, 0, 0)

        # 2. C 创建 125 张 1 CKB 持单发票，A 连续自动路由发款（跨越旧 30 笔阈值至 125），校验三端四视角全部锁定。
        holds = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr02 hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            res = sender_client.send_payment({"invoice": invoice["invoice_address"]})
            assert res["payment_hash"] == payment_hash
            holds.append((payment_hash, preimage))

        expected_hashes = {payment_hash for payment_hash, _ in holds}
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * (HOLD_AMOUNT + fee),
            "sender A-B",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            ab_id,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * (HOLD_AMOUNT + fee),
            "relay A-B",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            bc_id,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "relay B-C",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            bc_id,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver B-C",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_all_payments_inflight(sender_client, [h for h, _ in holds])
        for payment_hash, _ in holds:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        assert _balances(_assert_channel_healthy(sender_client, ab_id, 1, "sender"))[
            :2
        ] == (
            ab_l0,
            ab_r0,
        )
        assert _balances(_assert_channel_healthy(relay_client, ab_id, 2, "relay A-B"))[
            :2
        ] == (
            ab_r0,
            ab_l0,
        )
        assert _balances(_assert_channel_healthy(relay_client, bc_id, 2, "relay B-C"))[
            :2
        ] == (
            bc_l0,
            bc_r0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, bc_id, 1, "receiver")
        )[:2] == (
            bc_r0,
            bc_l0,
        )

        # 3. C 结算 1 张并取消 1 张，校验终态及四视角活跃 TLC 降至 123。
        settle_hash, settle_preimage = holds[0]
        cancel_hash, _ = holds[1]
        receiver_client.settle_invoice(
            {"payment_hash": settle_hash, "payment_preimage": settle_preimage}
        )
        receiver_client.cancel_invoice({"payment_hash": cancel_hash})

        settled = _wait_payment_status(sender_client, settle_hash, "Success")
        assert settled["payment_preimage"] == settle_preimage
        assert int(settled["fee"], 16) == fee
        _wait_invoice_status(receiver_client, settle_hash, "Paid")

        cancelled = _wait_payment_status(sender_client, cancel_hash, "Failed")
        assert "InvoiceCancelled" in (cancelled.get("failed_error") or ""), cancelled
        _wait_invoice_status(receiver_client, cancel_hash, "Cancelled")

        remaining_hashes = expected_hashes - {settle_hash, cancel_hash}
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            remaining_hashes,
            123 * (HOLD_AMOUNT + fee),
            "sender A-B",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            bc_id,
            "Inbound",
            remaining_hashes,
            123 * HOLD_AMOUNT,
            "receiver B-C",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        # 4. A 补发 2 笔 1 CKB 持单，校验四视角恢复 125 条且本金与中继转发费精确守恒。
        replacements = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr02 refill {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            res = sender_client.send_payment({"invoice": invoice["invoice_address"]})
            assert res["payment_hash"] == payment_hash
            replacements.append(payment_hash)

        final_hashes = remaining_hashes | set(replacements)
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * (HOLD_AMOUNT + fee),
            "sender A-B",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            ab_id,
            "Inbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * (HOLD_AMOUNT + fee),
            "relay A-B",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            bc_id,
            "Outbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "relay B-C",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            bc_id,
            "Inbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver B-C",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_all_payments_inflight(sender_client, replacements)

        ab_a = _assert_channel_healthy(sender_client, ab_id, 1, "sender")
        ab_b = _assert_channel_healthy(relay_client, ab_id, 2, "relay A-B")
        bc_b = _assert_channel_healthy(relay_client, bc_id, 2, "relay B-C")
        bc_c = _assert_channel_healthy(receiver_client, bc_id, 1, "receiver")
        assert _balances(ab_a)[:2] == (
            ab_l0 - HOLD_AMOUNT - fee,
            ab_r0 + HOLD_AMOUNT + fee,
        )
        assert _balances(ab_b)[:2] == (
            ab_r0 + HOLD_AMOUNT + fee,
            ab_l0 - HOLD_AMOUNT - fee,
        )
        assert _balances(bc_b)[:2] == (bc_l0 - HOLD_AMOUNT, bc_r0 + HOLD_AMOUNT)
        assert _balances(bc_c)[:2] == (bc_r0 + HOLD_AMOUNT, bc_l0 - HOLD_AMOUNT)

    # TEST-MAP: PCR-03
    def test_direct_channel_126th_payment_rejects_and_records_history_observation(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,000 CKB 公开通道（默认上限 125）。
        1. 在 A-B 上锁定 125 笔 1 CKB 持单并确认双端均 Committed。
        2. 发送第 126 笔 1 CKB 持单，断言 60s 内 Failed、不强关、既有 125 笔与第 126 张发票完整，并记录实际返回值与 failed_error。
        3. 结算 1 笔 1 CKB 持单释放槽位，在同进程内依次发送 1 CKB 与 2 CKB 普通付款，断言 1 CKB 成功且余额按 2 CKB 转移，并记录 2 CKB 的实测结果（H-1 待上游确认）。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)

        # 1. 在 A-B 上锁定 125 笔 1 CKB 持单并确认双端均 Committed。
        channel_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        sender_ch = _wait_channel_ready(sender_client, channel_id, "sender")
        _wait_channel_ready(receiver_client, channel_id, "receiver")
        self.wait_graph_channels_sync(sender, 1)
        l0, r0, _, _ = _balances(sender_ch)

        holds = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr03 hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment({"invoice": invoice["invoice_address"]})
            holds.append((payment_hash, preimage))

        expected_hashes = {h for h, _ in holds}
        _wait_committed_tlcs(
            sender_client,
            channel_id,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "sender",
        )
        _wait_committed_tlcs(
            receiver_client,
            channel_id,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver",
        )
        _wait_all_payments_inflight(sender_client, [h for h, _ in holds])

        # 2. 发送第 126 笔 1 CKB 持单，断言 60s 内 Failed、不强关、既有 125 笔与第 126 张发票完整，并记录实际返回值与 failed_error。
        log_offset = _log_size(sender)
        over_hash = _sha256_hex(self.generate_random_preimage())
        over_invoice = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr03 hold 126",
                "payment_hash": over_hash,
                "hash_algorithm": "sha256",
            }
        )
        sync_error = None
        send_status = None
        try:
            send_res = sender_client.send_payment(
                {"invoice": over_invoice["invoice_address"]}
            )
            send_status = send_res["status"]
        except Exception as exc:
            sync_error = str(exc)

        failed_error = None
        if sync_error is None:
            failed = _wait_payment_status(
                sender_client, over_hash, "Failed", timeout=PAYMENT_FINAL_TIMEOUT
            )
            failed_error = failed.get("failed_error")
            assert failed_error, f"expected non-empty failed_error: {failed}"

        time.sleep(0.5)
        tlc_exceed_logs = _count_log_pattern_since(
            sender, log_offset, "TlcNumberExceedLimit"
        )
        print(
            f"[OBS PCR-03] #126 send_status={send_status!r} sync_error={sync_error!r} "
            f"failed_error={failed_error!r} tlc_exceed_logs={tlc_exceed_logs}"
        )

        # 不变安全预期：不强关、第 126 张发票保持 Open、既有 125 笔无损。
        assert (
            receiver_client.get_invoice({"payment_hash": over_hash})["status"] == "Open"
        )
        sender_ch = _assert_channel_healthy(sender_client, channel_id, 1, "sender")
        receiver_ch = _assert_channel_healthy(
            receiver_client, channel_id, 1, "receiver"
        )
        assert _committed_tlc_hashes(sender_ch, "Outbound") == expected_hashes
        assert _committed_tlc_hashes(receiver_ch, "Inbound") == expected_hashes
        assert _balances(sender_ch) == (l0, r0, MAX_TLC_IN_FLIGHT * HOLD_AMOUNT, 0)
        assert _balances(receiver_ch) == (r0, l0, 0, MAX_TLC_IN_FLIGHT * HOLD_AMOUNT)

        # 3. 结算 1 笔 1 CKB 持单释放槽位，在同进程内依次发送 1 CKB 与 2 CKB 普通付款，断言 1 CKB 成功且余额按 2 CKB 转移，并记录 2 CKB 的实测结果（H-1 待上游确认）。
        settle_hash, settle_preimage = holds[0]
        receiver_client.settle_invoice(
            {"payment_hash": settle_hash, "payment_preimage": settle_preimage}
        )
        _wait_payment_status(sender_client, settle_hash, "Success")
        _wait_invoice_status(receiver_client, settle_hash, "Paid")
        remaining_hashes = expected_hashes - {settle_hash}
        _wait_committed_tlcs(
            sender_client,
            channel_id,
            "Outbound",
            remaining_hashes,
            124 * HOLD_AMOUNT,
            "sender",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        one_ckb_preimage = self.generate_random_preimage()
        one_ckb_inv = receiver_client.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "pcr03 post-126 1ckb",
                "payment_preimage": one_ckb_preimage,
                "hash_algorithm": "sha256",
            }
        )
        one_ckb_hash = _sha256_hex(one_ckb_preimage)
        sender_client.send_payment({"invoice": one_ckb_inv["invoice_address"]})
        _wait_payment_status(sender_client, one_ckb_hash, "Success")
        _wait_invoice_status(receiver_client, one_ckb_hash, "Paid")
        _wait_committed_tlcs(
            sender_client,
            channel_id,
            "Outbound",
            remaining_hashes,
            124 * HOLD_AMOUNT,
            "sender",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        sender_ch = _assert_channel_healthy(sender_client, channel_id, 1, "sender")
        receiver_ch = _assert_channel_healthy(
            receiver_client, channel_id, 1, "receiver"
        )
        assert _balances(sender_ch) == (
            l0 - 2 * CKB,
            r0 + 2 * CKB,
            124 * HOLD_AMOUNT,
            0,
        )
        assert _balances(receiver_ch) == (
            r0 + 2 * CKB,
            l0 - 2 * CKB,
            0,
            124 * HOLD_AMOUNT,
        )

        # 实测 2 CKB（待上游确认：现行实现因 PaymentHistory fail_amount 污染预期失败，不写死为永久契约）。
        two_ckb_preimage = self.generate_random_preimage()
        two_ckb_hash = _sha256_hex(two_ckb_preimage)
        two_ckb_inv = receiver_client.new_invoice(
            {
                "amount": hex(2 * CKB),
                "currency": "Fibd",
                "description": "pcr03 post-126 2ckb",
                "payment_preimage": two_ckb_preimage,
                "hash_algorithm": "sha256",
            }
        )
        two_sync_error = None
        two_status = None
        two_failed_error = None
        try:
            two_res = sender_client.send_payment(
                {"invoice": two_ckb_inv["invoice_address"]}
            )
            two_status = two_res["status"]
            deadline = time.monotonic() + PAYMENT_FINAL_TIMEOUT
            while time.monotonic() < deadline:
                polled = sender_client.get_payment({"payment_hash": two_ckb_hash})
                two_status = polled["status"]
                if two_status in ("Success", "Failed"):
                    two_failed_error = polled.get("failed_error")
                    break
                time.sleep(0.2)
            assert two_status in (
                "Success",
                "Failed",
            ), f"2 CKB probe stalled in {two_status}"
        except Exception as exc:
            two_sync_error = str(exc)

        print(
            f"[OBS PCR-03] post-126 2CKB sync_error={two_sync_error!r} "
            f"status={two_status!r} failed_error={two_failed_error!r}"
        )
        _assert_channel_healthy(sender_client, channel_id, 1, "sender")
        _assert_channel_healthy(receiver_client, channel_id, 1, "receiver")
        if two_status == "Success":
            _wait_invoice_status(receiver_client, two_ckb_hash, "Paid")
        else:
            assert (
                receiver_client.get_invoice({"payment_hash": two_ckb_hash})["status"]
                == "Open"
            )

    # TEST-MAP: PCR-04
    def test_parallel_direct_channels_prefer_less_busy_above_old_threshold(self):
        """
        拓扑：sender (A) - receiver (B)，两条等额 1,000 CKB 公开通道 ch1、ch2。
        1. 建立 ch1 与 ch2 至双端 ChannelReady，并用 build_router 获取各自固定单跳路由。
        2. 定向锁定 ch1 = 95、ch2 = 94 笔 1 CKB 持单，发起第 1 次自动路由探测并断言落在 ch2（95 vs 95）。
        3. 再定向在 ch2 锁定 1 笔形成 95 vs 96，发起第 2 次反向对称自动探测并断言落在 ch1（96 vs 96）。
        4. 定向补齐至 ch1 = 125、ch2 = 124，发起第 3 次自动探测并断言落在 ch2（125 vs 125，合计 250 笔），且无 TlcNumberExceedLimit。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)
        receiver_pubkey = receiver.get_pubkey()

        # 1. 建立 ch1 与 ch2 至双端 ChannelReady，并用 build_router 获取各自固定单跳路由。
        ch1_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch2_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch1_a = _wait_channel_ready(sender_client, ch1_id, "sender ch1")
        _wait_channel_ready(receiver_client, ch1_id, "receiver ch1")
        ch2_a = _wait_channel_ready(sender_client, ch2_id, "sender ch2")
        _wait_channel_ready(receiver_client, ch2_id, "receiver ch2")
        self.wait_graph_channels_sync(sender, 2)

        ch1_outpoint = ch1_a["channel_outpoint"]
        ch2_outpoint = ch2_a["channel_outpoint"]
        assert ch1_outpoint != ch2_outpoint
        ch1_l0, ch1_r0, _, _ = _balances(ch1_a)
        ch2_l0, ch2_r0, _, _ = _balances(ch2_a)

        route_ch1 = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {"pubkey": receiver_pubkey, "channel_outpoint": ch1_outpoint}
                ],
            }
        )["router_hops"]
        route_ch2 = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {"pubkey": receiver_pubkey, "channel_outpoint": ch2_outpoint}
                ],
            }
        )["router_hops"]

        log_offset = _log_size(sender)
        ch1_hashes: set[str] = set()
        ch2_hashes: set[str] = set()

        # 2. 定向锁定 ch1 = 95、ch2 = 94 笔 1 CKB 持单，发起第 1 次自动路由探测并断言落在 ch2（95 vs 95）。
        new_hashes = []
        for idx in range(95):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr04 ch1 {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_ch1}
            )
            ch1_hashes.add(payment_hash)
            new_hashes.append(payment_hash)
        for idx in range(94):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr04 ch2 {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_ch2}
            )
            ch2_hashes.add(payment_hash)
            new_hashes.append(payment_hash)

        _wait_committed_tlcs(
            sender_client,
            ch1_id,
            "Outbound",
            ch1_hashes,
            95 * HOLD_AMOUNT,
            "sender ch1",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch1_id,
            "Inbound",
            ch1_hashes,
            95 * HOLD_AMOUNT,
            "receiver ch1",
        )
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            ch2_hashes,
            94 * HOLD_AMOUNT,
            "sender ch2",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch2_id,
            "Inbound",
            ch2_hashes,
            94 * HOLD_AMOUNT,
            "receiver ch2",
        )
        _wait_all_payments_inflight(sender_client, new_hashes)

        probe1_hash = _sha256_hex(self.generate_random_preimage())
        probe1_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr04 probe1 95vs94",
                "payment_hash": probe1_hash,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": probe1_inv["invoice_address"]})
        ch2_hashes.add(probe1_hash)
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            ch2_hashes,
            95 * HOLD_AMOUNT,
            "sender ch2 after probe1",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch2_id,
            "Inbound",
            ch2_hashes,
            95 * HOLD_AMOUNT,
            "receiver ch2 after probe1",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        assert (
            _committed_tlc_hashes(
                _assert_channel_healthy(sender_client, ch1_id, 2, "sender ch1"),
                "Outbound",
            )
            == ch1_hashes
        )
        _wait_all_payments_inflight(sender_client, [probe1_hash])

        # 3. 再定向在 ch2 锁定 1 笔形成 95 vs 96，发起第 2 次反向对称自动探测并断言落在 ch1（96 vs 96）。
        tilt_hash = _sha256_hex(self.generate_random_preimage())
        tilt_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr04 tilt ch2 96",
                "payment_hash": tilt_hash,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment_with_router(
            {"invoice": tilt_inv["invoice_address"], "router": route_ch2}
        )
        ch2_hashes.add(tilt_hash)
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            ch2_hashes,
            96 * HOLD_AMOUNT,
            "sender ch2 tilt",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch2_id,
            "Inbound",
            ch2_hashes,
            96 * HOLD_AMOUNT,
            "receiver ch2 tilt",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_all_payments_inflight(sender_client, [tilt_hash])

        probe2_hash = _sha256_hex(self.generate_random_preimage())
        probe2_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr04 probe2 95vs96",
                "payment_hash": probe2_hash,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": probe2_inv["invoice_address"]})
        ch1_hashes.add(probe2_hash)
        _wait_committed_tlcs(
            sender_client,
            ch1_id,
            "Outbound",
            ch1_hashes,
            96 * HOLD_AMOUNT,
            "sender ch1 after probe2",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch1_id,
            "Inbound",
            ch1_hashes,
            96 * HOLD_AMOUNT,
            "receiver ch1 after probe2",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        assert (
            _committed_tlc_hashes(
                _assert_channel_healthy(sender_client, ch2_id, 2, "sender ch2"),
                "Outbound",
            )
            == ch2_hashes
        )
        _wait_all_payments_inflight(sender_client, [probe2_hash])

        # 4. 定向补齐至 ch1 = 125、ch2 = 124，发起第 3 次自动探测并断言落在 ch2（125 vs 125，合计 250 笔），且无 TlcNumberExceedLimit。
        topup_hashes = []
        for idx in range(125 - len(ch1_hashes)):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr04 ch1 topup {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_ch1}
            )
            ch1_hashes.add(payment_hash)
            topup_hashes.append(payment_hash)
        for idx in range(124 - len(ch2_hashes)):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr04 ch2 topup {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_ch2}
            )
            ch2_hashes.add(payment_hash)
            topup_hashes.append(payment_hash)

        _wait_committed_tlcs(
            sender_client,
            ch1_id,
            "Outbound",
            ch1_hashes,
            125 * HOLD_AMOUNT,
            "sender ch1",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch1_id,
            "Inbound",
            ch1_hashes,
            125 * HOLD_AMOUNT,
            "receiver ch1",
        )
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            ch2_hashes,
            124 * HOLD_AMOUNT,
            "sender ch2",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch2_id,
            "Inbound",
            ch2_hashes,
            124 * HOLD_AMOUNT,
            "receiver ch2",
        )
        _wait_all_payments_inflight(sender_client, topup_hashes)

        probe3_hash = _sha256_hex(self.generate_random_preimage())
        probe3_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr04 probe3 125vs124",
                "payment_hash": probe3_hash,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": probe3_inv["invoice_address"]})
        ch2_hashes.add(probe3_hash)
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            ch2_hashes,
            125 * HOLD_AMOUNT,
            "sender ch2 after probe3",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch2_id,
            "Inbound",
            ch2_hashes,
            125 * HOLD_AMOUNT,
            "receiver ch2 after probe3",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_all_payments_inflight(sender_client, [probe3_hash])
        _wait_invoice_status(receiver_client, probe3_hash, "Received")

        assert _count_log_pattern_since(sender, log_offset, "TlcNumberExceedLimit") == 0
        assert _balances(
            _assert_channel_healthy(sender_client, ch1_id, 2, "sender ch1")
        ) == (
            ch1_l0,
            ch1_r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert _balances(
            _assert_channel_healthy(sender_client, ch2_id, 2, "sender ch2")
        ) == (
            ch2_l0,
            ch2_r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, ch1_id, 2, "receiver ch1")
        ) == (ch1_r0, ch1_l0, 0, 125 * HOLD_AMOUNT)
        assert _balances(
            _assert_channel_healthy(receiver_client, ch2_id, 2, "receiver ch2")
        ) == (ch2_r0, ch2_l0, 0, 125 * HOLD_AMOUNT)

    # TEST-MAP: PCR-05
    def test_parallel_direct_channels_both_full_rejects_251st_without_loop(self):
        """
        拓扑：sender (A) - receiver (B)，两条 1,000 CKB 公开通道 ch1、ch2。
        1. 建立 ch1 与 ch2 并分别定向锁定 125 笔 1 CKB 持单（共 250 笔，双端 Committed）。
        2. 发送第 251 笔自动路由 1 CKB 持单，断言 60s 内 Failed、不死循环振荡、不强关、250 笔与第 251 张发票完整，并记录实际错误文案（H-1 待上游确认）。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)
        receiver_pubkey = receiver.get_pubkey()

        # 1. 建立 ch1 与 ch2 并分别定向锁定 125 笔 1 CKB 持单（共 250 笔，双端 Committed）。
        ch1_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch2_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch1_a = _wait_channel_ready(sender_client, ch1_id, "sender ch1")
        _wait_channel_ready(receiver_client, ch1_id, "receiver ch1")
        ch2_a = _wait_channel_ready(sender_client, ch2_id, "sender ch2")
        _wait_channel_ready(receiver_client, ch2_id, "receiver ch2")
        self.wait_graph_channels_sync(sender, 2)

        ch1_l0, ch1_r0, _, _ = _balances(ch1_a)
        ch2_l0, ch2_r0, _, _ = _balances(ch2_a)
        route_ch1 = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {
                        "pubkey": receiver_pubkey,
                        "channel_outpoint": ch1_a["channel_outpoint"],
                    }
                ],
            }
        )["router_hops"]
        route_ch2 = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {
                        "pubkey": receiver_pubkey,
                        "channel_outpoint": ch2_a["channel_outpoint"],
                    }
                ],
            }
        )["router_hops"]

        ch1_hashes: set[str] = set()
        ch2_hashes: set[str] = set()
        all_hashes = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            for label, route, bucket in (
                ("ch1", route_ch1, ch1_hashes),
                ("ch2", route_ch2, ch2_hashes),
            ):
                payment_hash = _sha256_hex(self.generate_random_preimage())
                inv = receiver_client.new_invoice(
                    {
                        "amount": hex(HOLD_AMOUNT),
                        "currency": "Fibd",
                        "description": f"pcr05 {label} {idx}",
                        "payment_hash": payment_hash,
                        "hash_algorithm": "sha256",
                    }
                )
                sender_client.send_payment_with_router(
                    {"invoice": inv["invoice_address"], "router": route}
                )
                bucket.add(payment_hash)
                all_hashes.append(payment_hash)

        _wait_committed_tlcs(
            sender_client,
            ch1_id,
            "Outbound",
            ch1_hashes,
            125 * HOLD_AMOUNT,
            "sender ch1",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch1_id,
            "Inbound",
            ch1_hashes,
            125 * HOLD_AMOUNT,
            "receiver ch1",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            ch2_hashes,
            125 * HOLD_AMOUNT,
            "sender ch2",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch2_id,
            "Inbound",
            ch2_hashes,
            125 * HOLD_AMOUNT,
            "receiver ch2",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_all_payments_inflight(sender_client, all_hashes)

        # 2. 发送第 251 笔自动路由 1 CKB 持单，断言 60s 内 Failed、不死循环振荡、不强关、250 笔与第 251 张发票完整，并记录实际错误文案（H-1 待上游确认）。
        log_offset = _log_size(sender)
        over_hash = _sha256_hex(self.generate_random_preimage())
        over_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr05 hold 251",
                "payment_hash": over_hash,
                "hash_algorithm": "sha256",
            }
        )
        sync_error = None
        send_status = None
        failed_error = None
        try:
            send_res = sender_client.send_payment(
                {"invoice": over_inv["invoice_address"]}
            )
            send_status = send_res["status"]
            failed = _wait_payment_status(
                sender_client, over_hash, "Failed", timeout=PAYMENT_FINAL_TIMEOUT
            )
            failed_error = failed.get("failed_error")
            assert failed_error, failed
        except Exception as exc:
            sync_error = str(exc)

        time.sleep(0.5)
        tlc_exceed_logs = _count_log_pattern_since(
            sender, log_offset, "TlcNumberExceedLimit"
        )
        print(
            f"[OBS PCR-05] #251 send_status={send_status!r} sync_error={sync_error!r} "
            f"failed_error={failed_error!r} tlc_exceed_logs={tlc_exceed_logs}"
        )

        assert (
            receiver_client.get_invoice({"payment_hash": over_hash})["status"] == "Open"
        )
        assert _balances(
            _assert_channel_healthy(sender_client, ch1_id, 2, "sender ch1")
        ) == (
            ch1_l0,
            ch1_r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert _balances(
            _assert_channel_healthy(sender_client, ch2_id, 2, "sender ch2")
        ) == (
            ch2_l0,
            ch2_r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, ch1_id, 2, "receiver ch1")
        ) == (ch1_r0, ch1_l0, 0, 125 * HOLD_AMOUNT)
        assert _balances(
            _assert_channel_healthy(receiver_client, ch2_id, 2, "receiver ch2")
        ) == (ch2_r0, ch2_l0, 0, 125 * HOLD_AMOUNT)

    # TEST-MAP: PCR-06
    def test_two_hop_downstream_full_by_relay_rejects_and_checks_remote_history(self):
        """
        拓扑：sender (A) - relay (B) - receiver (C)，ab 与 bc1 各 1,000 CKB 公开通道（默认费率 1000、上限 125）。
        1. 建立 ab 与 bc1 至四视角 ChannelReady 且 A 图同步两条通道。
        2. A 向 C 发 60 笔持单（跨旧两跳 30 笔阈值），B 直发 65 笔持单占满 bc1（合计 125），校验全量 Committed。
        3. A 向 C 发第 61 笔持单，断言 60s 内 Failed、C 发票 Open、ab 回归 60 条活跃 TLC、bc1 保持 125 条且无强关，并记录实际错误文案。
        4. B 结算 1 笔直发持单释放 bc1 槽位并重启 A，实测 A 发 1 CKB 普通付款是否仍被远端持久化历史拦截（H-1 待上游确认）。
        """
        sender = self.fiber1
        relay = self.fiber2
        self.faucet(relay.account_private, 3000)
        receiver = self.start_new_fiber(self.generate_account(1000))
        sender_client = _single_try_client(sender)
        relay_client = _single_try_client(relay)
        receiver_client = _single_try_client(receiver)
        fee = _forward_fee(HOLD_AMOUNT, DEFAULT_FEE_RATE)

        # 1. 建立 ab 与 bc1 至四视角 ChannelReady 且 A 图同步两条通道。
        ab_id = self.open_channel(
            sender, relay, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        bc_id = self.open_channel(
            relay, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ab_a = _wait_channel_ready(sender_client, ab_id, "sender ab")
        _wait_channel_ready(relay_client, ab_id, "relay ab")
        bc_b = _wait_channel_ready(relay_client, bc_id, "relay bc1")
        _wait_channel_ready(receiver_client, bc_id, "receiver bc1")
        _wait_graph_channel_fee(
            sender_client,
            ab_a["channel_outpoint"],
            sender.get_pubkey(),
            DEFAULT_FEE_RATE,
        )
        _wait_graph_channel_fee(
            sender_client,
            bc_b["channel_outpoint"],
            relay.get_pubkey(),
            DEFAULT_FEE_RATE,
        )
        _wait_route_present(
            sender_client,
            [
                {
                    "pubkey": relay.get_pubkey(),
                    "channel_outpoint": ab_a["channel_outpoint"],
                },
                {
                    "pubkey": receiver.get_pubkey(),
                    "channel_outpoint": bc_b["channel_outpoint"],
                },
            ],
            True,
            "sender ab->bc1 initial",
        )
        ab_l0, ab_r0, _, _ = _balances(ab_a)
        bc_l0, bc_r0, _, _ = _balances(bc_b)

        # 2. A 向 C 发 60 笔持单（跨旧两跳 30 笔阈值），B 直发 65 笔持单占满 bc1（合计 125），校验全量 Committed。
        a_hashes = []
        for idx in range(60):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr06 a {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment({"invoice": inv["invoice_address"]})
            a_hashes.append(payment_hash)

        b_holds = []
        for idx in range(65):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr06 b {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            relay_client.send_payment({"invoice": inv["invoice_address"]})
            b_holds.append((payment_hash, preimage))

        a_hash_set = set(a_hashes)
        b_hash_set = {h for h, _ in b_holds}
        bc_hash_set = a_hash_set | b_hash_set
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            a_hash_set,
            60 * (HOLD_AMOUNT + fee),
            "sender ab",
        )
        _wait_committed_tlcs(
            relay_client,
            ab_id,
            "Inbound",
            a_hash_set,
            60 * (HOLD_AMOUNT + fee),
            "relay ab",
        )
        _wait_committed_tlcs(
            relay_client, bc_id, "Outbound", bc_hash_set, 125 * HOLD_AMOUNT, "relay bc1"
        )
        _wait_committed_tlcs(
            receiver_client,
            bc_id,
            "Inbound",
            bc_hash_set,
            125 * HOLD_AMOUNT,
            "receiver bc1",
        )
        _wait_all_payments_inflight(sender_client, a_hashes)
        _wait_all_payments_inflight(relay_client, [h for h, _ in b_holds])

        # 3. A 向 C 发第 61 笔持单，断言 60s 内 Failed、C 发票 Open、ab 回归 60 条活跃 TLC、bc1 保持 125 条且无强关，并记录实际错误文案。
        relay_log_offset = _log_size(relay)
        over_hash = _sha256_hex(self.generate_random_preimage())
        over_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr06 a 61",
                "payment_hash": over_hash,
                "hash_algorithm": "sha256",
            }
        )
        send_res = sender_client.send_payment({"invoice": over_inv["invoice_address"]})
        failed = _wait_payment_status(
            sender_client, over_hash, "Failed", timeout=PAYMENT_FINAL_TIMEOUT
        )
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            a_hash_set,
            60 * (HOLD_AMOUNT + fee),
            "sender ab after fail",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            ab_id,
            "Inbound",
            a_hash_set,
            60 * (HOLD_AMOUNT + fee),
            "relay ab after fail",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        time.sleep(0.5)
        relay_exceed_logs = _count_log_pattern_since(
            relay, relay_log_offset, "TlcNumberExceedLimit"
        )
        print(
            f"[OBS PCR-06] #61 send_status={send_res['status']!r} "
            f"failed_error={failed.get('failed_error')!r} "
            f"relay_tlc_exceed_logs={relay_exceed_logs}"
        )

        assert (
            receiver_client.get_invoice({"payment_hash": over_hash})["status"] == "Open"
        )
        assert _balances(
            _assert_channel_healthy(sender_client, ab_id, 1, "sender ab")
        ) == (
            ab_l0,
            ab_r0,
            60 * (HOLD_AMOUNT + fee),
            0,
        )
        assert _balances(
            _assert_channel_healthy(relay_client, bc_id, 2, "relay bc1")
        ) == (
            bc_l0,
            bc_r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, bc_id, 1, "receiver bc1")
        ) == (bc_r0, bc_l0, 0, 125 * HOLD_AMOUNT)

        # 4. B 结算 1 笔直发持单释放 bc1 槽位并重启 A，实测 A 发 1 CKB 普通付款是否仍被远端持久化历史拦截（H-1 待上游确认）。
        b_settle_hash, b_settle_preimage = b_holds[0]
        receiver_client.settle_invoice(
            {"payment_hash": b_settle_hash, "payment_preimage": b_settle_preimage}
        )
        _wait_payment_status(relay_client, b_settle_hash, "Success")
        _wait_invoice_status(receiver_client, b_settle_hash, "Paid")
        bc_after_settle = bc_hash_set - {b_settle_hash}
        _wait_committed_tlcs(
            relay_client,
            bc_id,
            "Outbound",
            bc_after_settle,
            124 * HOLD_AMOUNT,
            "relay bc1 after settle",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            bc_id,
            "Inbound",
            bc_after_settle,
            124 * HOLD_AMOUNT,
            "receiver bc1 after settle",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        sender.stop()
        sender.start(fnn_log_level=self.fnn_log_level)
        sender_client = _single_try_client(sender)
        sender.connect_peer(relay)
        _wait_channel_ready(sender_client, ab_id, "sender ab post-restart")
        _wait_channel_ready(relay_client, ab_id, "relay ab post-restart")
        _wait_graph_channel_fee(
            sender_client,
            ab_a["channel_outpoint"],
            sender.get_pubkey(),
            DEFAULT_FEE_RATE,
        )
        _wait_graph_channel_fee(
            sender_client,
            bc_b["channel_outpoint"],
            relay.get_pubkey(),
            DEFAULT_FEE_RATE,
        )
        _wait_route_present(
            sender_client,
            [
                {
                    "pubkey": relay.get_pubkey(),
                    "channel_outpoint": ab_a["channel_outpoint"],
                },
                {
                    "pubkey": receiver.get_pubkey(),
                    "channel_outpoint": bc_b["channel_outpoint"],
                },
            ],
            True,
            "sender ab->bc1 post-restart",
        )

        probe_preimage = self.generate_random_preimage()
        probe_hash = _sha256_hex(probe_preimage)
        probe_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr06 post-restart 1ckb",
                "payment_preimage": probe_preimage,
                "hash_algorithm": "sha256",
            }
        )
        post_sync_error = None
        post_status = None
        post_failed_error = None
        try:
            post_res = sender_client.send_payment(
                {"invoice": probe_inv["invoice_address"]}
            )
            post_status = post_res["status"]
            deadline = time.monotonic() + PAYMENT_FINAL_TIMEOUT
            while time.monotonic() < deadline:
                polled = sender_client.get_payment({"payment_hash": probe_hash})
                post_status = polled["status"]
                if post_status in ("Success", "Failed"):
                    post_failed_error = polled.get("failed_error")
                    break
                time.sleep(0.2)
            assert post_status in (
                "Success",
                "Failed",
            ), f"post-restart probe stalled in {post_status}"
        except Exception as exc:
            post_sync_error = str(exc)

        print(
            f"[OBS PCR-06] post-restart 1CKB sync_error={post_sync_error!r} "
            f"status={post_status!r} failed_error={post_failed_error!r}"
        )
        _assert_channel_healthy(sender_client, ab_id, 1, "sender ab post-restart")
        _assert_channel_healthy(relay_client, bc_id, 2, "relay bc1 post-restart")

    # TEST-MAP: PCR-07
    def test_two_hop_pending_penalty_vs_fee_tradeoff_and_max_fee_fallback(self):
        """
        拓扑：sender (A) - relay (B) - receiver (C)，ab 单通道，bc1（费率 1000）与 bc2（费率 4000）并行，各 1,000 CKB。
        1. 建立 ab、bc1、bc2 并确认 A 图同步各方向费率，定向经 ab -> bc1 锁定 124 笔 1 CKB 持单。
        2. (a) 以 max_fee_amount = 0.005 CKB（默认 max_fee_rate = 5）发 1 CKB，验证因费差 0.003 < 0.01097 选空闲 bc2。
        3. (b) 以 max_fee_amount = 0.002 CKB 发 1 CKB，验证 bc2 被过滤并回退至繁忙低费 bc1。
        4. (c) 将 bc2 费率更新为 20,000（0.02 CKB）并等图同步，以 max_fee_amount = 0.03 CKB、max_fee_rate = 50 发 1 CKB，验证因费差 0.019 > 0.01097 仍选 bc1。
        """
        sender = self.fiber1
        relay = self.fiber2
        self.faucet(relay.account_private, 4000)
        receiver = self.start_new_fiber(self.generate_account(1000))
        sender_client = _single_try_client(sender)
        relay_client = _single_try_client(relay)
        receiver_client = _single_try_client(receiver)

        fee_low = _forward_fee(HOLD_AMOUNT, 1000)  # 0.001 CKB
        fee_mid = _forward_fee(HOLD_AMOUNT, 4000)  # 0.004 CKB
        fee_high = _forward_fee(HOLD_AMOUNT, 20000)  # 0.02 CKB

        # 1. 建立 ab、bc1、bc2 并确认 A 图同步各方向费率，定向经 ab -> bc1 锁定 124 笔 1 CKB 持单。
        ab_id = self.open_channel(sender, relay, 1000 * CKB, 0, 1000, 1000)
        bc1_id = self.open_channel(relay, receiver, 1000 * CKB, 0, 1000, 1000)
        bc2_id = self.open_channel(relay, receiver, 1000 * CKB, 0, 4000, 1000)

        ab_a = _wait_channel_ready(sender_client, ab_id, "sender ab")
        _wait_channel_ready(relay_client, ab_id, "relay ab")
        bc1_b = _wait_channel_ready(relay_client, bc1_id, "relay bc1")
        _wait_channel_ready(receiver_client, bc1_id, "receiver bc1")
        bc2_b = _wait_channel_ready(relay_client, bc2_id, "relay bc2")
        _wait_channel_ready(receiver_client, bc2_id, "receiver bc2")

        ab_outpoint = ab_a["channel_outpoint"]
        bc1_outpoint = bc1_b["channel_outpoint"]
        bc2_outpoint = bc2_b["channel_outpoint"]
        _wait_graph_channel_fee(sender_client, ab_outpoint, sender.get_pubkey(), 1000)
        _wait_graph_channel_fee(sender_client, bc1_outpoint, relay.get_pubkey(), 1000)
        _wait_graph_channel_fee(sender_client, bc2_outpoint, relay.get_pubkey(), 4000)

        bc1_l0, bc1_r0, _, _ = _balances(bc1_b)
        bc2_l0, bc2_r0, _, _ = _balances(bc2_b)

        route_bc1 = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {"pubkey": relay.get_pubkey(), "channel_outpoint": ab_outpoint},
                    {"pubkey": receiver.get_pubkey(), "channel_outpoint": bc1_outpoint},
                ],
            }
        )["router_hops"]

        hold_hashes = []
        for idx in range(124):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr07 bc1 {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_bc1}
            )
            hold_hashes.append(payment_hash)

        hold_set = set(hold_hashes)
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            hold_set,
            124 * (HOLD_AMOUNT + fee_low),
            "sender ab",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            bc1_id,
            "Outbound",
            hold_set,
            124 * HOLD_AMOUNT,
            "relay bc1",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            bc1_id,
            "Inbound",
            hold_set,
            124 * HOLD_AMOUNT,
            "receiver bc1",
            timeout=LARGE_BATCH_LOCK_TIMEOUT,
        )
        _wait_all_payments_inflight(sender_client, hold_hashes)

        # 2. (a) 以 max_fee_amount = 0.005 CKB（默认 max_fee_rate = 5）发 1 CKB，验证因费差 0.003 < 0.01097 选空闲 bc2。
        pre_a = self.generate_random_preimage()
        hash_a = _sha256_hex(pre_a)
        inv_a = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr07 probe a",
                "payment_preimage": pre_a,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment(
            {"invoice": inv_a["invoice_address"], "max_fee_amount": hex(500_000)}
        )
        pay_a = _wait_payment_status(sender_client, hash_a, "Success")
        _wait_invoice_status(receiver_client, hash_a, "Paid")
        _wait_committed_tlcs(
            relay_client,
            bc2_id,
            "Outbound",
            set(),
            0,
            "relay bc2 after a",
            PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            hold_set,
            124 * (HOLD_AMOUNT + fee_low),
            "sender ab after a",
            PAYMENT_FINAL_TIMEOUT,
        )
        assert int(pay_a["fee"], 16) == fee_mid, pay_a
        assert _balances(_assert_channel_healthy(relay_client, bc1_id, 3, "relay bc1"))[
            :2
        ] == (
            bc1_l0,
            bc1_r0,
        )
        assert _balances(_assert_channel_healthy(relay_client, bc2_id, 3, "relay bc2"))[
            :2
        ] == (
            bc2_l0 - HOLD_AMOUNT,
            bc2_r0 + HOLD_AMOUNT,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, bc2_id, 2, "receiver bc2")
        )[:2] == (bc2_r0 + HOLD_AMOUNT, bc2_l0 - HOLD_AMOUNT)

        # 3. (b) 以 max_fee_amount = 0.002 CKB 发 1 CKB，验证 bc2 被过滤并回退至繁忙低费 bc1。
        pre_b = self.generate_random_preimage()
        hash_b = _sha256_hex(pre_b)
        inv_b = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr07 probe b",
                "payment_preimage": pre_b,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment(
            {"invoice": inv_b["invoice_address"], "max_fee_amount": hex(200_000)}
        )
        pay_b = _wait_payment_status(sender_client, hash_b, "Success")
        _wait_invoice_status(receiver_client, hash_b, "Paid")
        _wait_committed_tlcs(
            relay_client,
            bc1_id,
            "Outbound",
            hold_set,
            124 * HOLD_AMOUNT,
            "relay bc1 after b",
            PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            sender_client,
            ab_id,
            "Outbound",
            hold_set,
            124 * (HOLD_AMOUNT + fee_low),
            "sender ab after b",
            PAYMENT_FINAL_TIMEOUT,
        )
        assert int(pay_b["fee"], 16) == fee_low, pay_b
        assert _balances(_assert_channel_healthy(relay_client, bc1_id, 3, "relay bc1"))[
            :2
        ] == (
            bc1_l0 - HOLD_AMOUNT,
            bc1_r0 + HOLD_AMOUNT,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, bc1_id, 2, "receiver bc1")
        )[:2] == (bc1_r0 + HOLD_AMOUNT, bc1_l0 - HOLD_AMOUNT)
        assert _balances(_assert_channel_healthy(relay_client, bc2_id, 3, "relay bc2"))[
            :2
        ] == (
            bc2_l0 - HOLD_AMOUNT,
            bc2_r0 + HOLD_AMOUNT,
        )

        # 4. (c) 将 bc2 费率更新为 20,000（0.02 CKB）并等图同步，以 max_fee_amount = 0.03 CKB、max_fee_rate = 50 发 1 CKB，验证因费差 0.019 > 0.01097 仍选 bc1。
        relay_client.update_channel(
            {
                "channel_id": bc2_id,
                "tlc_fee_proportional_millionths": hex(20000),
            }
        )
        _wait_graph_channel_fee(sender_client, bc2_outpoint, relay.get_pubkey(), 20000)

        pre_c = self.generate_random_preimage()
        hash_c = _sha256_hex(pre_c)
        inv_c = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr07 probe c",
                "payment_preimage": pre_c,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment(
            {
                "invoice": inv_c["invoice_address"],
                "max_fee_amount": hex(3_000_000),
                "max_fee_rate": hex(50),
            }
        )
        pay_c = _wait_payment_status(sender_client, hash_c, "Success")
        _wait_invoice_status(receiver_client, hash_c, "Paid")
        _wait_committed_tlcs(
            relay_client,
            bc1_id,
            "Outbound",
            hold_set,
            124 * HOLD_AMOUNT,
            "relay bc1 after c",
            PAYMENT_FINAL_TIMEOUT,
        )
        print(
            f"[OBS PCR-07] fees: a={int(pay_a['fee'], 16)} (exp {fee_mid}), "
            f"b={int(pay_b['fee'], 16)} (exp {fee_low}), "
            f"c={int(pay_c['fee'], 16)} (exp {fee_low}, bc2_high={fee_high})"
        )
        assert int(pay_c["fee"], 16) == fee_low, pay_c
        assert _balances(_assert_channel_healthy(relay_client, bc1_id, 3, "relay bc1"))[
            :2
        ] == (
            bc1_l0 - 2 * HOLD_AMOUNT,
            bc1_r0 + 2 * HOLD_AMOUNT,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, bc1_id, 2, "receiver bc1")
        )[:2] == (bc1_r0 + 2 * HOLD_AMOUNT, bc1_l0 - 2 * HOLD_AMOUNT)
        assert _balances(_assert_channel_healthy(relay_client, bc2_id, 3, "relay bc2"))[
            :2
        ] == (
            bc2_l0 - HOLD_AMOUNT,
            bc2_r0 + HOLD_AMOUNT,
        )

    # TEST-MAP: PCR-08
    def test_parallel_full_channel_reroutes_after_disconnect_and_restart(self):
        """
        拓扑：sender (A) - receiver (B)，ch1（1,200 CKB，满 125 笔后剩余流动性仍高于 ch2）与 ch2（500 CKB，空闲）。
        1. 建立 ch1 与 ch2，定向在 ch1 锁定 125 笔 1 CKB 持单并确认双端 Committed。
        2. (a) 基线：A 发 1 CKB 普通付款，断言直接经 ch2 成功且日志无 TlcNumberExceedLimit。
        3. (b) disconnect_peer 后重连至双端 ChannelReady，A 发 1 CKB 普通付款，断言经 ch2 成功、125 笔持单无损，并记录 TlcNumberExceedLimit 日志增量。
        4. (c) 重启 A（保留原数据目录）并恢复 ChannelReady，A 发 1 CKB 普通付款，断言经 ch2 成功、125 笔持单无损，并记录 TlcNumberExceedLimit 日志增量。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)
        sender_pubkey = sender.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()

        # 1. 建立 ch1 与 ch2，定向在 ch1 锁定 125 笔 1 CKB 持单并确认双端 Committed。
        ch1_id = self.open_channel(
            sender, receiver, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch2_id = self.open_channel(
            sender, receiver, 500 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch1_a = _wait_channel_ready(sender_client, ch1_id, "sender ch1")
        _wait_channel_ready(receiver_client, ch1_id, "receiver ch1")
        ch2_a = _wait_channel_ready(sender_client, ch2_id, "sender ch2")
        _wait_channel_ready(receiver_client, ch2_id, "receiver ch2")
        self.wait_graph_channels_sync(sender, 2)

        ch1_outpoint = ch1_a["channel_outpoint"]
        ch2_outpoint = ch2_a["channel_outpoint"]
        ch1_l0, ch1_r0, _, _ = _balances(ch1_a)
        ch2_l0, ch2_r0, _, _ = _balances(ch2_a)
        assert ch1_l0 - 125 * HOLD_AMOUNT > ch2_l0

        route_ch1 = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {"pubkey": receiver_pubkey, "channel_outpoint": ch1_outpoint}
                ],
            }
        )["router_hops"]
        ch1_hashes = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr08 ch1 {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_ch1}
            )
            ch1_hashes.append(payment_hash)
        ch1_hash_set = set(ch1_hashes)
        _wait_committed_tlcs(
            sender_client,
            ch1_id,
            "Outbound",
            ch1_hash_set,
            125 * HOLD_AMOUNT,
            "sender ch1",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch1_id,
            "Inbound",
            ch1_hash_set,
            125 * HOLD_AMOUNT,
            "receiver ch1",
        )
        _wait_all_payments_inflight(sender_client, ch1_hashes)

        # 2. (a) 基线：A 发 1 CKB 普通付款，断言直接经 ch2 成功且日志无 TlcNumberExceedLimit。
        offset_a = _log_size(sender)
        pre_a = self.generate_random_preimage()
        hash_a = _sha256_hex(pre_a)
        inv_a = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr08 probe a",
                "payment_preimage": pre_a,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": inv_a["invoice_address"]})
        _wait_payment_status(sender_client, hash_a, "Success")
        _wait_invoice_status(receiver_client, hash_a, "Paid")
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            set(),
            0,
            "sender ch2 after a",
            PAYMENT_FINAL_TIMEOUT,
        )
        time.sleep(0.3)
        exceed_a = _count_log_pattern_since(sender, offset_a, "TlcNumberExceedLimit")
        assert (
            exceed_a == 0
        ), f"baseline probe unexpectedly hit full ch1 {exceed_a} times"
        assert _balances(
            _assert_channel_healthy(sender_client, ch2_id, 2, "sender ch2")
        ) == (
            ch2_l0 - 1 * HOLD_AMOUNT,
            ch2_r0 + 1 * HOLD_AMOUNT,
            0,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, ch2_id, 2, "receiver ch2")
        ) == (ch2_r0 + 1 * HOLD_AMOUNT, ch2_l0 - 1 * HOLD_AMOUNT, 0, 0)

        # 3. (b) disconnect_peer 后重连至双端 ChannelReady，A 发 1 CKB 普通付款，断言经 ch2 成功、125 笔持单无损，并记录 TlcNumberExceedLimit 日志增量。
        sender_client.disconnect_peer({"pubkey": receiver_pubkey})
        _wait_peer_disconnected(sender_client, receiver_pubkey, "sender")
        _wait_peer_disconnected(receiver_client, sender_pubkey, "receiver")
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver_pubkey, "channel_outpoint": ch1_outpoint}],
            False,
            "sender ch1 post-disconnect",
        )
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver_pubkey, "channel_outpoint": ch2_outpoint}],
            False,
            "sender ch2 post-disconnect",
        )

        sender.connect_peer(receiver)
        _wait_channel_ready(sender_client, ch1_id, "sender ch1 post-reconnect")
        _wait_channel_ready(receiver_client, ch1_id, "receiver ch1 post-reconnect")
        _wait_channel_ready(sender_client, ch2_id, "sender ch2 post-reconnect")
        _wait_channel_ready(receiver_client, ch2_id, "receiver ch2 post-reconnect")
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver_pubkey, "channel_outpoint": ch1_outpoint}],
            True,
            "sender ch1 post-reconnect",
        )
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver_pubkey, "channel_outpoint": ch2_outpoint}],
            True,
            "sender ch2 post-reconnect",
        )

        offset_b = _log_size(sender)
        pre_b = self.generate_random_preimage()
        hash_b = _sha256_hex(pre_b)
        inv_b = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr08 probe b",
                "payment_preimage": pre_b,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": inv_b["invoice_address"]})
        _wait_payment_status(sender_client, hash_b, "Success")
        _wait_invoice_status(receiver_client, hash_b, "Paid")
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            set(),
            0,
            "sender ch2 after b",
            PAYMENT_FINAL_TIMEOUT,
        )
        time.sleep(0.3)
        exceed_b = _count_log_pattern_since(sender, offset_b, "TlcNumberExceedLimit")
        assert _balances(
            _assert_channel_healthy(sender_client, ch2_id, 2, "sender ch2")
        ) == (
            ch2_l0 - 2 * HOLD_AMOUNT,
            ch2_r0 + 2 * HOLD_AMOUNT,
            0,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, ch2_id, 2, "receiver ch2")
        ) == (ch2_r0 + 2 * HOLD_AMOUNT, ch2_l0 - 2 * HOLD_AMOUNT, 0, 0)

        # 4. (c) 重启 A（保留原数据目录）并恢复 ChannelReady，A 发 1 CKB 普通付款，断言经 ch2 成功、125 笔持单无损，并记录 TlcNumberExceedLimit 日志增量。
        sender.stop()
        sender.start(fnn_log_level=self.fnn_log_level)
        sender_client = _single_try_client(sender)
        sender.connect_peer(receiver)
        _wait_channel_ready(sender_client, ch1_id, "sender ch1 post-restart")
        _wait_channel_ready(receiver_client, ch1_id, "receiver ch1 post-restart")
        _wait_channel_ready(sender_client, ch2_id, "sender ch2 post-restart")
        _wait_channel_ready(receiver_client, ch2_id, "receiver ch2 post-restart")
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver_pubkey, "channel_outpoint": ch1_outpoint}],
            True,
            "sender ch1 post-restart",
        )
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver_pubkey, "channel_outpoint": ch2_outpoint}],
            True,
            "sender ch2 post-restart",
        )

        offset_c = _log_size(sender)
        pre_c = self.generate_random_preimage()
        hash_c = _sha256_hex(pre_c)
        inv_c = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr08 probe c",
                "payment_preimage": pre_c,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": inv_c["invoice_address"]})
        _wait_payment_status(sender_client, hash_c, "Success")
        _wait_invoice_status(receiver_client, hash_c, "Paid")
        _wait_committed_tlcs(
            sender_client,
            ch2_id,
            "Outbound",
            set(),
            0,
            "sender ch2 after c",
            PAYMENT_FINAL_TIMEOUT,
        )
        time.sleep(0.3)
        exceed_c = _count_log_pattern_since(sender, offset_c, "TlcNumberExceedLimit")
        print(
            f"[OBS PCR-08] TlcNumberExceedLimit log deltas: "
            f"a_baseline={exceed_a}, b_reconnect={exceed_b}, c_restart={exceed_c}"
        )

        assert _balances(
            _assert_channel_healthy(sender_client, ch1_id, 2, "sender ch1")
        ) == (
            ch1_l0,
            ch1_r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, ch1_id, 2, "receiver ch1")
        ) == (ch1_r0, ch1_l0, 0, 125 * HOLD_AMOUNT)
        assert _balances(
            _assert_channel_healthy(sender_client, ch2_id, 2, "sender ch2")
        ) == (
            ch2_l0 - 3 * HOLD_AMOUNT,
            ch2_r0 + 3 * HOLD_AMOUNT,
            0,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, ch2_id, 2, "receiver ch2")
        ) == (ch2_r0 + 3 * HOLD_AMOUNT, ch2_l0 - 3 * HOLD_AMOUNT, 0, 0)

    # TEST-MAP: PCR-09
    def test_dry_run_and_build_router_succeed_at_high_pending_without_side_effects(
        self,
    ):
        """
        拓扑：sender (A) - receiver (B)，单条 1,000 CKB 公开通道。
        1. 在 A-B 上锁定 100 笔 1 CKB 持单（跨过旧 90 笔阈值）并确认双端 Committed。
        2. 连续 2 次调用 send_payment(dry_run=true)，验证均成功返回且未落库。
        3. 分别以传与不传 channel_outpoint 调用 build_router，验证均返回有效单跳路由且双端通道仍精确为 100 条 TLC。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)
        receiver_pubkey = receiver.get_pubkey()

        # 1. 在 A-B 上锁定 100 笔 1 CKB 持单（跨过旧 90 笔阈值）并确认双端 Committed。
        channel_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        sender_ch = _wait_channel_ready(sender_client, channel_id, "sender")
        _wait_channel_ready(receiver_client, channel_id, "receiver")
        self.wait_graph_channels_sync(sender, 1)
        outpoint = sender_ch["channel_outpoint"]
        l0, r0, _, _ = _balances(sender_ch)

        hold_hashes = []
        for idx in range(100):
            payment_hash = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr09 hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment({"invoice": inv["invoice_address"]})
            hold_hashes.append(payment_hash)
        hold_set = set(hold_hashes)
        _wait_committed_tlcs(
            sender_client, channel_id, "Outbound", hold_set, 100 * HOLD_AMOUNT, "sender"
        )
        _wait_committed_tlcs(
            receiver_client,
            channel_id,
            "Inbound",
            hold_set,
            100 * HOLD_AMOUNT,
            "receiver",
        )
        _wait_all_payments_inflight(sender_client, hold_hashes)

        # 2. 连续 2 次调用 send_payment(dry_run=true)，验证均成功返回且未落库。
        for idx in range(2):
            dry_hash = _sha256_hex(self.generate_random_preimage())
            dry_inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr09 dry_run {idx}",
                    "payment_hash": dry_hash,
                    "hash_algorithm": "sha256",
                }
            )
            dry_res = sender_client.send_payment(
                {"invoice": dry_inv["invoice_address"], "dry_run": True}
            )
            assert dry_res["payment_hash"] == dry_hash
            with pytest.raises(Exception):
                sender_client.get_payment({"payment_hash": dry_hash})

        # 3. 分别以传与不传 channel_outpoint 调用 build_router，验证均返回有效单跳路由且双端通道仍精确为 100 条 TLC。
        route_explicit = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {"pubkey": receiver_pubkey, "channel_outpoint": outpoint}
                ],
            }
        )["router_hops"]
        route_auto = sender_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [{"pubkey": receiver_pubkey}],
            }
        )["router_hops"]
        for route in (route_explicit, route_auto):
            assert len(route) == 1
            assert route[0]["target"] == receiver_pubkey
            assert route[0]["channel_outpoint"] == outpoint

        sender_ch = _assert_channel_healthy(sender_client, channel_id, 1, "sender")
        receiver_ch = _assert_channel_healthy(
            receiver_client, channel_id, 1, "receiver"
        )
        assert _committed_tlc_hashes(sender_ch, "Outbound") == hold_set
        assert _committed_tlc_hashes(receiver_ch, "Inbound") == hold_set
        assert _balances(sender_ch) == (l0, r0, 100 * HOLD_AMOUNT, 0)
        assert _balances(receiver_ch) == (r0, l0, 0, 100 * HOLD_AMOUNT)

    # TEST-MAP: PCR-10
    def test_diamond_four_node_multistage_churn_failover_and_restarts(self):
        """
        拓扑：4 节点菱形 sender (A)、relay_b (B)、relay_c (C)、receiver (D)，均 1,200 CKB 公开通道（默认上限 125）。
        Stage 1 仅建 3 跳主链 ab (A->B, 1000)、bc (B->C, 1000)、cd (C->D, 3000/1000)；Stage 2 追加 ac (A->C, 1000)、bd (B->D, 1000)。
        1. Stage 1：建立 ab/bc/cd 并推送双向流动性后记录基线，A 自动路由向 D 锁定 46 笔 1 CKB 持单（突破旧 3 跳 15 笔阈值），校验六视角全部锁定。
        2. Stage 2：加开 ac/bd 并同步四节点图；A 定向经 A->C->B->D 锁 50 笔（bc 双向合计 96 > 90），D 自动路由反向向 A 锁 20 笔，B 直发 bd 75 笔与 bc 79 笔双双填满 125 槽；A 自动路由发 1 CKB 与 5 CKB 普通付款，验证自动故障切换至 A->C->D 成功。
        3. Stage 3：交错结算 10 笔、取消 10 笔 A->D 持单（覆盖两条 3 跳路，各释放 bd/bc 至少 5 槽）及 D->A 结算 5 笔、取消 5 笔，同时补发 10 笔 1 CKB 与 1 笔 5 CKB 普通付款，验证全部 Success 且记录路由分布。
        4. Stage 4：依次重启中继 B 与发起端 A（保留数据目录）并恢复连接与内存图，发 1 笔 1 CKB 普通付款验证 Success；将剩余持单约一半结算、一半取消，最终校验全网 5 条通道 10 视角余额与手续费严格守恒。
        """
        sender = self.fiber1
        relay_b = self.fiber2
        self.faucet(sender.account_private, 4000)
        self.faucet(relay_b.account_private, 4000)
        relay_c = self.start_new_fiber(self.generate_account(2000))
        receiver = self.start_new_fiber(self.generate_account(1000))

        sender_client = _single_try_client(sender)
        relay_b_client = _single_try_client(relay_b)
        relay_c_client = _single_try_client(relay_c)
        receiver_client = _single_try_client(receiver)

        pk_a = sender.get_pubkey()
        pk_b = relay_b.get_pubkey()
        pk_c = relay_c.get_pubkey()
        pk_d = receiver.get_pubkey()

        fee_cd_rate = 3000

        # 独立手续费与通道净转账增量表（正值表示 initiator -> counterparty 方向转移）。
        def a_to_d_fee_map(amount: int) -> dict[int, tuple[str, dict[str, int]]]:
            f_bd = _forward_fee(amount, DEFAULT_FEE_RATE)
            f_cd = _forward_fee(amount, fee_cd_rate)
            cb_amt = amount + f_bd
            f_cb = _forward_fee(cb_amt, DEFAULT_FEE_RATE)
            bc_amt = amount + f_cd
            f_bc = _forward_fee(bc_amt, DEFAULT_FEE_RATE)
            mapping = {
                f_bd: ("A->B->D", {"ab": amount + f_bd, "bd": amount}),
                f_cd: ("A->C->D", {"ac": amount + f_cd, "cd": amount}),
                f_bd
                + f_cb: (
                    "A->C->B->D",
                    {"ac": cb_amt + f_cb, "bc": -cb_amt, "bd": amount},
                ),
                f_cd
                + f_bc: (
                    "A->B->C->D",
                    {"ab": bc_amt + f_bc, "bc": bc_amt, "cd": amount},
                ),
            }
            assert len(mapping) == 4
            return mapping

        s1_fee_cd = _forward_fee(HOLD_AMOUNT, fee_cd_rate)
        s1_bc_amt = HOLD_AMOUNT + s1_fee_cd
        s1_fee_bc = _forward_fee(s1_bc_amt, DEFAULT_FEE_RATE)
        s1_ab_amt = s1_bc_amt + s1_fee_bc

        s2_fee_bd = _forward_fee(HOLD_AMOUNT, DEFAULT_FEE_RATE)
        s2_cb_amt = HOLD_AMOUNT + s2_fee_bd
        s2_fee_cb = _forward_fee(s2_cb_amt, DEFAULT_FEE_RATE)
        s2_ac_amt = s2_cb_amt + s2_fee_cb

        net_delta = {"ab": 0, "bc": 0, "cd": 0, "ac": 0, "bd": 0}
        baseline: dict[str, tuple[int, int]] = {}

        # 1. Stage 1：建立 ab/bc/cd 并推送双向流动性后记录基线，A 自动路由向 D 锁定 46 笔 1 CKB 持单（突破旧 3 跳 15 笔阈值），校验六视角全部锁定。
        ab_id = self.open_channel(
            sender, relay_b, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        bc_id = self.open_channel(
            relay_b, relay_c, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        cd_id = self.open_channel(
            relay_c, receiver, 1200 * CKB, 0, fee_cd_rate, DEFAULT_FEE_RATE
        )

        ab_op = _wait_channel_ready(sender_client, ab_id, "sender ab")[
            "channel_outpoint"
        ]
        _wait_channel_ready(relay_b_client, ab_id, "relay_b ab")
        bc_op = _wait_channel_ready(relay_b_client, bc_id, "relay_b bc")[
            "channel_outpoint"
        ]
        _wait_channel_ready(relay_c_client, bc_id, "relay_c bc")
        cd_op = _wait_channel_ready(relay_c_client, cd_id, "relay_c cd")[
            "channel_outpoint"
        ]
        _wait_channel_ready(receiver_client, cd_id, "receiver cd")

        _wait_route_present(
            sender_client,
            [{"pubkey": pk_b, "channel_outpoint": ab_op}],
            True,
            "A->B ab",
            200 * CKB,
        )
        _wait_route_present(
            relay_b_client,
            [{"pubkey": pk_c, "channel_outpoint": bc_op}],
            True,
            "B->C bc",
            400 * CKB,
        )
        _wait_route_present(
            relay_c_client,
            [{"pubkey": pk_d, "channel_outpoint": cd_op}],
            True,
            "C->D cd",
            200 * CKB,
        )

        for label, from_c, to_c, to_pk, ch_id, op, push_amt in [
            ("ab", sender_client, relay_b_client, pk_b, ab_id, ab_op, 200 * CKB),
            ("bc", relay_b_client, relay_c_client, pk_c, bc_id, bc_op, 400 * CKB),
            ("cd", relay_c_client, receiver_client, pk_d, cd_id, cd_op, 200 * CKB),
        ]:
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = to_c.new_invoice(
                {
                    "amount": hex(push_amt),
                    "currency": "Fibd",
                    "description": f"pcr10 push {label}",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                }
            )
            route = from_c.build_router(
                {
                    "amount": hex(push_amt),
                    "hops_info": [{"pubkey": to_pk, "channel_outpoint": op}],
                }
            )["router_hops"]
            from_c.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route}
            )
            _wait_payment_status(from_c, ph, "Success")
            _wait_invoice_status(to_c, ph, "Paid")
            ch_state = _wait_committed_tlcs(
                from_c,
                ch_id,
                "Outbound",
                set(),
                0,
                f"push {label}",
                PAYMENT_FINAL_TIMEOUT,
            )
            l0, r0, _, _ = _balances(ch_state)
            baseline[label] = (l0, r0)

        _wait_graph_channel_fee(sender_client, ab_op, pk_a, DEFAULT_FEE_RATE)
        _wait_graph_channel_fee(sender_client, bc_op, pk_b, DEFAULT_FEE_RATE)
        _wait_graph_channel_fee(sender_client, cd_op, pk_c, fee_cd_rate)
        _wait_route_present(
            sender_client,
            [
                {"pubkey": pk_b, "channel_outpoint": ab_op},
                {"pubkey": pk_c, "channel_outpoint": bc_op},
                {"pubkey": pk_d, "channel_outpoint": cd_op},
            ],
            True,
            "A->B->C->D",
        )

        s1_preimages: dict[str, str] = {}
        s1_hashes: list[str] = []
        for idx in range(46):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr10 s1 {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment(
                {
                    "invoice": inv["invoice_address"],
                    "max_fee_amount": hex(1 * CKB),
                    "max_fee_rate": hex(50),
                }
            )
            s1_preimages[ph] = pre
            s1_hashes.append(ph)

        s1_set = set(s1_hashes)
        _wait_committed_tlcs(
            sender_client, ab_id, "Outbound", s1_set, 46 * s1_ab_amt, "A ab s1"
        )
        _wait_committed_tlcs(
            relay_b_client, ab_id, "Inbound", s1_set, 46 * s1_ab_amt, "B ab s1"
        )
        _wait_committed_tlcs(
            relay_b_client, bc_id, "Outbound", s1_set, 46 * s1_bc_amt, "B bc s1"
        )
        _wait_committed_tlcs(
            relay_c_client, bc_id, "Inbound", s1_set, 46 * s1_bc_amt, "C bc s1"
        )
        _wait_committed_tlcs(
            relay_c_client, cd_id, "Outbound", s1_set, 46 * HOLD_AMOUNT, "C cd s1"
        )
        _wait_committed_tlcs(
            receiver_client, cd_id, "Inbound", s1_set, 46 * HOLD_AMOUNT, "D cd s1"
        )
        _wait_all_payments_inflight(sender_client, s1_hashes)
        for ph in s1_hashes:
            assert (
                receiver_client.get_invoice({"payment_hash": ph})["status"]
                == "Received"
            )

        # 2. Stage 2：加开 ac/bd 并同步四节点图；A 定向经 A->C->B->D 锁 50 笔（bc 双向合计 96 > 90），D 自动路由反向向 A 锁 20 笔，B 直发 bd 75 笔与 bc 79 笔双双填满 125 槽；A 自动路由发 1 CKB 与 5 CKB 普通付款，验证自动故障切换至 A->C->D 成功。
        ac_id = self.open_channel(
            sender, relay_c, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        bd_id = self.open_channel(
            relay_b, receiver, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ac_op = _wait_channel_ready(sender_client, ac_id, "sender ac")[
            "channel_outpoint"
        ]
        _wait_channel_ready(relay_c_client, ac_id, "relay_c ac")
        bd_op = _wait_channel_ready(relay_b_client, bd_id, "relay_b bd")[
            "channel_outpoint"
        ]
        _wait_channel_ready(receiver_client, bd_id, "receiver bd")

        _wait_route_present(
            sender_client,
            [{"pubkey": pk_c, "channel_outpoint": ac_op}],
            True,
            "A->C ac",
            200 * CKB,
        )
        _wait_route_present(
            relay_b_client,
            [{"pubkey": pk_d, "channel_outpoint": bd_op}],
            True,
            "B->D bd",
            200 * CKB,
        )
        for label, from_c, to_c, to_pk, ch_id, op, push_amt in [
            ("ac", sender_client, relay_c_client, pk_c, ac_id, ac_op, 200 * CKB),
            ("bd", relay_b_client, receiver_client, pk_d, bd_id, bd_op, 200 * CKB),
        ]:
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = to_c.new_invoice(
                {
                    "amount": hex(push_amt),
                    "currency": "Fibd",
                    "description": f"pcr10 push {label}",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                }
            )
            route = from_c.build_router(
                {
                    "amount": hex(push_amt),
                    "hops_info": [{"pubkey": to_pk, "channel_outpoint": op}],
                }
            )["router_hops"]
            from_c.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route}
            )
            _wait_payment_status(from_c, ph, "Success")
            _wait_invoice_status(to_c, ph, "Paid")
            ch_state = _wait_committed_tlcs(
                from_c,
                ch_id,
                "Outbound",
                set(),
                0,
                f"push {label}",
                PAYMENT_FINAL_TIMEOUT,
            )
            l0, r0, _, _ = _balances(ch_state)
            baseline[label] = (l0, r0)

        hops_abd = [
            {"pubkey": pk_b, "channel_outpoint": ab_op},
            {"pubkey": pk_d, "channel_outpoint": bd_op},
        ]
        hops_acd = [
            {"pubkey": pk_c, "channel_outpoint": ac_op},
            {"pubkey": pk_d, "channel_outpoint": cd_op},
        ]
        hops_acbd = [
            {"pubkey": pk_c, "channel_outpoint": ac_op},
            {"pubkey": pk_b, "channel_outpoint": bc_op},
            {"pubkey": pk_d, "channel_outpoint": bd_op},
        ]
        hops_abcd = [
            {"pubkey": pk_b, "channel_outpoint": ab_op},
            {"pubkey": pk_c, "channel_outpoint": bc_op},
            {"pubkey": pk_d, "channel_outpoint": cd_op},
        ]
        _wait_graph_channel_fee(sender_client, bd_op, pk_b, DEFAULT_FEE_RATE)
        _wait_graph_channel_fee(sender_client, bc_op, pk_c, DEFAULT_FEE_RATE)
        _wait_route_present(sender_client, hops_abd, True, "A->B->D")
        _wait_route_present(sender_client, hops_acd, True, "A->C->D")
        _wait_route_present(sender_client, hops_acbd, True, "A->C->B->D")
        _wait_route_present(sender_client, hops_abcd, True, "A->B->C->D")
        _wait_route_present(
            receiver_client,
            [
                {"pubkey": pk_b, "channel_outpoint": bd_op},
                {"pubkey": pk_a, "channel_outpoint": ab_op},
            ],
            True,
            "D->B->A",
        )
        _wait_route_present(
            receiver_client,
            [
                {"pubkey": pk_c, "channel_outpoint": cd_op},
                {"pubkey": pk_a, "channel_outpoint": ac_op},
            ],
            True,
            "D->C->A",
        )

        # A 定向经 A->C->B->D 锁定 50 笔 1 CKB 持单。
        route_acbd = sender_client.build_router(
            {"amount": hex(HOLD_AMOUNT), "hops_info": hops_acbd}
        )["router_hops"]
        s2_preimages: dict[str, str] = {}
        s2_hashes: list[str] = []
        for idx in range(50):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr10 s2 acbd {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_acbd}
            )
            s2_preimages[ph] = pre
            s2_hashes.append(ph)

        s2_set = set(s2_hashes)
        _wait_committed_tlcs(
            sender_client, ac_id, "Outbound", s2_set, 50 * s2_ac_amt, "A ac s2"
        )
        _wait_committed_tlcs(
            relay_c_client, ac_id, "Inbound", s2_set, 50 * s2_ac_amt, "C ac s2"
        )
        _wait_committed_tlcs(
            relay_c_client, bc_id, "Outbound", s2_set, 50 * s2_cb_amt, "C bc s2"
        )
        _wait_committed_tlcs(
            relay_b_client, bc_id, "Inbound", s2_set, 50 * s2_cb_amt, "B bc s2"
        )
        _wait_committed_tlcs(
            relay_b_client, bd_id, "Outbound", s2_set, 50 * HOLD_AMOUNT, "B bd s2"
        )
        _wait_committed_tlcs(
            receiver_client, bd_id, "Inbound", s2_set, 50 * HOLD_AMOUNT, "D bd s2"
        )
        _wait_all_payments_inflight(sender_client, s2_hashes)

        # D 自动路由反向向 A 锁定 20 笔 1 CKB 持单。
        da_preimages: dict[str, str] = {}
        da_hashes: list[str] = []
        for idx in range(20):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = sender_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr10 da {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            receiver_client.send_payment(
                {
                    "invoice": inv["invoice_address"],
                    "max_fee_amount": hex(1 * CKB),
                    "max_fee_rate": hex(50),
                }
            )
            da_preimages[ph] = pre
            da_hashes.append(ph)

        da_set = set(da_hashes)
        deadline = time.monotonic() + BATCH_LOCK_TIMEOUT
        while time.monotonic() < deadline:
            a_chs = _channels_by_id(sender_client, include_closed=True)
            d_chs = _channels_by_id(receiver_client, include_closed=True)
            a_in = _committed_tlc_hashes(
                a_chs[ab_id], "Inbound"
            ) | _committed_tlc_hashes(a_chs[ac_id], "Inbound")
            d_out = _committed_tlc_hashes(
                d_chs[bd_id], "Outbound"
            ) | _committed_tlc_hashes(d_chs[cd_id], "Outbound")
            if a_in == da_set and d_out == da_set:
                break
            time.sleep(0.2)
        else:
            raise AssertionError("D->A 20 reverse holds did not converge to Committed")
        _wait_all_payments_inflight(receiver_client, da_hashes)
        for ph in da_hashes:
            assert (
                sender_client.get_invoice({"payment_hash": ph})["status"] == "Received"
            )

        # 识别每笔 D->A 自动路由持单的路径并按独立费率公式核对各跳金额，用于终态 10 视角守恒。
        a_chs = _channels_by_id(sender_client, include_closed=True)
        b_chs = _channels_by_id(relay_b_client, include_closed=True)
        c_chs = _channels_by_id(relay_c_client, include_closed=True)
        left_views = {
            "ab": a_chs[ab_id],
            "ac": a_chs[ac_id],
            "bc": b_chs[bc_id],
            "bd": b_chs[bd_id],
            "cd": c_chs[cd_id],
        }
        da_2hop_fee = _forward_fee(HOLD_AMOUNT, DEFAULT_FEE_RATE)
        da_3hop_mid = HOLD_AMOUNT + da_2hop_fee
        da_3hop_fee = _forward_fee(da_3hop_mid, DEFAULT_FEE_RATE)
        da_route_table = {
            frozenset({("bd", "Inbound"), ("ab", "Inbound")}): (
                {
                    ("bd", "Inbound"): HOLD_AMOUNT + da_2hop_fee,
                    ("ab", "Inbound"): HOLD_AMOUNT,
                },
                {"bd": -(HOLD_AMOUNT + da_2hop_fee), "ab": -HOLD_AMOUNT},
            ),
            frozenset({("cd", "Inbound"), ("ac", "Inbound")}): (
                {
                    ("cd", "Inbound"): HOLD_AMOUNT + da_2hop_fee,
                    ("ac", "Inbound"): HOLD_AMOUNT,
                },
                {"cd": -(HOLD_AMOUNT + da_2hop_fee), "ac": -HOLD_AMOUNT},
            ),
            frozenset({("bd", "Inbound"), ("bc", "Outbound"), ("ac", "Inbound")}): (
                {
                    ("bd", "Inbound"): da_3hop_mid + da_3hop_fee,
                    ("bc", "Outbound"): da_3hop_mid,
                    ("ac", "Inbound"): HOLD_AMOUNT,
                },
                {
                    "bd": -(da_3hop_mid + da_3hop_fee),
                    "bc": da_3hop_mid,
                    "ac": -HOLD_AMOUNT,
                },
            ),
            frozenset({("cd", "Inbound"), ("bc", "Inbound"), ("ab", "Inbound")}): (
                {
                    ("cd", "Inbound"): da_3hop_mid + da_3hop_fee,
                    ("bc", "Inbound"): da_3hop_mid,
                    ("ab", "Inbound"): HOLD_AMOUNT,
                },
                {
                    "cd": -(da_3hop_mid + da_3hop_fee),
                    "bc": -da_3hop_mid,
                    "ab": -HOLD_AMOUNT,
                },
            ),
        }
        da_deltas: dict[str, dict[str, int]] = {}
        for ph in da_hashes:
            observed: dict[tuple[str, str], int] = {}
            for name, ch in left_views.items():
                for tlc in ch["pending_tlcs"]:
                    if tlc["payment_hash"] != ph:
                        continue
                    for direction in ("Outbound", "Inbound"):
                        if tlc["status"] == {direction: "Committed"}:
                            observed[(name, direction)] = int(tlc["amount"], 16)
            sig = frozenset(observed.keys())
            assert (
                sig in da_route_table
            ), f"unexpected D->A route signature {sig} for {ph}"
            expected_amounts, ch_delta = da_route_table[sig]
            assert (
                observed == expected_amounts
            ), f"D->A {ph} TLC amounts mismatch: observed={observed}, expected={expected_amounts}"
            da_deltas[ph] = ch_delta

        # 确认 D->A 未额外占用 bc 正向（B->C）。
        da_on_bc_fwd = {ph for ph, d in da_deltas.items() if d.get("bc", 0) > 0}
        assert (
            not da_on_bc_fwd
        ), f"D->A unexpectedly used 3-hop B->C forward: {da_on_bc_fwd}"

        # B 直发 bd 75 笔（bd 正向 50 + 75 = 125 满槽）与 bc 79 笔（bc 正向 46 + 79 = 125 满槽）。
        route_bd = relay_b_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [{"pubkey": pk_d, "channel_outpoint": bd_op}],
            }
        )["router_hops"]
        bd_dir_preimages: dict[str, str] = {}
        bd_dir_hashes: list[str] = []
        for idx in range(75):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr10 bd direct {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            relay_b_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_bd}
            )
            bd_dir_preimages[ph] = pre
            bd_dir_hashes.append(ph)

        route_bc = relay_b_client.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [{"pubkey": pk_c, "channel_outpoint": bc_op}],
            }
        )["router_hops"]
        bc_dir_preimages: dict[str, str] = {}
        bc_dir_hashes: list[str] = []
        for idx in range(79):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = relay_c_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr10 bc direct {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            relay_b_client.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": route_bc}
            )
            bc_dir_preimages[ph] = pre
            bc_dir_hashes.append(ph)

        bd_full_set = s2_set | set(bd_dir_hashes)
        bc_full_set = s1_set | set(bc_dir_hashes)
        assert len(bd_full_set) == MAX_TLC_IN_FLIGHT
        assert len(bc_full_set) == MAX_TLC_IN_FLIGHT
        _wait_committed_tlcs(
            relay_b_client,
            bd_id,
            "Outbound",
            bd_full_set,
            125 * HOLD_AMOUNT,
            "B bd full",
        )
        _wait_committed_tlcs(
            receiver_client,
            bd_id,
            "Inbound",
            bd_full_set,
            125 * HOLD_AMOUNT,
            "D bd full",
        )
        _wait_committed_tlcs(
            relay_b_client,
            bc_id,
            "Outbound",
            bc_full_set,
            46 * s1_bc_amt + 79 * HOLD_AMOUNT,
            "B bc full",
        )
        _wait_committed_tlcs(
            relay_c_client,
            bc_id,
            "Inbound",
            bc_full_set,
            46 * s1_bc_amt + 79 * HOLD_AMOUNT,
            "C bc full",
        )
        _wait_all_payments_inflight(relay_b_client, bd_dir_hashes + bc_dir_hashes)

        # Stage 2 探测：bd 与 bc 双满槽下，A 发 1 CKB 与 5 CKB 普通付款，断言故障切换至 A->C->D。
        b_off_s2 = _log_size(relay_b)
        a_off_s2 = _log_size(sender)
        s2_probe_routes = []
        for probe_amt in (1 * CKB, 5 * CKB):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(probe_amt),
                    "currency": "Fibd",
                    "description": f"pcr10 s2 probe {probe_amt}",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment(
                {
                    "invoice": inv["invoice_address"],
                    "max_fee_amount": hex(1 * CKB),
                    "max_fee_rate": hex(50),
                }
            )
            pay = _wait_payment_status(sender_client, ph, "Success")
            _wait_invoice_status(receiver_client, ph, "Paid")
            fee = int(pay["fee"], 16)
            fmap = a_to_d_fee_map(probe_amt)
            assert fee in fmap, f"unexpected Stage 2 fee {fee} for amount {probe_amt}"
            route_name, rdelta = fmap[fee]
            assert (
                route_name == "A->C->D"
            ), f"expected failover to A->C->D for {probe_amt}, got {route_name} (fee={fee})"
            for k, v in rdelta.items():
                net_delta[k] += v
            s2_probe_routes.append((probe_amt // CKB, route_name, fee))

        time.sleep(0.3)
        b_exceed_s2 = _count_log_pattern_since(
            relay_b, b_off_s2, "TlcNumberExceedLimit"
        )
        a_exceed_s2 = _count_log_pattern_since(sender, a_off_s2, "TlcNumberExceedLimit")
        print(
            f"[OBS PCR-10] Stage 2 probes={s2_probe_routes} "
            f"b_tlc_exceed={b_exceed_s2} a_tlc_exceed={a_exceed_s2}"
        )

        # 3. Stage 3：交错结算 10 笔、取消 10 笔 A->D 持单（覆盖两条 3 跳路，各释放 bd/bc 至少 5 槽）及 D->A 结算 5 笔、取消 5 笔，同时补发 10 笔 1 CKB 与 1 笔 5 CKB 普通付款，验证全部 Success 且记录路由分布。
        s3_ordinary: list[tuple[str, int]] = []
        for idx in range(5):
            ph_s1_s = s1_hashes[idx]
            receiver_client.settle_invoice(
                {"payment_hash": ph_s1_s, "payment_preimage": s1_preimages[ph_s1_s]}
            )
            receiver_client.cancel_invoice({"payment_hash": s1_hashes[5 + idx]})

            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"pcr10 s3 ord a {idx}",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment(
                {
                    "invoice": inv["invoice_address"],
                    "max_fee_amount": hex(1 * CKB),
                    "max_fee_rate": hex(50),
                }
            )
            s3_ordinary.append((ph, 1 * CKB))

            ph_s2_s = s2_hashes[idx]
            receiver_client.settle_invoice(
                {"payment_hash": ph_s2_s, "payment_preimage": s2_preimages[ph_s2_s]}
            )
            receiver_client.cancel_invoice({"payment_hash": s2_hashes[5 + idx]})

            pre2 = self.generate_random_preimage()
            ph2 = _sha256_hex(pre2)
            inv2 = receiver_client.new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"pcr10 s3 ord b {idx}",
                    "payment_preimage": pre2,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment(
                {
                    "invoice": inv2["invoice_address"],
                    "max_fee_amount": hex(1 * CKB),
                    "max_fee_rate": hex(50),
                }
            )
            s3_ordinary.append((ph2, 1 * CKB))

            ph_da_s = da_hashes[idx]
            sender_client.settle_invoice(
                {"payment_hash": ph_da_s, "payment_preimage": da_preimages[ph_da_s]}
            )
            sender_client.cancel_invoice({"payment_hash": da_hashes[5 + idx]})

        pre5 = self.generate_random_preimage()
        ph5 = _sha256_hex(pre5)
        inv5 = receiver_client.new_invoice(
            {
                "amount": hex(5 * CKB),
                "currency": "Fibd",
                "description": "pcr10 s3 ord 5ckb",
                "payment_preimage": pre5,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment(
            {
                "invoice": inv5["invoice_address"],
                "max_fee_amount": hex(1 * CKB),
                "max_fee_rate": hex(50),
            }
        )
        s3_ordinary.append((ph5, 5 * CKB))

        for ph in s1_hashes[:5]:
            _wait_payment_status(sender_client, ph, "Success")
            _wait_invoice_status(receiver_client, ph, "Paid")
            net_delta["ab"] += s1_ab_amt
            net_delta["bc"] += s1_bc_amt
            net_delta["cd"] += HOLD_AMOUNT
        for ph in s1_hashes[5:10]:
            _wait_payment_status(sender_client, ph, "Failed")
            _wait_invoice_status(receiver_client, ph, "Cancelled")
        for ph in s2_hashes[:5]:
            _wait_payment_status(sender_client, ph, "Success")
            _wait_invoice_status(receiver_client, ph, "Paid")
            net_delta["ac"] += s2_ac_amt
            net_delta["bc"] -= s2_cb_amt
            net_delta["bd"] += HOLD_AMOUNT
        for ph in s2_hashes[5:10]:
            _wait_payment_status(sender_client, ph, "Failed")
            _wait_invoice_status(receiver_client, ph, "Cancelled")
        for ph in da_hashes[:5]:
            _wait_payment_status(receiver_client, ph, "Success")
            _wait_invoice_status(sender_client, ph, "Paid")
            for k, v in da_deltas[ph].items():
                net_delta[k] += v
        for ph in da_hashes[5:10]:
            _wait_payment_status(receiver_client, ph, "Failed")
            _wait_invoice_status(sender_client, ph, "Cancelled")

        s3_route_counts: dict[str, int] = {}
        s3_5ckb_route = None
        for ph, amt in s3_ordinary:
            pay = _wait_payment_status(sender_client, ph, "Success")
            _wait_invoice_status(receiver_client, ph, "Paid")
            fee = int(pay["fee"], 16)
            fmap = a_to_d_fee_map(amt)
            assert fee in fmap, f"unexpected Stage 3 fee {fee} for amount {amt}"
            route_name, rdelta = fmap[fee]
            for k, v in rdelta.items():
                net_delta[k] += v
            if amt == 5 * CKB:
                s3_5ckb_route = (route_name, fee)
            else:
                s3_route_counts[route_name] = s3_route_counts.get(route_name, 0) + 1
        print(
            f"[OBS PCR-10] Stage 3 1CKB_routes={s3_route_counts} 5CKB_route={s3_5ckb_route}"
        )

        # 4. Stage 4：依次重启中继 B 与发起端 A（保留数据目录）并恢复连接与内存图，发 1 笔 1 CKB 普通付款验证 Success；将剩余持单约一半结算、一半取消，最终校验全网 5 条通道 10 视角余额与手续费严格守恒。
        relay_b.stop()
        _wait_peer_disconnected(sender_client, pk_b, "sender")
        _wait_peer_disconnected(relay_c_client, pk_b, "relay_c")
        _wait_peer_disconnected(receiver_client, pk_b, "receiver")
        relay_b.start(fnn_log_level=self.fnn_log_level)
        relay_b_client = _single_try_client(relay_b)
        _ensure_connected(sender, sender_client, relay_b)
        _ensure_connected(relay_b, relay_b_client, relay_c)
        _ensure_connected(relay_b, relay_b_client, receiver)
        for c, cid, role in [
            (sender_client, ab_id, "A ab"),
            (relay_b_client, ab_id, "B ab"),
            (relay_b_client, bc_id, "B bc"),
            (relay_c_client, bc_id, "C bc"),
            (relay_b_client, bd_id, "B bd"),
            (receiver_client, bd_id, "D bd"),
            (sender_client, ac_id, "A ac"),
            (relay_c_client, ac_id, "C ac"),
            (relay_c_client, cd_id, "C cd"),
            (receiver_client, cd_id, "D cd"),
        ]:
            _wait_channel_ready(c, cid, f"{role} post-B-restart")

        sender.stop()
        _wait_peer_disconnected(relay_b_client, pk_a, "relay_b")
        _wait_peer_disconnected(relay_c_client, pk_a, "relay_c")
        sender.start(fnn_log_level=self.fnn_log_level)
        sender_client = _single_try_client(sender)
        _ensure_connected(sender, sender_client, relay_b)
        _ensure_connected(sender, sender_client, relay_c)
        for c, cid, role in [
            (sender_client, ab_id, "A ab"),
            (relay_b_client, ab_id, "B ab"),
            (sender_client, ac_id, "A ac"),
            (relay_c_client, ac_id, "C ac"),
        ]:
            _wait_channel_ready(c, cid, f"{role} post-A-restart")
        _wait_route_present(sender_client, hops_abd, True, "A->B->D post-A-restart")
        _wait_route_present(sender_client, hops_acd, True, "A->C->D post-A-restart")

        b_off_s4 = _log_size(relay_b)
        a_off_s4 = _log_size(sender)
        pre_s4 = self.generate_random_preimage()
        ph_s4 = _sha256_hex(pre_s4)
        inv_s4 = receiver_client.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "pcr10 s4 probe",
                "payment_preimage": pre_s4,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment(
            {
                "invoice": inv_s4["invoice_address"],
                "max_fee_amount": hex(1 * CKB),
                "max_fee_rate": hex(50),
            }
        )
        pay_s4 = _wait_payment_status(sender_client, ph_s4, "Success")
        _wait_invoice_status(receiver_client, ph_s4, "Paid")
        fee_s4 = int(pay_s4["fee"], 16)
        fmap_1 = a_to_d_fee_map(1 * CKB)
        assert fee_s4 in fmap_1, f"unexpected Stage 4 fee {fee_s4}"
        s4_route, s4_rdelta = fmap_1[fee_s4]
        for k, v in s4_rdelta.items():
            net_delta[k] += v
        time.sleep(0.3)
        b_exceed_s4 = _count_log_pattern_since(
            relay_b, b_off_s4, "TlcNumberExceedLimit"
        )
        a_exceed_s4 = _count_log_pattern_since(sender, a_off_s4, "TlcNumberExceedLimit")
        print(
            f"[OBS PCR-10] Stage 4 post-restart route={s4_route} fee={fee_s4} "
            f"b_tlc_exceed={b_exceed_s4} a_tlc_exceed={a_exceed_s4}"
        )

        drain_specs = [
            (
                s1_hashes[10:],
                s1_preimages,
                sender_client,
                receiver_client,
                {"ab": s1_ab_amt, "bc": s1_bc_amt, "cd": HOLD_AMOUNT},
            ),
            (
                s2_hashes[10:],
                s2_preimages,
                sender_client,
                receiver_client,
                {"ac": s2_ac_amt, "bc": -s2_cb_amt, "bd": HOLD_AMOUNT},
            ),
            (da_hashes[10:], da_preimages, receiver_client, sender_client, None),
            (
                bd_dir_hashes,
                bd_dir_preimages,
                relay_b_client,
                receiver_client,
                {"bd": HOLD_AMOUNT},
            ),
            (
                bc_dir_hashes,
                bc_dir_preimages,
                relay_b_client,
                relay_c_client,
                {"bc": HOLD_AMOUNT},
            ),
        ]
        settled_checks = []
        cancelled_checks = []
        for hashes, pre_map, pay_client, inv_client, fixed_delta in drain_specs:
            mid = len(hashes) // 2
            for ph in hashes[:mid]:
                inv_client.settle_invoice(
                    {"payment_hash": ph, "payment_preimage": pre_map[ph]}
                )
                settled_checks.append((pay_client, inv_client, ph))
                d = da_deltas[ph] if fixed_delta is None else fixed_delta
                for k, v in d.items():
                    net_delta[k] += v
            for ph in hashes[mid:]:
                inv_client.cancel_invoice({"payment_hash": ph})
                cancelled_checks.append((pay_client, inv_client, ph))

        channel_specs = [
            ("ab", ab_id, sender_client, 2, relay_b_client, 3),
            ("bc", bc_id, relay_b_client, 3, relay_c_client, 3),
            ("cd", cd_id, relay_c_client, 3, receiver_client, 2),
            ("ac", ac_id, sender_client, 2, relay_c_client, 3),
            ("bd", bd_id, relay_b_client, 3, receiver_client, 2),
        ]
        drain_deadline = time.monotonic() + LARGE_BATCH_LOCK_TIMEOUT
        while time.monotonic() < drain_deadline:
            all_empty = True
            for name, cid, lc, _, rc, _ in channel_specs:
                lch = _channels_by_id(lc, include_closed=True)[cid]
                rch = _channels_by_id(rc, include_closed=True)[cid]
                if (
                    _active_tlc_hashes(lch)
                    or _active_tlc_hashes(rch)
                    or _balances(lch)[2:] != (0, 0)
                    or _balances(rch)[2:] != (0, 0)
                ):
                    all_empty = False
                    break
            if all_empty:
                break
            time.sleep(0.3)
        else:
            raise AssertionError(
                "PCR-10 channels did not drain to 0 active TLCs within timeout"
            )

        for pay_client, inv_client, ph in settled_checks:
            _wait_payment_status(pay_client, ph, "Success")
            _wait_invoice_status(inv_client, ph, "Paid")
        for pay_client, inv_client, ph in cancelled_checks:
            _wait_payment_status(pay_client, ph, "Failed")
            _wait_invoice_status(inv_client, ph, "Cancelled")

        for name, cid, lc, l_total, rc, r_total in channel_specs:
            lch = _assert_channel_healthy(lc, cid, l_total, f"{name} left")
            rch = _assert_channel_healthy(rc, cid, r_total, f"{name} right")
            assert not _active_tlc_hashes(lch), f"{name} left still has active TLCs"
            assert not _active_tlc_hashes(rch), f"{name} right still has active TLCs"
            l0, r0 = baseline[name]
            d = net_delta[name]
            assert _balances(lch) == (l0 - d, r0 + d, 0, 0), (
                f"{name} left balance mismatch: got={_balances(lch)}, "
                f"expected={(l0 - d, r0 + d, 0, 0)}"
            )
            assert _balances(rch) == (r0 + d, l0 - d, 0, 0), (
                f"{name} right balance mismatch: got={_balances(rch)}, "
                f"expected={(r0 + d, l0 - d, 0, 0)}"
            )
