"""v0.10.1 显式 max_tlc_value_in_flight=2^128-1 约束 V2 通道含在途持单升级至 CURRENT_DEV（V2UP-19）。"""

from tempfile import TemporaryDirectory
import time

from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    calculate_payment_hash,
    get_channel,
    wait_for_result,
)
from framework.test_fiber import FiberConfigPath

from ._helpers import MigrationFiberTest, wait_peer_connected

CKB = 100_000_000
LARGE_MAX_TLC_VALUE = (1 << 128) - 1
HOLD_FINAL_EXPIRY_DELTA = 43_200_000
EXPIRY_MARGIN_MS = 4 * 3600 * 1000 * 2 // 3 + 60_000


class TestLargeU128ChannelConstraints(MigrationFiberTest):
    # TEST-MAP: V2UP-19
    def test_auto_migrate_v081_explicit_max_tlc_value_in_flight(self):
        """
        1. 两个 v0.10.1 节点显式以 max_tlc_value_in_flight=2^128-1 开通/接受公开 CKB V2 通道，并锁入 1 Shannon 持单。
        2. 核对扣裕量后的到期窗口充足，停机备份后由 CURRENT_DEV 预检并原地自动迁移两节点原目录。
        3. 重连后核对原通道身份、大约束通道可正常恢复、收方 Received 与发方 Inflight 及原 TLC 均保持不变。
        4. 在 CURRENT_DEV 上交付原像兑现原持单，核对唯一一次到账、在途清零与随后双向付款成功。
        """
        # 1. 拓扑：node_a(110 CKB) ↔ node_b(1000 CKB)，公开 V2，双方显式传入 max_tlc_value_in_flight=2^128-1。
        node_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000),
            fiber_version=FiberConfigPath.V0101_DEV,
            env={"FIBER_AUTO_ACCEPT_CHANNEL_CKB_FUNDING_AMOUNT": "0"},
        )
        for peer in (node_a, node_b):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info

        node_a.connect_peer(node_b)
        wait_peer_connected(node_a, timeout=30)
        temporary_channel = node_a.get_client().open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB + 10 * CKB),
                "public": True,
                "max_tlc_value_in_flight": hex(LARGE_MAX_TLC_VALUE),
            }
        )
        temp_id = temporary_channel["temporary_channel_id"]
        wait_for_result(
            "node_b 收到待接受通道请求",
            lambda: any(
                c["channel_id"] == temp_id
                for c in node_b.get_client().list_channels({"only_pending": True})[
                    "channels"
                ]
            ),
            timeout=60,
        )
        node_b.get_client().accept_channel(
            {
                "temporary_channel_id": temp_id,
                "funding_amount": hex(1000 * CKB),
                "max_tlc_value_in_flight": hex(LARGE_MAX_TLC_VALUE),
            }
        )
        channel_id = self.wait_for_new_channel_state(
            node_a.get_client(), node_b.get_pubkey(), "ChannelReady", set(), timeout=120
        )
        self.wait_for_channel_state(
            node_b.get_client(),
            node_a.get_pubkey(),
            "ChannelReady",
            timeout=120,
            channel_id=channel_id,
        )

        before_a = get_channel(node_a, channel_id)
        before_b = get_channel(node_b, channel_id)
        expected_a = int(before_a["local_balance"], 16)
        expected_b = int(before_b["local_balance"], 16)
        outpoint = before_a["channel_outpoint"]
        assert outpoint == before_b["channel_outpoint"]

        hold_amount = 1
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "sha256")
        invoice = node_b.get_client().new_invoice(
            {
                "amount": hex(hold_amount),
                "currency": "Fibd",
                "description": "v2up-19 large u128 hold invoice",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
            }
        )
        sent = node_a.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
                "timeout": hex(600),
            }
        )
        assert sent["payment_hash"] == payment_hash
        self.wait_invoice_state(node_b, payment_hash, "Received", timeout=120)

        def committed_tlcs():
            rows = (get_channel(node_a, channel_id), get_channel(node_b, channel_id))
            out_tlcs = [
                t
                for t in rows[0]["pending_tlcs"]
                if t["payment_hash"] == payment_hash
                and t["status"] == {"Outbound": "Committed"}
            ]
            in_tlcs = [
                t
                for t in rows[1]["pending_tlcs"]
                if t["payment_hash"] == payment_hash
                and t["status"] == {"Inbound": "Committed"}
            ]
            if len(out_tlcs) == 1 and len(in_tlcs) == 1:
                return rows, out_tlcs[0], in_tlcs[0]
            return None

        rows_before, out_before, in_before = wait_for_result(
            "两端均已 Committed 原 1 Shannon 持单", committed_tlcs, timeout=120
        )
        assert int(out_before["amount"], 16) == hold_amount
        assert int(in_before["amount"], 16) == hold_amount
        assert int(rows_before[0]["offered_tlc_balance"], 16) == hold_amount
        assert int(rows_before[1]["received_tlc_balance"], 16) == hold_amount
        payment_before = node_a.get_client().get_payment({"payment_hash": payment_hash})
        assert payment_before["status"] == "Inflight", payment_before
        assert payment_before.get("payment_preimage") is None, payment_before

        # 2. 核对扣裕量后的到期窗口充足，停机备份并原地迁移到 CURRENT_DEV。
        now_ms = int(time.time() * 1000)
        for tlc in (out_before, in_before):
            remaining_safe_ms = int(tlc["expiry"], 16) - now_ms - EXPIRY_MARGIN_MS
            assert remaining_safe_ms >= 600_000, (tlc, remaining_safe_ms)

        node_a.stop()
        node_b.stop()
        with TemporaryDirectory(prefix="v2up-19-u128-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            mig_a = migrate_stopped_store(node_a, FiberConfigPath.CURRENT_DEV)
            mig_b = migrate_stopped_store(node_b, FiberConfigPath.CURRENT_DEV)
        for migration_log in (mig_a, mig_b):
            assert b"20260925120000" in migration_log, migration_log[-3000:]
            assert b"Migration complete" in migration_log, migration_log[-3000:]

        # 3. 重连后核对原通道身份与 1 Shannon 持单在途状态完整保留。
        node_a.connect_peer(node_b)
        for peer, other in ((node_a, node_b), (node_b, node_a)):
            self.wait_for_channel_state(
                peer.get_client(),
                other.get_pubkey(),
                "ChannelReady",
                timeout=120,
                channel_id=channel_id,
            )
        rows_after, out_after, in_after = wait_for_result(
            "升级后两端仍保留原 Committed TLC", committed_tlcs, timeout=120
        )
        assert rows_after[0]["channel_outpoint"] == outpoint
        assert rows_after[1]["channel_outpoint"] == outpoint
        assert out_after["id"] == out_before["id"]
        assert in_after["id"] == in_before["id"]
        assert int(out_after["amount"], 16) == hold_amount
        assert int(in_after["amount"], 16) == hold_amount
        assert int(rows_after[0]["offered_tlc_balance"], 16) == hold_amount
        assert int(rows_after[1]["received_tlc_balance"], 16) == hold_amount
        assert (
            node_b.get_client().get_invoice({"payment_hash": payment_hash})["status"]
            == "Received"
        )
        payment_after = node_a.get_client().get_payment({"payment_hash": payment_hash})
        assert payment_after["status"] == "Inflight", payment_after
        assert payment_after.get("payment_preimage") is None, payment_after

        # 4. 在 CURRENT_DEV 上兑现原持单，核对在途清零、余额精确并继续双向付款。
        node_b.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self.wait_payment_state(node_a, payment_hash, "Success", timeout=120)
        self.wait_invoice_state(node_b, payment_hash, "Paid", timeout=120)
        settled_payment = node_a.get_client().get_payment(
            {"payment_hash": payment_hash}
        )
        assert settled_payment["payment_preimage"] == preimage, settled_payment

        expected_a -= hold_amount
        expected_b += hold_amount
        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, channel_id, timeout=120)
        settled_a = get_channel(node_a, channel_id)
        settled_b = get_channel(node_b, channel_id)
        assert int(settled_a["local_balance"], 16) == expected_a
        assert int(settled_b["local_balance"], 16) == expected_b
        assert int(settled_a["offered_tlc_balance"], 16) == 0
        assert int(settled_b["received_tlc_balance"], 16) == 0

        for payer, payee, amount in (
            (node_a, node_b, 1 * CKB),
            (node_b, node_a, 1 * CKB),
        ):
            next_preimage = self.generate_random_preimage()
            next_hash = calculate_payment_hash(next_preimage, "sha256")
            next_inv = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-19 large u128 post-upgrade",
                    "payment_preimage": next_preimage,
                    "hash_algorithm": "sha256",
                }
            )
            next_sent = payer.get_client().send_payment(
                {"invoice": next_inv["invoice_address"], "max_parts": "0x1"}
            )
            assert next_sent["payment_hash"] == next_hash
            self.wait_payment_state(payer, next_hash, "Success", timeout=120)
            self.wait_invoice_state(payee, next_hash, "Paid", timeout=120)
            if payer is node_a:
                expected_a -= amount
                expected_b += amount
            else:
                expected_a += amount
                expected_b -= amount

        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, channel_id, timeout=120)
        assert int(get_channel(node_a, channel_id)["local_balance"], 16) == expected_a
        assert int(get_channel(node_b, channel_id)["local_balance"], 16) == expected_b
