"""v0.10.1 默认约束 V2 通道含在途持单原地升级至 CURRENT_DEV 后兑现（V2UP-19）。"""

from tempfile import TemporaryDirectory
import time

from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    calculate_payment_hash,
    get_channel,
    wait_for_result,
)
from framework.test_fiber import FiberConfigPath

from ._helpers import MigrationFiberTest

CKB = 100_000_000
HOLD_FINAL_EXPIRY_DELTA = 43_200_000
EXPIRY_MARGIN_MS = 4 * 3600 * 1000 * 2 // 3 + 60_000


class TestPendingHoldInvoiceMigration(MigrationFiberTest):
    # TEST-MAP: V2UP-19
    def test_auto_migrate_v081_pending_hold_invoice(self):
        """
        1. 两个 v0.10.1 节点建默认约束公开 CKB V2 通道，发起 1 CKB 显式足量 final_expiry_delta 持单并确认两端 Committed。
        2. 核对扣裕量后的到期窗口充足，停机备份后由 CURRENT_DEV 预检并原地自动迁移两节点原目录。
        3. 重连后核对原通道身份、收方 Received、发方 Inflight 与原在途 TLC 金额/方向/hash 保持不变。
        4. 在 CURRENT_DEV 上交付原像兑现原持单，核对唯一一次到账、在途清零与随后双向付款成功。
        """
        # 1. 拓扑：node_a --(1000 CKB, 公开 V2, 默认约束)--> node_b；发起 1 CKB 持单。
        node_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        for peer in (node_a, node_b):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info

        channel_id = self.open_channel(
            node_a, node_b, 1000 * CKB, 0, other_config={"public": True}
        )
        before_a = get_channel(node_a, channel_id)
        before_b = get_channel(node_b, channel_id)
        expected_a = int(before_a["local_balance"], 16)
        expected_b = int(before_b["local_balance"], 16)
        outpoint = before_a["channel_outpoint"]
        assert outpoint == before_b["channel_outpoint"]

        hold_amount = 1 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "sha256")
        invoice = node_b.get_client().new_invoice(
            {
                "amount": hex(hold_amount),
                "currency": "Fibd",
                "description": "v2up-19 default constraint hold invoice",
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
            "两端均已 Committed 原持单 TLC", committed_tlcs, timeout=120
        )
        assert int(out_before["amount"], 16) == hold_amount
        assert int(in_before["amount"], 16) == hold_amount
        assert int(rows_before[0]["offered_tlc_balance"], 16) == hold_amount
        assert int(rows_before[1]["received_tlc_balance"], 16) == hold_amount
        payment_before = node_a.get_client().get_payment({"payment_hash": payment_hash})
        assert payment_before["status"] == "Inflight", payment_before
        assert payment_before.get("payment_preimage") is None, payment_before

        # 2. 核对扣裕量后的到期窗口充足，再停机备份并原地迁移到 CURRENT_DEV。
        now_ms = int(time.time() * 1000)
        for tlc in (out_before, in_before):
            remaining_safe_ms = int(tlc["expiry"], 16) - now_ms - EXPIRY_MARGIN_MS
            assert remaining_safe_ms >= 600_000, (tlc, remaining_safe_ms)

        node_a.stop()
        node_b.stop()
        with TemporaryDirectory(prefix="v2up-19-default-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            mig_a = migrate_stopped_store(node_a, FiberConfigPath.CURRENT_DEV)
            mig_b = migrate_stopped_store(node_b, FiberConfigPath.CURRENT_DEV)
        for migration_log in (mig_a, mig_b):
            assert b"20260925120000" in migration_log, migration_log[-3000:]
            assert b"Migration complete" in migration_log, migration_log[-3000:]

        # 3. 重连后核对原通道身份与原持单在途状态完整保留。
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

        # 4. 在 CURRENT_DEV 上交付原像兑现原持单，核对账本后继续双向付款。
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
            (node_a, node_b, 2 * CKB),
            (node_b, node_a, 1 * CKB),
        ):
            next_preimage = self.generate_random_preimage()
            next_hash = calculate_payment_hash(next_preimage, "sha256")
            next_inv = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-19 default post-upgrade",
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
