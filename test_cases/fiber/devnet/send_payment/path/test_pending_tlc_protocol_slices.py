"""Extended protocol-slice black-box regressions for pending TLC count decay.

Covers Fiber PR nervosnetwork/fiber#1886 (fix(graph): avoid pruning routes due
to pending TLC count decay, fixing nervosnetwork/fiber#1875) across protocol
and asset slices complementary to nervosnetwork/fiber-py-integration-test#171
(PCR-01..PCR-18), mapped to
reviews/payment/pending-tlc-path-pruning-protocol-slices.md (PCR-19..PCR-23):
- PCR-19: Trampoline routing (A --public--> B --private--> C) up to 125 holds.
- PCR-20: Private last-hop via hop_hints (A --public--> B --private--> C).
- PCR-21: allow_self_payment 3-node ring (A -> B -> C -> A) up to 125 holds.
- PCR-22: xUDT single channel up to 125 holds.
- PCR-23: Cross-channel MPP split across two busy (>90 TLC, non-full) channels.
"""

import hashlib
import time

from framework.basic_fiber import FiberTest
from framework.fiber_rpc import FiberRPCClient, FiberRPCTransportError

CKB = 100_000_000
HOLD_AMOUNT = 1 * CKB
DEFAULT_FEE_RATE = 1000
MAX_TLC_IN_FLIGHT = 125

CHANNEL_READY_TIMEOUT = 120
GRAPH_SYNC_TIMEOUT = 120
BATCH_LOCK_TIMEOUT = 180
PAYMENT_FINAL_TIMEOUT = 60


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
    """Return (local_balance, remote_balance, offered_tlc_balance, received_tlc_balance)."""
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


def _wait_node_in_graph(
    client: FiberRPCClient,
    node_pubkey: str,
    role: str,
    timeout: float = GRAPH_SYNC_TIMEOUT,
) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        nodes = client.graph_nodes({}).get("nodes", [])
        last = [n.get("pubkey") for n in nodes]
        if any(n.get("pubkey") == node_pubkey for n in nodes):
            return
        time.sleep(0.5)
    raise AssertionError(
        f"{role} did not sync node {node_pubkey} into graph_nodes within {timeout}s; "
        f"last={last}"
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
        f"payment {payment_hash} did not reach {expected_status} within {timeout}s; "
        f"last={last}"
    )


