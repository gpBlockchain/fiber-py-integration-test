"""Regression tests for send_payment payment_hash handling."""

from pathlib import Path
import time

import pytest

from framework.basic_fiber import FiberTest
from framework.fiber_rpc import FiberRPCClient
from framework.helper.channel_settlement import unpack_channel_outpoint

CKB = 100_000_000
MAX_REJECT_WAIT_SECONDS = 60
CHANNEL_READY_TIMEOUT_SECONDS = 120


def _single_try_client(fiber, timeout=10):
    return FiberRPCClient(fiber.client.url, try_count=1, timeout=timeout)


def _list_channels_by_id(client, *, include_closed=True):
    return {
        channel["channel_id"]: channel
        for channel in client.list_channels({"include_closed": include_closed})[
            "channels"
        ]
    }


def _channel_balances(channel):
    return int(channel["local_balance"], 16), int(channel["remote_balance"], 16)


def _read_log_since(fiber, offset):
    log_path = Path(fiber.tmp_path) / "node.log"
    if not log_path.is_file():
        return ""
    with log_path.open("rb") as log_file:
        log_file.seek(offset)
        return log_file.read().decode("utf-8", errors="replace")


def _wait_channel_ready(
    client, channel_id, role, timeout=CHANNEL_READY_TIMEOUT_SECONDS
):
    deadline = time.monotonic() + timeout
    last_channel = None
    while time.monotonic() < deadline:
        last_channel = _list_channels_by_id(client, include_closed=True).get(channel_id)
        if (
            last_channel is not None
            and last_channel["state"]["state_name"] == "ChannelReady"
        ):
            return last_channel
        time.sleep(0.5)
    raise AssertionError(
        f"{role} channel {channel_id} did not reach ChannelReady within {timeout}s: "
        f"{last_channel}"
    )


def _wait_channel_tlcs_settled(
    client,
    channel_id,
    role,
    *,
    allow_remove_ack_confirmed,
    timeout=MAX_REJECT_WAIT_SECONDS,
):
    deadline = time.monotonic() + timeout
    last_channel = None
    while time.monotonic() < deadline:
        last_channel = _list_channels_by_id(client, include_closed=True).get(channel_id)
        assert (
            last_channel is not None
        ), f"{role} lost channel {channel_id} from list_channels(include_closed=True)"
        state_name = last_channel["state"]["state_name"]
        assert state_name not in ("ShuttingDown", "Closed"), (
            f"{role} channel {channel_id} unexpectedly entered {state_name}: "
            f"{last_channel}"
        )
        pending_tlcs = last_channel["pending_tlcs"]
        tlcs_clear = (
            all("RemoveAckConfirmed" in tlc["status"].values() for tlc in pending_tlcs)
            if allow_remove_ack_confirmed
            else pending_tlcs == []
        )
        if (
            state_name == "ChannelReady"
            and int(last_channel["offered_tlc_balance"], 16) == 0
            and int(last_channel["received_tlc_balance"], 16) == 0
            and tlcs_clear
        ):
            return last_channel
        time.sleep(0.5)
    raise AssertionError(
        f"{role} channel {channel_id} did not clear active TLCs within {timeout}s: "
        f"{last_channel}"
    )


def _assert_funding_outpoint_live(ckb_client, packed_outpoint, label):
    outpoint = unpack_channel_outpoint(packed_outpoint)
    cell = ckb_client.get_live_cell_with_include_tx_pool(
        outpoint["index"], outpoint["tx_hash"], False, True
    )
    assert (
        cell["status"] == "live"
    ), f"{label} funding outpoint {outpoint} is no longer live: {cell}"