def _wait_all_payments_inflight(
    client: FiberRPCClient,
    payment_hashes: list[str],
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> None:
    pending = set(payment_hashes)
    deadline = time.monotonic() + timeout
    last_states = {}
    while pending and time.monotonic() < deadline:
        for payment_hash in list(pending):
            payment = client.get_payment({"payment_hash": payment_hash})
            last_states[payment_hash] = payment["status"]
            if payment["status"] == "Inflight":
                pending.remove(payment_hash)
        if pending:
            time.sleep(0.2)
    if pending:
        sample = {h: last_states.get(h) for h in list(pending)[:5]}
        raise AssertionError(
            f"{len(pending)} payments did not reach Inflight within {timeout}s; "
            f"sample={sample}"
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
        f"invoice {payment_hash} did not reach {expected_status} within {timeout}s; "
        f"last={last}"
    )


class TestPendingTlcProtocolSlices(FiberTest):
    # 使用独立端口段并按测试方法单调递增节点端口，避免 tentacle 0.7.8（默认关闭
    # SO_REUSEADDR）在 Linux 下跨用例复用端口时撞上 TIME_WAIT。
    ckb_rpc_port = 8164
    ckb_p2p_port = 8175
    _port_offset = 0

    def setup_method(self, method):
        type(self)._port_offset += 10
        offset = type(self)._port_offset
        self.fiber1_rpc_port = 8800 + offset
        self.fiber1_p2p_port = 8801 + offset
        self.fiber2_rpc_port = 8802 + offset
        self.fiber2_p2p_port = 8803 + offset
        self.extra_fiber_rpc_port = 8804 + offset
        self.extra_fiber_p2p_port = 8805 + offset
        super().setup_method(method)

    # TEST-MAP: PCR-19
    def test_trampoline_route_reaches_max_tlc_and_recovers(self):
        """
        拓扑：sender (A) --public(1,200 CKB)--> trampoline (B) --private(1,200 CKB)--> receiver (C)。
        1. 启动 C 并建立 A-B 公开通道与 B-C 私有通道，确认四视角 ChannelReady 且 A 同步节点 B。
        2. C 建 125 张支持跳板路由的 1 CKB 持单发票，A 指定 trampoline_hops=[B] 锁定 125 笔并校验四视角。
        3. 发送第 126 笔跳板持单，验证有限时间内失败、C 发票保持 Open 且原 125 笔无损。
        4. C 结 1 取 1 后 A 补发 2 笔，校验四视角恢复 125 条且本金与跳板转发费守恒。
        """
        sender = self.fiber1
        trampoline = self.fiber2
        self.faucet(trampoline.account_private, 3000)
        receiver = self.start_new_fiber(self.generate_account(3000))
        receiver.connect_peer(trampoline)

        sender_client = _single_try_client(sender)
        tramp_client = _single_try_client(trampoline)
        receiver_client = _single_try_client(receiver)

        # 1. 启动 C 并建立 A-B 公开通道与 B-C 私有通道，确认四视角 ChannelReady 且 A 同步节点 B。
        ch_ab = self.open_channel(
            sender, trampoline, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_bc = self.open_channel(
            trampoline,
            receiver,
            1200 * CKB,
            0,
            DEFAULT_FEE_RATE,
            DEFAULT_FEE_RATE,
            other_config={"public": False},
        )
        ab_a = _wait_channel_ready(sender_client, ch_ab, "sender(ab)")
        ab_b = _wait_channel_ready(tramp_client, ch_ab, "trampoline(ab)")
        bc_b = _wait_channel_ready(tramp_client, ch_bc, "trampoline(bc)")
        bc_c = _wait_channel_ready(receiver_client, ch_bc, "receiver(bc)")
        self.wait_graph_channels_sync(sender, 1)

        tramp_pubkey = tramp_client.node_info()["pubkey"]
        _wait_node_in_graph(sender_client, tramp_pubkey, "sender")

        ab_l0, ab_r0, _, _ = _balances(ab_a)
        bc_l0, bc_r0, _, _ = _balances(bc_b)
        assert _balances(ab_b) == (ab_r0, ab_l0, 0, 0)
        assert _balances(bc_c) == (bc_r0, bc_l0, 0, 0)

        # 2. C 建 125 张支持跳板路由的 1 CKB 持单发票，A 指定 trampoline_hops=[B] 锁定 125 笔并校验四视角。
        tramp_fee = 500_000  # 0.005 CKB，位于默认 max_fee_rate = 5/1000 预算内
        holds = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr19 trampoline hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                    "allow_trampoline_routing": True,
                }
            )
            res = sender_client.send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "max_fee_amount": hex(tramp_fee),
                    "trampoline_hops": [tramp_pubkey],
                }
            )
            assert res["payment_hash"] == payment_hash
            holds.append((payment_hash, preimage))

        expected_hashes = {payment_hash for payment_hash, _ in holds}
        expected_ab_tlc = MAX_TLC_IN_FLIGHT * (HOLD_AMOUNT + tramp_fee)
        expected_bc_tlc = MAX_TLC_IN_FLIGHT * HOLD_AMOUNT

        ab_a_mid = _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            expected_hashes,
            expected_ab_tlc,
            "sender(ab)",
        )
        ab_b_mid = _wait_committed_tlcs(
            tramp_client,
            ch_ab,
            "Inbound",
            expected_hashes,
            expected_ab_tlc,
            "trampoline(ab)",
        )
        bc_b_mid = _wait_committed_tlcs(
            tramp_client,
            ch_bc,
            "Outbound",
            expected_hashes,
            expected_bc_tlc,
            "trampoline(bc)",
        )
        bc_c_mid = _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            expected_hashes,
            expected_bc_tlc,
            "receiver(bc)",
        )
        _wait_all_payments_inflight(sender_client, [h for h, _ in holds])
        for payment_hash, _ in holds:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        assert _balances(ab_a_mid) == (ab_l0, ab_r0, expected_ab_tlc, 0)
        assert _balances(ab_b_mid) == (ab_r0, ab_l0, 0, expected_ab_tlc)
        assert _balances(bc_b_mid) == (bc_l0, bc_r0, expected_bc_tlc, 0)
        assert _balances(bc_c_mid) == (bc_r0, bc_l0, 0, expected_bc_tlc)

        # 3. 发送第 126 笔跳板持单，验证有限时间内失败、C 发票保持 Open 且原 125 笔无损。
        overflow_preimage = self.generate_random_preimage()
        overflow_hash = _sha256_hex(overflow_preimage)
        overflow_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr19 trampoline overflow 126",
                "payment_hash": overflow_hash,
                "hash_algorithm": "sha256",
                "allow_trampoline_routing": True,
            }
        )
        res_126 = None
        try:
            res_126 = sender_client.send_payment(
                {
                    "invoice": overflow_inv["invoice_address"],
                    "max_fee_amount": hex(tramp_fee),
                    "trampoline_hops": [tramp_pubkey],
                }
            )
        except FiberRPCTransportError:
            raise
        except Exception as exc:
            assert str(exc).startswith(
                "Error:"
            ), f"unexpected non-RPC exception: {exc!r}"
        if res_126 is not None:
            _wait_payment_status(sender_client, res_126["payment_hash"], "Failed")
        assert (
            receiver_client.get_invoice({"payment_hash": overflow_hash})["status"]
            == "Open"
        )
        _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            expected_hashes,
            expected_ab_tlc,
            "sender(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            expected_hashes,
            expected_bc_tlc,
            "receiver(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        # 4. C 结 1 取 1 后 A 补发 2 笔，校验四视角恢复 125 条且本金与跳板转发费守恒。
        settle_hash, settle_preimage = holds[0]
        cancel_hash, _ = holds[1]
        receiver_client.settle_invoice(
            {"payment_hash": settle_hash, "payment_preimage": settle_preimage}
        )
        receiver_client.cancel_invoice({"payment_hash": cancel_hash})
        settled = _wait_payment_status(sender_client, settle_hash, "Success")
        assert settled["payment_preimage"] == settle_preimage
        _wait_payment_status(sender_client, cancel_hash, "Failed")
        _wait_invoice_status(receiver_client, settle_hash, "Paid")
        _wait_invoice_status(receiver_client, cancel_hash, "Cancelled")

        remaining = expected_hashes - {settle_hash, cancel_hash}
        _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            remaining,
            123 * (HOLD_AMOUNT + tramp_fee),
            "sender(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            tramp_client,
            ch_ab,
            "Inbound",
            remaining,
            123 * (HOLD_AMOUNT + tramp_fee),
            "trampoline(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            tramp_client,
            ch_bc,
            "Outbound",
            remaining,
            123 * HOLD_AMOUNT,
            "trampoline(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            remaining,
            123 * HOLD_AMOUNT,
            "receiver(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        refills = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr19 trampoline refill {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                    "allow_trampoline_routing": True,
                }
            )
            res = sender_client.send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "max_fee_amount": hex(tramp_fee),
                    "trampoline_hops": [tramp_pubkey],
                }
            )
            assert res["payment_hash"] == payment_hash
            refills.append(payment_hash)

        final_hashes = remaining | set(refills)
        ab_a_end = _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            final_hashes,
            expected_ab_tlc,
            "sender(ab)",
        )
        ab_b_end = _wait_committed_tlcs(
            tramp_client,
            ch_ab,
            "Inbound",
            final_hashes,
            expected_ab_tlc,
            "trampoline(ab)",
        )
        bc_b_end = _wait_committed_tlcs(
            tramp_client,
            ch_bc,
            "Outbound",
            final_hashes,
            expected_bc_tlc,
            "trampoline(bc)",
        )
        bc_c_end = _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            final_hashes,
            expected_bc_tlc,
            "receiver(bc)",
        )
        _wait_all_payments_inflight(sender_client, refills)
        for payment_hash in refills:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        _assert_channel_healthy(sender_client, ch_ab, 1, "sender")
        _assert_channel_healthy(tramp_client, ch_ab, 2, "trampoline(ab)")
        _assert_channel_healthy(tramp_client, ch_bc, 2, "trampoline(bc)")
        _assert_channel_healthy(receiver_client, ch_bc, 1, "receiver")

        assert _balances(ab_a_end) == (
            ab_l0 - (HOLD_AMOUNT + tramp_fee),
            ab_r0 + (HOLD_AMOUNT + tramp_fee),
            expected_ab_tlc,
            0,
        )
        assert _balances(ab_b_end) == (
            ab_r0 + (HOLD_AMOUNT + tramp_fee),
            ab_l0 - (HOLD_AMOUNT + tramp_fee),
            0,
            expected_ab_tlc,
        )
        assert _balances(bc_b_end) == (
            bc_l0 - HOLD_AMOUNT,
            bc_r0 + HOLD_AMOUNT,
            expected_bc_tlc,
            0,
        )
        assert _balances(bc_c_end) == (
            bc_r0 + HOLD_AMOUNT,
            bc_l0 - HOLD_AMOUNT,
            0,
            expected_bc_tlc,
        )

    # TEST-MAP: PCR-20
    def test_private_last_hop_via_hop_hints_reaches_max_tlc_and_recovers(self):
        """
        拓扑：sender (A) --public(1,000 CKB)--> relay (B) --private(1,000 CKB)--> receiver (C)。
        1. 启动 C 并建立 A-B 公开通道与 B-C 私有通道，确认 A 路由图仅包含 A-B。
        2. A 携带 B-C 的 hop_hints 连续向 C 锁定 125 笔 1 CKB 持单，校验四视角全部锁定。
        3. 发送第 126 笔验证有限时间内失败、C 发票保持 Open 且原 125 笔无损。
        4. C 结 1 取 1 后 A 补发 2 笔，校验四视角恢复 125 条且本金与中继转发费守恒。
        """
        sender = self.fiber1
        relay = self.fiber2
        self.faucet(relay.account_private, 3000)
        receiver = self.start_new_fiber(self.generate_account(3000))
        receiver.connect_peer(relay)

        sender_client = _single_try_client(sender)
        relay_client = _single_try_client(relay)
        receiver_client = _single_try_client(receiver)

        # 1. 启动 C 并建立 A-B 公开通道与 B-C 私有通道，确认 A 路由图仅包含 A-B。
        ch_ab = self.open_channel(
            sender, relay, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_bc = self.open_channel(
            relay,
            receiver,
            1000 * CKB,
            0,
            DEFAULT_FEE_RATE,
            DEFAULT_FEE_RATE,
            other_config={"public": False},
        )
        ab_a = _wait_channel_ready(sender_client, ch_ab, "sender(ab)")
        ab_b = _wait_channel_ready(relay_client, ch_ab, "relay(ab)")
        bc_b = _wait_channel_ready(relay_client, ch_bc, "relay(bc)")
        bc_c = _wait_channel_ready(receiver_client, ch_bc, "receiver(bc)")
        self.wait_graph_channels_sync(sender, 1)

        graph_chs = sender_client.graph_channels({"limit": hex(100)})["channels"]
        assert len(graph_chs) == 1
        assert graph_chs[0]["channel_outpoint"] == ab_a["channel_outpoint"]

        ab_l0, ab_r0, _, _ = _balances(ab_a)
        bc_l0, bc_r0, _, _ = _balances(bc_b)
        assert _balances(ab_b) == (ab_r0, ab_l0, 0, 0)
        assert _balances(bc_c) == (bc_r0, bc_l0, 0, 0)

        hop_hint = {
            "pubkey": relay_client.node_info()["pubkey"],
            "channel_outpoint": bc_b["channel_outpoint"],
            "fee_rate": bc_b["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": bc_b["tlc_expiry_delta"],
        }
        fee = _forward_fee(
            HOLD_AMOUNT, int(bc_b["tlc_fee_proportional_millionths"], 16)
        )

        # 2. A 携带 B-C 的 hop_hints 连续向 C 锁定 125 笔 1 CKB 持单，校验四视角全部锁定。
        # Fiber 要求使用 hop_hints 的发票启用 allow_trampoline_routing。
        holds = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr20 hophint hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                    "allow_trampoline_routing": True,
                }
            )
            res = sender_client.send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "hop_hints": [hop_hint],
                }
            )
            assert res["payment_hash"] == payment_hash
            holds.append((payment_hash, preimage))

        expected_hashes = {payment_hash for payment_hash, _ in holds}
        expected_ab_tlc = MAX_TLC_IN_FLIGHT * (HOLD_AMOUNT + fee)
        expected_bc_tlc = MAX_TLC_IN_FLIGHT * HOLD_AMOUNT

        ab_a_mid = _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            expected_hashes,
            expected_ab_tlc,
            "sender(ab)",
        )
        ab_b_mid = _wait_committed_tlcs(
            relay_client,
            ch_ab,
            "Inbound",
            expected_hashes,
            expected_ab_tlc,
            "relay(ab)",
        )
        bc_b_mid = _wait_committed_tlcs(
            relay_client,
            ch_bc,
            "Outbound",
            expected_hashes,
            expected_bc_tlc,
            "relay(bc)",
        )
        bc_c_mid = _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            expected_hashes,
            expected_bc_tlc,
            "receiver(bc)",
        )
        _wait_all_payments_inflight(sender_client, [h for h, _ in holds])
        for payment_hash, _ in holds:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        assert _balances(ab_a_mid) == (ab_l0, ab_r0, expected_ab_tlc, 0)
        assert _balances(ab_b_mid) == (ab_r0, ab_l0, 0, expected_ab_tlc)
        assert _balances(bc_b_mid) == (bc_l0, bc_r0, expected_bc_tlc, 0)
        assert _balances(bc_c_mid) == (bc_r0, bc_l0, 0, expected_bc_tlc)

        # 3. 发送第 126 笔验证有限时间内失败、C 发票保持 Open 且原 125 笔无损。
        overflow_preimage = self.generate_random_preimage()
        overflow_hash = _sha256_hex(overflow_preimage)
        overflow_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr20 hophint overflow 126",
                "payment_hash": overflow_hash,
                "hash_algorithm": "sha256",
                "allow_trampoline_routing": True,
            }
        )
        res_126 = None
        try:
            res_126 = sender_client.send_payment(
                {
                    "invoice": overflow_inv["invoice_address"],
                    "hop_hints": [hop_hint],
                }
            )
        except FiberRPCTransportError:
            raise
        except Exception as exc:
            assert str(exc).startswith(
                "Error:"
            ), f"unexpected non-RPC exception: {exc!r}"
        if res_126 is not None:
            _wait_payment_status(sender_client, res_126["payment_hash"], "Failed")
        assert (
            receiver_client.get_invoice({"payment_hash": overflow_hash})["status"]
            == "Open"
        )
        _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            expected_hashes,
            expected_ab_tlc,
            "sender(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            expected_hashes,
            expected_bc_tlc,
            "receiver(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        # 4. C 结 1 取 1 后 A 补发 2 笔，校验四视角恢复 125 条且本金与中继转发费守恒。
        settle_hash, settle_preimage = holds[0]
        cancel_hash, _ = holds[1]
        receiver_client.settle_invoice(
            {"payment_hash": settle_hash, "payment_preimage": settle_preimage}
        )
        receiver_client.cancel_invoice({"payment_hash": cancel_hash})
        settled = _wait_payment_status(sender_client, settle_hash, "Success")
        assert settled["payment_preimage"] == settle_preimage
        _wait_payment_status(sender_client, cancel_hash, "Failed")
        _wait_invoice_status(receiver_client, settle_hash, "Paid")
        _wait_invoice_status(receiver_client, cancel_hash, "Cancelled")

        remaining = expected_hashes - {settle_hash, cancel_hash}
        _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            remaining,
            123 * (HOLD_AMOUNT + fee),
            "sender(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            ch_ab,
            "Inbound",
            remaining,
            123 * (HOLD_AMOUNT + fee),
            "relay(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            relay_client,
            ch_bc,
            "Outbound",
            remaining,
            123 * HOLD_AMOUNT,
            "relay(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            remaining,
            123 * HOLD_AMOUNT,
            "receiver(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        refills = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr20 hophint refill {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                    "allow_trampoline_routing": True,
                }
            )
            res = sender_client.send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "hop_hints": [hop_hint],
                }
            )
            assert res["payment_hash"] == payment_hash
            refills.append(payment_hash)

        final_hashes = remaining | set(refills)
        ab_a_end = _wait_committed_tlcs(
            sender_client,
            ch_ab,
            "Outbound",
            final_hashes,
            expected_ab_tlc,
            "sender(ab)",
        )
        ab_b_end = _wait_committed_tlcs(
            relay_client, ch_ab, "Inbound", final_hashes, expected_ab_tlc, "relay(ab)"
        )
        bc_b_end = _wait_committed_tlcs(
            relay_client, ch_bc, "Outbound", final_hashes, expected_bc_tlc, "relay(bc)"
        )
        bc_c_end = _wait_committed_tlcs(
            receiver_client,
            ch_bc,
            "Inbound",
            final_hashes,
            expected_bc_tlc,
            "receiver(bc)",
        )
        _wait_all_payments_inflight(sender_client, refills)
        for payment_hash in refills:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        _assert_channel_healthy(sender_client, ch_ab, 1, "sender")
        _assert_channel_healthy(relay_client, ch_ab, 2, "relay(ab)")
        _assert_channel_healthy(relay_client, ch_bc, 2, "relay(bc)")
        _assert_channel_healthy(receiver_client, ch_bc, 1, "receiver")

        assert _balances(ab_a_end) == (
            ab_l0 - (HOLD_AMOUNT + fee),
            ab_r0 + (HOLD_AMOUNT + fee),
            expected_ab_tlc,
            0,
        )
        assert _balances(ab_b_end) == (
            ab_r0 + (HOLD_AMOUNT + fee),
            ab_l0 - (HOLD_AMOUNT + fee),
            0,
            expected_ab_tlc,
        )
        assert _balances(bc_b_end) == (
            bc_l0 - HOLD_AMOUNT,
            bc_r0 + HOLD_AMOUNT,
            expected_bc_tlc,
            0,
        )
        assert _balances(bc_c_end) == (
            bc_r0 + HOLD_AMOUNT,
            bc_l0 - HOLD_AMOUNT,
            0,
            expected_bc_tlc,
        )

    # TEST-MAP: PCR-21
    def test_self_payment_three_node_ring_reaches_max_tlc_and_recovers(self):
        """
        拓扑：node_a (A) -> node_b (B) -> node_c (C) -> node_a (A) 三节点公开环路（各 1,000 CKB）。
        1. 启动 C 并建立 A-B、B-C、C-A 三条公开通道，确认六视角 ChannelReady 且 A 图同步 3 条通道。
        2. A 自建 125 张 1 CKB 持单发票并以 allow_self_payment=true 连续自付 125 笔，校验六视角全部锁定。
        3. 发送第 126 笔自付，验证有限时间内失败、发票保持 Open 且原 125 笔无损。
        4. A 结 1 取 1 后补发 2 笔，校验六视角恢复 125 条且环路转发费精确守恒。
        """
        node_a = self.fiber1
        node_b = self.fiber2
        self.faucet(node_b.account_private, 3000)
        node_c = self.start_new_fiber(self.generate_account(3000))
        node_c.connect_peer(node_b)
        node_c.connect_peer(node_a)

        cli_a = _single_try_client(node_a)
        cli_b = _single_try_client(node_b)
        cli_c = _single_try_client(node_c)

        # 1. 启动 C 并建立 A-B、B-C、C-A 三条公开通道，确认六视角 ChannelReady 且 A 图同步 3 条通道。
        ch_ab = self.open_channel(
            node_a, node_b, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_bc = self.open_channel(
            node_b, node_c, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_ca = self.open_channel(
            node_c, node_a, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ab_a = _wait_channel_ready(cli_a, ch_ab, "A(ab)")
        ab_b = _wait_channel_ready(cli_b, ch_ab, "B(ab)")
        bc_b = _wait_channel_ready(cli_b, ch_bc, "B(bc)")
        bc_c = _wait_channel_ready(cli_c, ch_bc, "C(bc)")
        ca_c = _wait_channel_ready(cli_c, ch_ca, "C(ca)")
        ca_a = _wait_channel_ready(cli_a, ch_ca, "A(ca)")
        self.wait_graph_channels_sync(node_a, 3)

        ab_l0, ab_r0, _, _ = _balances(ab_a)
        bc_l0, bc_r0, _, _ = _balances(bc_b)
        ca_l0, ca_r0, _, _ = _balances(ca_c)
        assert _balances(ab_b) == (ab_r0, ab_l0, 0, 0)
        assert _balances(bc_c) == (bc_r0, bc_l0, 0, 0)
        assert _balances(ca_a) == (ca_r0, ca_l0, 0, 0)

        amt_ca = HOLD_AMOUNT
        fee_c = _forward_fee(amt_ca, DEFAULT_FEE_RATE)
        amt_bc = amt_ca + fee_c
        fee_b = _forward_fee(amt_bc, DEFAULT_FEE_RATE)
        amt_ab = amt_bc + fee_b

        # 2. A 自建 125 张 1 CKB 持单发票并以 allow_self_payment=true 连续自付 125 笔，校验六视角全部锁定。
        holds = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = cli_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr21 self hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            res = cli_a.send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "allow_self_payment": True,
                }
            )
            assert res["payment_hash"] == payment_hash
            holds.append((payment_hash, preimage))

        expected_hashes = {payment_hash for payment_hash, _ in holds}
        ab_a_mid = _wait_committed_tlcs(
            cli_a,
            ch_ab,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_ab,
            "A(ab)",
        )
        ab_b_mid = _wait_committed_tlcs(
            cli_b,
            ch_ab,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_ab,
            "B(ab)",
        )
        bc_b_mid = _wait_committed_tlcs(
            cli_b,
            ch_bc,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_bc,
            "B(bc)",
        )
        bc_c_mid = _wait_committed_tlcs(
            cli_c,
            ch_bc,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_bc,
            "C(bc)",
        )
        ca_c_mid = _wait_committed_tlcs(
            cli_c,
            ch_ca,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_ca,
            "C(ca)",
        )
        ca_a_mid = _wait_committed_tlcs(
            cli_a,
            ch_ca,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_ca,
            "A(ca)",
        )
        _wait_all_payments_inflight(cli_a, [h for h, _ in holds])
        for payment_hash, _ in holds:
            _wait_invoice_status(cli_a, payment_hash, "Received")

        assert _balances(ab_a_mid) == (ab_l0, ab_r0, MAX_TLC_IN_FLIGHT * amt_ab, 0)
        assert _balances(ab_b_mid) == (ab_r0, ab_l0, 0, MAX_TLC_IN_FLIGHT * amt_ab)
        assert _balances(bc_b_mid) == (bc_l0, bc_r0, MAX_TLC_IN_FLIGHT * amt_bc, 0)
        assert _balances(bc_c_mid) == (bc_r0, bc_l0, 0, MAX_TLC_IN_FLIGHT * amt_bc)
        assert _balances(ca_c_mid) == (ca_l0, ca_r0, MAX_TLC_IN_FLIGHT * amt_ca, 0)
        assert _balances(ca_a_mid) == (ca_r0, ca_l0, 0, MAX_TLC_IN_FLIGHT * amt_ca)

        # 3. 发送第 126 笔自付，验证有限时间内失败、发票保持 Open 且原 125 笔无损。
        overflow_preimage = self.generate_random_preimage()
        overflow_hash = _sha256_hex(overflow_preimage)
        overflow_inv = cli_a.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr21 self overflow 126",
                "payment_hash": overflow_hash,
                "hash_algorithm": "sha256",
            }
        )
        res_126 = None
        try:
            res_126 = cli_a.send_payment(
                {
                    "invoice": overflow_inv["invoice_address"],
                    "allow_self_payment": True,
                }
            )
        except FiberRPCTransportError:
            raise
        except Exception as exc:
            assert str(exc).startswith(
                "Error:"
            ), f"unexpected non-RPC exception: {exc!r}"
        if res_126 is not None:
            _wait_payment_status(cli_a, res_126["payment_hash"], "Failed")
        assert cli_a.get_invoice({"payment_hash": overflow_hash})["status"] == "Open"
        _wait_committed_tlcs(
            cli_a,
            ch_ab,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_ab,
            "A(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            cli_b,
            ch_bc,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_bc,
            "B(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            cli_c,
            ch_ca,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * amt_ca,
            "C(ca)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        # 4. A 结 1 取 1 后补发 2 笔，校验六视角恢复 125 条且环路转发费精确守恒。
        settle_hash, settle_preimage = holds[0]
        cancel_hash, _ = holds[1]
        cli_a.settle_invoice(
            {"payment_hash": settle_hash, "payment_preimage": settle_preimage}
        )
        cli_a.cancel_invoice({"payment_hash": cancel_hash})
        settled = _wait_payment_status(cli_a, settle_hash, "Success")
        assert settled["payment_preimage"] == settle_preimage
        _wait_payment_status(cli_a, cancel_hash, "Failed")
        _wait_invoice_status(cli_a, settle_hash, "Paid")
        _wait_invoice_status(cli_a, cancel_hash, "Cancelled")

        remaining = expected_hashes - {settle_hash, cancel_hash}
        _wait_committed_tlcs(
            cli_a,
            ch_ab,
            "Outbound",
            remaining,
            123 * amt_ab,
            "A(ab)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            cli_b,
            ch_bc,
            "Outbound",
            remaining,
            123 * amt_bc,
            "B(bc)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            cli_c,
            ch_ca,
            "Outbound",
            remaining,
            123 * amt_ca,
            "C(ca)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        refills = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = cli_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr21 self refill {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            res = cli_a.send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "allow_self_payment": True,
                }
            )
            assert res["payment_hash"] == payment_hash
            refills.append(payment_hash)

        final_hashes = remaining | set(refills)
        ab_a_end = _wait_committed_tlcs(
            cli_a, ch_ab, "Outbound", final_hashes, MAX_TLC_IN_FLIGHT * amt_ab, "A(ab)"
        )
        ab_b_end = _wait_committed_tlcs(
            cli_b, ch_ab, "Inbound", final_hashes, MAX_TLC_IN_FLIGHT * amt_ab, "B(ab)"
        )
        bc_b_end = _wait_committed_tlcs(
            cli_b, ch_bc, "Outbound", final_hashes, MAX_TLC_IN_FLIGHT * amt_bc, "B(bc)"
        )
        bc_c_end = _wait_committed_tlcs(
            cli_c, ch_bc, "Inbound", final_hashes, MAX_TLC_IN_FLIGHT * amt_bc, "C(bc)"
        )
        ca_c_end = _wait_committed_tlcs(
            cli_c, ch_ca, "Outbound", final_hashes, MAX_TLC_IN_FLIGHT * amt_ca, "C(ca)"
        )
        ca_a_end = _wait_committed_tlcs(
            cli_a, ch_ca, "Inbound", final_hashes, MAX_TLC_IN_FLIGHT * amt_ca, "A(ca)"
        )
        _wait_all_payments_inflight(cli_a, refills)
        for payment_hash in refills:
            _wait_invoice_status(cli_a, payment_hash, "Received")

        _assert_channel_healthy(cli_a, ch_ab, 2, "A(ab)")
        _assert_channel_healthy(cli_a, ch_ca, 2, "A(ca)")
        _assert_channel_healthy(cli_b, ch_ab, 2, "B(ab)")
        _assert_channel_healthy(cli_b, ch_bc, 2, "B(bc)")
        _assert_channel_healthy(cli_c, ch_bc, 2, "C(bc)")
        _assert_channel_healthy(cli_c, ch_ca, 2, "C(ca)")

        assert _balances(ab_a_end) == (
            ab_l0 - amt_ab,
            ab_r0 + amt_ab,
            MAX_TLC_IN_FLIGHT * amt_ab,
            0,
        )
        assert _balances(ab_b_end) == (
            ab_r0 + amt_ab,
            ab_l0 - amt_ab,
            0,
            MAX_TLC_IN_FLIGHT * amt_ab,
        )
        assert _balances(bc_b_end) == (
            bc_l0 - amt_bc,
            bc_r0 + amt_bc,
            MAX_TLC_IN_FLIGHT * amt_bc,
            0,
        )
        assert _balances(bc_c_end) == (
            bc_r0 + amt_bc,
            bc_l0 - amt_bc,
            0,
            MAX_TLC_IN_FLIGHT * amt_bc,
        )
        assert _balances(ca_c_end) == (
            ca_l0 - amt_ca,
            ca_r0 + amt_ca,
            MAX_TLC_IN_FLIGHT * amt_ca,
            0,
        )
        assert _balances(ca_a_end) == (
            ca_r0 + amt_ca,
            ca_l0 - amt_ca,
            0,
            MAX_TLC_IN_FLIGHT * amt_ca,
        )

    # TEST-MAP: PCR-22
    def test_udt_channel_reaches_max_tlc_and_recovers(self):
        """
        拓扑：sender (A) - receiver (B) 单条 xUDT 公开通道（1,000 * 10^8 基础单位）。
        1. 给 A 铸造 xUDT 并开启 A-B xUDT 公开通道至双端 ChannelReady，记录基线 UDT 余额。
        2. B 建 125 张 1 * 10^8 xUDT 持单发票，A 连续锁定 125 笔并校验双端 UDT 在途余额与 TLC。
        3. 发送第 126 笔验证有限时间内失败、B 发票保持 Open 且原 125 笔无损。
        4. B 结 1 取 1 后 A 补发 2 笔，校验双端恢复 125 条且 UDT 余额精确净转移 1 * 10^8。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)

        # 1. 给 A 铸造 xUDT 并开启 A-B xUDT 公开通道至双端 ChannelReady，记录基线 UDT 余额。
        udt_script = self.get_account_udt_script(sender.account_private)
        self.faucet(sender.account_private, 0, sender.account_private, 5000 * CKB)
        ch_id = self.open_channel(
            sender,
            receiver,
            1000 * CKB,
            0,
            DEFAULT_FEE_RATE,
            DEFAULT_FEE_RATE,
            udt=udt_script,
        )
        sender_ch = _wait_channel_ready(sender_client, ch_id, "sender(udt)")
        receiver_ch = _wait_channel_ready(receiver_client, ch_id, "receiver(udt)")
        self.wait_graph_channels_sync(sender, 1)
        l0, r0, _, _ = _balances(sender_ch)
        assert _balances(receiver_ch) == (r0, l0, 0, 0)

        # 2. B 建 125 张 1 * 10^8 xUDT 持单发票，A 连续锁定 125 笔并校验双端 UDT 在途余额与 TLC。
        holds = []
        for idx in range(MAX_TLC_IN_FLIGHT):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr22 udt hold {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                    "udt_type_script": udt_script,
                }
            )
            res = sender_client.send_payment({"invoice": invoice["invoice_address"]})
            assert res["payment_hash"] == payment_hash
            holds.append((payment_hash, preimage))

        expected_hashes = {payment_hash for payment_hash, _ in holds}
        s_mid = _wait_committed_tlcs(
            sender_client,
            ch_id,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "sender(udt)",
        )
        r_mid = _wait_committed_tlcs(
            receiver_client,
            ch_id,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver(udt)",
        )
        _wait_all_payments_inflight(sender_client, [h for h, _ in holds])
        for payment_hash, _ in holds:
            _wait_invoice_status(receiver_client, payment_hash, "Received")
        assert _balances(s_mid) == (l0, r0, MAX_TLC_IN_FLIGHT * HOLD_AMOUNT, 0)
        assert _balances(r_mid) == (r0, l0, 0, MAX_TLC_IN_FLIGHT * HOLD_AMOUNT)

        # 3. 发送第 126 笔验证有限时间内失败、B 发票保持 Open 且原 125 笔无损。
        overflow_preimage = self.generate_random_preimage()
        overflow_hash = _sha256_hex(overflow_preimage)
        overflow_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr22 udt overflow 126",
                "payment_hash": overflow_hash,
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
            }
        )
        res_126 = None
        try:
            res_126 = sender_client.send_payment(
                {"invoice": overflow_inv["invoice_address"]}
            )
        except FiberRPCTransportError:
            raise
        except Exception as exc:
            assert str(exc).startswith(
                "Error:"
            ), f"unexpected non-RPC exception: {exc!r}"
        if res_126 is not None:
            _wait_payment_status(sender_client, res_126["payment_hash"], "Failed")
        assert (
            receiver_client.get_invoice({"payment_hash": overflow_hash})["status"]
            == "Open"
        )
        _wait_committed_tlcs(
            sender_client,
            ch_id,
            "Outbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "sender(udt)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch_id,
            "Inbound",
            expected_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver(udt)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        # 4. B 结 1 取 1 后 A 补发 2 笔，校验双端恢复 125 条且 UDT 余额精确净转移 1 * 10^8。
        settle_hash, settle_preimage = holds[0]
        cancel_hash, _ = holds[1]
        receiver_client.settle_invoice(
            {"payment_hash": settle_hash, "payment_preimage": settle_preimage}
        )
        receiver_client.cancel_invoice({"payment_hash": cancel_hash})
        settled = _wait_payment_status(sender_client, settle_hash, "Success")
        assert settled["payment_preimage"] == settle_preimage
        _wait_payment_status(sender_client, cancel_hash, "Failed")
        _wait_invoice_status(receiver_client, settle_hash, "Paid")
        _wait_invoice_status(receiver_client, cancel_hash, "Cancelled")

        remaining = expected_hashes - {settle_hash, cancel_hash}
        _wait_committed_tlcs(
            sender_client,
            ch_id,
            "Outbound",
            remaining,
            123 * HOLD_AMOUNT,
            "sender(udt)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )
        _wait_committed_tlcs(
            receiver_client,
            ch_id,
            "Inbound",
            remaining,
            123 * HOLD_AMOUNT,
            "receiver(udt)",
            timeout=PAYMENT_FINAL_TIMEOUT,
        )

        refills = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            payment_hash = _sha256_hex(preimage)
            invoice = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr22 udt refill {idx}",
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                    "udt_type_script": udt_script,
                }
            )
            res = sender_client.send_payment({"invoice": invoice["invoice_address"]})
            assert res["payment_hash"] == payment_hash
            refills.append(payment_hash)

        final_hashes = remaining | set(refills)
        s_end = _wait_committed_tlcs(
            sender_client,
            ch_id,
            "Outbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "sender(udt)",
        )
        r_end = _wait_committed_tlcs(
            receiver_client,
            ch_id,
            "Inbound",
            final_hashes,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            "receiver(udt)",
        )
        _wait_all_payments_inflight(sender_client, refills)
        for payment_hash in refills:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        _assert_channel_healthy(sender_client, ch_id, 1, "sender(udt)")
        _assert_channel_healthy(receiver_client, ch_id, 1, "receiver(udt)")
        assert _balances(s_end) == (
            l0 - HOLD_AMOUNT,
            r0 + HOLD_AMOUNT,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
            0,
        )
        assert _balances(r_end) == (
            r0 + HOLD_AMOUNT,
            l0 - HOLD_AMOUNT,
            0,
            MAX_TLC_IN_FLIGHT * HOLD_AMOUNT,
        )

    # TEST-MAP: PCR-23
    def test_mpp_splits_across_two_busy_channels_above_old_90_tlc_threshold(self):
        """
        拓扑：sender (A) - receiver (B) 两条 300 CKB 并行公开通道 ch1、ch2。
        1. 建立 ch1、ch2（各 300 CKB）并确认双端 ChannelReady 与 A 路由图同步。
        2. 经 build_router + send_payment_with_router 向 ch1、ch2 各定向锁定 95 笔 1 CKB 持单。
        3. B 建单笔 250 CKB（超单通道剩余约 205 CKB 可用额）的 allow_mpp=true 发票，A 自动路由发款。
        4. 验证 MPP 付款 Success、发票 Paid，双通道双端转移额均大于 0 且之和严格等于 250 CKB，190 笔持单无损。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)
        receiver_pubkey = receiver_client.node_info()["pubkey"]

        # 1. 建立 ch1、ch2（各 300 CKB）并确认双端 ChannelReady 与 A 路由图同步。
        ch1 = self.open_channel(
            sender, receiver, 300 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch2 = self.open_channel(
            sender, receiver, 300 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch1_s = _wait_channel_ready(sender_client, ch1, "sender(ch1)")
        ch2_s = _wait_channel_ready(sender_client, ch2, "sender(ch2)")
        ch1_r = _wait_channel_ready(receiver_client, ch1, "receiver(ch1)")
        ch2_r = _wait_channel_ready(receiver_client, ch2, "receiver(ch2)")
        self.wait_graph_channels_sync(sender, 2)

        ch1_l0, ch1_r0, _, _ = _balances(ch1_s)
        ch2_l0, ch2_r0, _, _ = _balances(ch2_s)
        assert _balances(ch1_r) == (ch1_r0, ch1_l0, 0, 0)
        assert _balances(ch2_r) == (ch2_r0, ch2_l0, 0, 0)
        ch1_op = ch1_s["channel_outpoint"]
        ch2_op = ch2_s["channel_outpoint"]

        # 2. 经 build_router + send_payment_with_router 向 ch1、ch2 各定向锁定 95 笔 1 CKB 持单。
        busy_count = 95
        ch1_hashes = set()
        ch2_hashes = set()
        for idx in range(busy_count):
            for ch_op, target_set, tag in (
                (ch1_op, ch1_hashes, "ch1"),
                (ch2_op, ch2_hashes, "ch2"),
            ):
                preimage = self.generate_random_preimage()
                payment_hash = _sha256_hex(preimage)
                inv = receiver_client.new_invoice(
                    {
                        "amount": hex(HOLD_AMOUNT),
                        "currency": "Fibd",
                        "description": f"pcr23 {tag} hold {idx}",
                        "payment_hash": payment_hash,
                        "hash_algorithm": "sha256",
                    }
                )
                router = sender_client.build_router(
                    {
                        "amount": hex(HOLD_AMOUNT),
                        "hops_info": [
                            {
                                "pubkey": receiver_pubkey,
                                "channel_outpoint": ch_op,
                            }
                        ],
                    }
                )
                res = sender_client.send_payment_with_router(
                    {
                        "invoice": inv["invoice_address"],
                        "router": router["router_hops"],
                    }
                )
                assert res["payment_hash"] == payment_hash
                target_set.add(payment_hash)

        _wait_committed_tlcs(
            sender_client,
            ch1,
            "Outbound",
            ch1_hashes,
            busy_count * HOLD_AMOUNT,
            "sender(ch1)",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch1,
            "Inbound",
            ch1_hashes,
            busy_count * HOLD_AMOUNT,
            "receiver(ch1)",
        )
        _wait_committed_tlcs(
            sender_client,
            ch2,
            "Outbound",
            ch2_hashes,
            busy_count * HOLD_AMOUNT,
            "sender(ch2)",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch2,
            "Inbound",
            ch2_hashes,
            busy_count * HOLD_AMOUNT,
            "receiver(ch2)",
        )

        # 3. B 建单笔 250 CKB（超单通道剩余约 205 CKB 可用额）的 allow_mpp=true 发票，A 自动路由发款。
        mpp_amount = 250 * CKB
        mpp_preimage = self.generate_random_preimage()
        mpp_inv = receiver_client.new_invoice(
            {
                "amount": hex(mpp_amount),
                "currency": "Fibd",
                "description": "pcr23 cross busy channel mpp",
                "payment_preimage": mpp_preimage,
                "hash_algorithm": "sha256",
                "allow_mpp": True,
            }
        )
        mpp_res = sender_client.send_payment(
            {
                "invoice": mpp_inv["invoice_address"],
                "max_parts": hex(8),
            }
        )
        mpp_done = _wait_payment_status(
            sender_client, mpp_res["payment_hash"], "Success"
        )
        assert mpp_done["payment_preimage"] == mpp_preimage
        _wait_invoice_status(receiver_client, mpp_res["payment_hash"], "Paid")

        # 4. 验证 MPP 付款 Success、发票 Paid，双通道双端转移额均大于 0 且之和严格等于 250 CKB，190 笔持单无损。
        ch1_s_end = _wait_committed_tlcs(
            sender_client,
            ch1,
            "Outbound",
            ch1_hashes,
            busy_count * HOLD_AMOUNT,
            "sender(ch1)",
        )
        ch1_r_end = _wait_committed_tlcs(
            receiver_client,
            ch1,
            "Inbound",
            ch1_hashes,
            busy_count * HOLD_AMOUNT,
            "receiver(ch1)",
        )
        ch2_s_end = _wait_committed_tlcs(
            sender_client,
            ch2,
            "Outbound",
            ch2_hashes,
            busy_count * HOLD_AMOUNT,
            "sender(ch2)",
        )
        ch2_r_end = _wait_committed_tlcs(
            receiver_client,
            ch2,
            "Inbound",
            ch2_hashes,
            busy_count * HOLD_AMOUNT,
            "receiver(ch2)",
        )
        _wait_all_payments_inflight(sender_client, list(ch1_hashes | ch2_hashes))
        for payment_hash in ch1_hashes | ch2_hashes:
            _wait_invoice_status(receiver_client, payment_hash, "Received")

        _assert_channel_healthy(sender_client, ch1, 2, "sender(ch1)")
        _assert_channel_healthy(sender_client, ch2, 2, "sender(ch2)")
        _assert_channel_healthy(receiver_client, ch1, 2, "receiver(ch1)")
        _assert_channel_healthy(receiver_client, ch2, 2, "receiver(ch2)")

        d1_s = ch1_l0 - _balances(ch1_s_end)[0]
        d2_s = ch2_l0 - _balances(ch2_s_end)[0]
        d1_r = _balances(ch1_r_end)[0] - ch1_r0
        d2_r = _balances(ch2_r_end)[0] - ch2_r0
        assert (
            d1_s == d1_r and d1_s > 0
        ), f"ch1 delta mismatch or zero: {d1_s} vs {d1_r}"
        assert (
            d2_s == d2_r and d2_s > 0
        ), f"ch2 delta mismatch or zero: {d2_s} vs {d2_r}"
        assert (
            d1_s + d2_s == mpp_amount
        ), f"MPP split sum mismatch: {d1_s} + {d2_s} != {mpp_amount}"
        assert _balances(ch1_s_end) == (
            ch1_l0 - d1_s,
            ch1_r0 + d1_s,
            busy_count * HOLD_AMOUNT,
            0,
        )
        assert _balances(ch1_r_end) == (
            ch1_r0 + d1_r,
            ch1_l0 - d1_r,
            0,
            busy_count * HOLD_AMOUNT,
        )
        assert _balances(ch2_s_end) == (
            ch2_l0 - d2_s,
            ch2_r0 + d2_s,
            busy_count * HOLD_AMOUNT,
            0,
        )
        assert _balances(ch2_r_end) == (
            ch2_r0 + d2_r,
            ch2_l0 - d2_r,
            0,
            busy_count * HOLD_AMOUNT,
        )