class TestPaymentHash(FiberTest):

    # TEST-MAP: UPH-01
    def test_payment_hash_not_exist(self):
        """
        1. 建立 A - B - C 两条公开 CKB 通道，双向确认 ChannelReady 并同步路由图，记录通道基线与日志偏移。
        2. 确认 C 本地不存在该随机 payment_hash 对应的 invoice（无普通或 hold invoice）。
        3. A 以 keysend=False、不传 invoice 直接调用 send_payment，确认 RPC 受理并远早于 TLC 到期失败为 IncorrectOrUnknownPaymentDetails。
        4. 从 B-C 通道状态、保留的 RemoveAckConfirmed TLC 及 C 节点日志独立证明 B 已转发且由 C 拒收。
        5. 从 A、B、C 三端核对两条通道仍为 ChannelReady、无新增关闭/挂起通道、无活跃 TLC 残留、余额不变且链上 funding cell 仍 live。
        6. C 创建普通 invoice，A 发起合法支付并成功，确认两条通道仍可用、失败 TLC 记录在下次承诺后清空且四端余额准确更新。
        """
        # 拓扑：sender (A) --[500 CKB, public]--> relay (B) --[500 CKB, public]--> receiver (C)
        sender = self.fiber1
        relay = self.fiber2
        receiver = self.start_new_fiber(self.generate_account(1000))
        self.fiber3 = receiver

        sender_client = _single_try_client(sender)
        relay_client = _single_try_client(relay)
        receiver_client = _single_try_client(receiver)
        ckb_client = self.node.getClient()

        # 1. 开设 A-B 与 B-C 两条公开 CKB 通道，双向核对就绪并等待 A 同步两跳路由图。
        ab_channel_id = self.open_channel(
            sender, relay, 500 * CKB, 0, udt=None, other_config={"public": True}
        )
        bc_channel_id = self.open_channel(
            relay, receiver, 500 * CKB, 0, udt=None, other_config={"public": True}
        )

        ab_before_sender = _wait_channel_ready(sender_client, ab_channel_id, "sender")
        ab_before_relay = _wait_channel_ready(relay_client, ab_channel_id, "relay")
        bc_before_relay = _wait_channel_ready(relay_client, bc_channel_id, "relay")
        bc_before_receiver = _wait_channel_ready(
            receiver_client, bc_channel_id, "receiver"
        )
        assert (
            ab_before_sender["channel_outpoint"] == ab_before_relay["channel_outpoint"]
        )
        assert (
            bc_before_relay["channel_outpoint"]
            == bc_before_receiver["channel_outpoint"]
        )
        self.wait_graph_channels_sync(sender, 2)

        ab_outpoint = ab_before_sender["channel_outpoint"]
        bc_outpoint = bc_before_relay["channel_outpoint"]
        _assert_funding_outpoint_live(ckb_client, ab_outpoint, "A-B")
        _assert_funding_outpoint_live(ckb_client, bc_outpoint, "B-C")

        receiver_log_path = Path(receiver.tmp_path) / "node.log"
        receiver_log_offset = (
            receiver_log_path.stat().st_size if receiver_log_path.is_file() else 0
        )
        relay_log_path = Path(relay.tmp_path) / "node.log"
        relay_log_offset = (
            relay_log_path.stat().st_size if relay_log_path.is_file() else 0
        )

        # 2. 确认 C 本地没有任何与该随机 32 字节 payment_hash 对应的 invoice。
        unknown_hash = self.generate_random_preimage()
        assert unknown_hash.startswith("0x") and len(unknown_hash) == 66
        with pytest.raises(Exception, match="invoice not found"):
            receiver_client.get_invoice({"payment_hash": unknown_hash})

        # 3. A 直接发往 C（keysend=False，不传 invoice），确认未被本地 RPC 拒发且立即链下失败。
        unknown_amount = 100 * CKB
        started_at = time.monotonic()
        payment = sender_client.send_payment(
            {
                "target_pubkey": receiver.get_pubkey(),
                "amount": hex(unknown_amount),
                "payment_hash": unknown_hash,
                "keysend": False,
            }
        )
        assert payment["payment_hash"] == unknown_hash, payment
        assert payment["status"] in ("Created", "Inflight"), payment
        assert payment.get("payment_preimage") is None, payment

        failed_payment = None
        deadline = time.monotonic() + MAX_REJECT_WAIT_SECONDS
        while time.monotonic() < deadline:
            current = sender_client.get_payment({"payment_hash": unknown_hash})
            assert current["status"] != "Success", current
            if current["status"] == "Failed":
                failed_payment = current
                break
            time.sleep(0.2)
        elapsed = time.monotonic() - started_at
        assert failed_payment is not None, (
            f"unknown-hash payment did not fail within {MAX_REJECT_WAIT_SECONDS}s: "
            f"{sender_client.get_payment({'payment_hash': unknown_hash})}"
        )
        assert (
            failed_payment["failed_error"] == "IncorrectOrUnknownPaymentDetails"
        ), failed_payment
        assert failed_payment.get("payment_preimage") is None, failed_payment
        assert elapsed < MAX_REJECT_WAIT_SECONDS

        # Fiber V2 会将已确认移除的失败 TLC 保留为 RemoveAckConfirmed，直到下一次承诺更新时清理；
        # 此时所有在途余额必须归零且不得存在活跃 TLC，且不依赖 MaintainChannelTlcs 周期触发。
        ab_after_sender = _wait_channel_tlcs_settled(
            sender_client, ab_channel_id, "sender", allow_remove_ack_confirmed=True
        )
        ab_after_relay = _wait_channel_tlcs_settled(
            relay_client, ab_channel_id, "relay", allow_remove_ack_confirmed=True
        )
        bc_after_relay = _wait_channel_tlcs_settled(
            relay_client, bc_channel_id, "relay", allow_remove_ack_confirmed=True
        )
        bc_after_receiver = _wait_channel_tlcs_settled(
            receiver_client, bc_channel_id, "receiver", allow_remove_ack_confirmed=True
        )

        # 4. 独立证明 B 确实转发到 C，且 C 在收到该 TLC 后于到期前直接链下拒收。
        assert (
            bc_after_relay["latest_commitment_transaction_hash"]
            != bc_before_relay["latest_commitment_transaction_hash"]
        ), "B-C commitment hash on relay did not advance after unknown-hash payment"
        assert (
            bc_after_receiver["latest_commitment_transaction_hash"]
            != bc_before_receiver["latest_commitment_transaction_hash"]
        ), "B-C commitment hash on receiver did not advance after unknown-hash payment"

        # nervosnetwork/fiber#1893 之后，已本地应用移除的失败 TLC 不再出现在 list_channels.pending_tlcs；
        # 兼容旧节点残留 RemoveAckConfirmed 的情况，均不允许存在任何活跃 TLC。
        bc_relay_tlcs = [
            tlc
            for tlc in bc_after_relay["pending_tlcs"]
            if tlc["payment_hash"] == unknown_hash
        ]
        bc_receiver_tlcs = [
            tlc
            for tlc in bc_after_receiver["pending_tlcs"]
            if tlc["payment_hash"] == unknown_hash
        ]
        assert len(bc_relay_tlcs) <= 1, bc_after_relay["pending_tlcs"]
        for tlc in bc_relay_tlcs:
            assert tlc["status"] == {"Outbound": "RemoveAckConfirmed"}, tlc
            assert int(tlc["amount"], 16) == unknown_amount
        assert len(bc_receiver_tlcs) <= 1, bc_after_receiver["pending_tlcs"]
        for tlc in bc_receiver_tlcs:
            assert tlc["status"] == {"Inbound": "RemoveAckConfirmed"}, tlc
            assert int(tlc["amount"], 16) == unknown_amount
            # 确认失败时间早于 B-C 末跳 TLC 到期时间，而非挂起到期才失败。
            assert int(failed_payment["last_updated_at"], 16) < int(
                tlc["expiry"], 16
            ), (failed_payment, tlc)

        ab_relay_tlcs = [
            tlc
            for tlc in ab_after_relay["pending_tlcs"]
            if tlc["payment_hash"] == unknown_hash
        ]
        assert len(ab_relay_tlcs) <= 1, ab_after_relay["pending_tlcs"]
        for tlc in ab_relay_tlcs:
            assert tlc["status"] == {"Inbound": "RemoveAckConfirmed"}, tlc

        hash_needle = unknown_hash.lower()
        bc_id_needle = bc_channel_id.lower()
        log_deadline = time.monotonic() + 10
        receiver_log = ""
        while time.monotonic() < log_deadline:
            receiver_log = _read_log_since(receiver, receiver_log_offset)
            lines = receiver_log.splitlines()
            has_missing_preimage = any(
                "preimage is not found for payment hash" in line
                and hash_needle in line.lower()
                for line in lines
            )
            has_final_reject = any(
                "FinalIncorrectPaymentHash" in line
                and "IncorrectOrUnknownPaymentDetails" in line
                and bc_id_needle in line.lower()
                for line in lines
            )
            if has_missing_preimage and has_final_reject:
                break
            time.sleep(0.2)
        else:
            raise AssertionError(
                f"receiver node.log did not record rejection for {unknown_hash} on "
                f"{bc_channel_id}:\n{receiver_log[-4000:]}"
            )
        relay_log = _read_log_since(relay, relay_log_offset)
        assert "FinalIncorrectPaymentHash" not in relay_log, relay_log[-4000:]

        # 5. 从 A、B、C 三端独立核对通道未强关、无新增关闭/挂起记录、余额一致且 funding 仍 live。
        assert set(_list_channels_by_id(sender_client, include_closed=True)) == {
            ab_channel_id
        }
        assert set(_list_channels_by_id(relay_client, include_closed=True)) == {
            ab_channel_id,
            bc_channel_id,
        }
        assert set(_list_channels_by_id(receiver_client, include_closed=True)) == {
            bc_channel_id
        }
        for role, client in (
            ("sender", sender_client),
            ("relay", relay_client),
            ("receiver", receiver_client),
        ):
            pending_channels = client.list_channels({"only_pending": True})["channels"]
            assert (
                pending_channels == []
            ), f"{role} pending channels: {pending_channels}"

        for role, before, after in (
            ("sender A-B", ab_before_sender, ab_after_sender),
            ("relay A-B", ab_before_relay, ab_after_relay),
            ("relay B-C", bc_before_relay, bc_after_relay),
            ("receiver B-C", bc_before_receiver, bc_after_receiver),
        ):
            assert after["state"]["state_name"] == "ChannelReady", (role, after)
            assert after["shutdown_transaction_hash"] is None, (role, after)
            assert after["failure_detail"] is None, (role, after)
            assert after["offered_tlc_balance"] == "0x0", (role, after)
            assert after["received_tlc_balance"] == "0x0", (role, after)
            assert _channel_balances(after) == _channel_balances(before), (
                role,
                before,
                after,
            )

        with pytest.raises(Exception, match="invoice not found"):
            receiver_client.get_invoice({"payment_hash": unknown_hash})
        _assert_funding_outpoint_live(ckb_client, ab_outpoint, "A-B")
        _assert_funding_outpoint_live(ckb_client, bc_outpoint, "B-C")

        # 6. 发起一笔合法 A -> B -> C invoice 支付，确认通道仍可用、失败 TLC 被清理且四端余额正确。
        followup_amount = 10 * CKB
        followup_preimage = self.generate_random_preimage()
        followup_invoice = receiver_client.new_invoice(
            {
                "amount": hex(followup_amount),
                "currency": "Fibd",
                "description": "follow-up valid payment after unknown hash",
                "expiry": "0xe10",
                "payment_preimage": followup_preimage,
                "hash_algorithm": "ckb_hash",
            }
        )
        followup_hash = followup_invoice["invoice"]["data"]["payment_hash"]
        followup_sent = sender_client.send_payment(
            {"invoice": followup_invoice["invoice_address"]}
        )
        assert followup_sent["payment_hash"] == followup_hash, followup_sent
        self.wait_payment_state(
            sender, followup_hash, "Success", timeout=MAX_REJECT_WAIT_SECONDS
        )
        self.wait_invoice_state(
            receiver, followup_hash, "Paid", timeout=MAX_REJECT_WAIT_SECONDS
        )

        followup_result = sender_client.get_payment({"payment_hash": followup_hash})
        assert followup_result["payment_preimage"] == followup_preimage, followup_result
        relay_fee_rate = int(bc_before_relay["tlc_fee_proportional_millionths"], 16)
        expected_fee = (followup_amount * relay_fee_rate + 999_999) // 1_000_000
        assert int(followup_result["fee"], 16) == expected_fee, followup_result

        ab_final_sender = _wait_channel_tlcs_settled(
            sender_client, ab_channel_id, "sender", allow_remove_ack_confirmed=False
        )
        ab_final_relay = _wait_channel_tlcs_settled(
            relay_client, ab_channel_id, "relay", allow_remove_ack_confirmed=False
        )
        bc_final_relay = _wait_channel_tlcs_settled(
            relay_client, bc_channel_id, "relay", allow_remove_ack_confirmed=False
        )
        bc_final_receiver = _wait_channel_tlcs_settled(
            receiver_client, bc_channel_id, "receiver", allow_remove_ack_confirmed=False
        )

        ab_sender_local, ab_sender_remote = _channel_balances(ab_before_sender)
        bc_relay_local, bc_relay_remote = _channel_balances(bc_before_relay)
        assert _channel_balances(ab_final_sender) == (
            ab_sender_local - followup_amount - expected_fee,
            ab_sender_remote + followup_amount + expected_fee,
        )
        assert _channel_balances(ab_final_relay) == (
            ab_sender_remote + followup_amount + expected_fee,
            ab_sender_local - followup_amount - expected_fee,
        )
        assert _channel_balances(bc_final_relay) == (
            bc_relay_local - followup_amount,
            bc_relay_remote + followup_amount,
        )
        assert _channel_balances(bc_final_receiver) == (
            bc_relay_remote + followup_amount,
            bc_relay_local - followup_amount,
        )
        for role, channel in (
            ("sender A-B", ab_final_sender),
            ("relay A-B", ab_final_relay),
            ("relay B-C", bc_final_relay),
            ("receiver B-C", bc_final_receiver),
        ):
            assert channel["state"]["state_name"] == "ChannelReady", (role, channel)
            assert channel["shutdown_transaction_hash"] is None, (role, channel)
            assert channel["pending_tlcs"] == [], (role, channel)
        _assert_funding_outpoint_live(ckb_client, ab_outpoint, "A-B")
        _assert_funding_outpoint_live(ckb_client, bc_outpoint, "B-C")

    def test_rand_hash_Musig2VerifyError(self):
        account_private = self.generate_account(1000)
        self.fiber3 = self.start_new_fiber(account_private)
        self.fiber3.connect_peer(self.fiber2)
        self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(500 * 100000000),
                "public": True,
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
        )
        self.fiber2.get_client().open_channel(
            {
                "pubkey": self.fiber3.get_pubkey(),
                "funding_amount": hex(500 * 100000000),
                "public": True,
            }
        )
        self.wait_for_channel_state(
            self.fiber3.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
        )

        invoice = self.fiber3.get_client().new_invoice(
            {
                "amount": hex(100 * 100000000),
                "currency": "Fibd",
                "description": "test invoice generated by node2",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        parse_invoice = self.fiber2.get_client().parse_invoice(
            {"invoice": invoice["invoice_address"]}
        )

        payment1 = self.fiber1.get_client().send_payment(
            {
                "target_pubkey": parse_invoice["invoice"]["data"]["attrs"][4][
                    "payee_public_key"
                ],
                "currency": parse_invoice["invoice"]["currency"],
                "payment_hash": self.generate_random_preimage(),
                "amount": invoice["invoice"]["amount"],
                "dry_run": True,
            }
        )
        payment1 = self.fiber1.get_client().send_payment(
            {
                "target_pubkey": parse_invoice["invoice"]["data"]["attrs"][4][
                    "payee_public_key"
                ],
                "currency": parse_invoice["invoice"]["currency"],
                "payment_hash": self.generate_random_preimage(),
                "amount": invoice["invoice"]["amount"],
                # "dry_run": True,
            }
        )
        self.wait_payment_state(self.fiber1, payment1["payment_hash"], "Failed")
        channels = self.fiber1.get_client().list_channels({})
        assert channels["channels"][0]["state"]["state_name"] == "ChannelReady"
        assert channels["channels"][0]["offered_tlc_balance"] == "0x0"

    def test_paid_hash(self):
        """
        rand hash
        Returns:
        """
        self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(500 * 100000000),
                "public": True,
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady"
        )
        time.sleep(1)
        invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(1 * 100000000),
                "currency": "Fibd",
                "description": "test invoice generated by node2",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        payment = self.fiber1.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
            }
        )
        self.wait_invoice_state(self.fiber2, payment["payment_hash"], "Paid")

        # Payment session already exists
        with pytest.raises(Exception) as exc_info:
            self.fiber1.get_client().send_payment(
                {
                    "invoice": invoice["invoice_address"],
                }
            )
        expected_error_message = "Payment session already exists"
        assert expected_error_message in exc_info.value.args[0], (
            f"Expected substring '{expected_error_message}' "
            f"not found in actual string '{exc_info.value.args[0]}'"
        )
