"""v0.10.1 三节点双通道中继原地升级至 CURRENT_DEV 并继续跨跳转发（V2UP-20）。"""

from tempfile import TemporaryDirectory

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


class TestMultiChannelMigration(MigrationFiberTest):
    # TEST-MAP: V2UP-20
    def test_auto_migrate_v081_three_node_route(self):
        """
        1. 三个 v0.10.1 节点建立 A–B–C 两条公开 CKB V2 通道并完成首笔跨跳付款，记录双跳通道与四侧余额。
        2. 三节点停机备份后全部由 CURRENT_DEV 预检并原地自动迁移。
        3. 重连后核对中继 B 保留全部两条原通道身份与四侧余额，且历史付款可查。
        4. 在 CURRENT_DEV 上经 A→B→C 再次跨跳付款，核对三方净额变化与中继费。
        """
        # 1. 拓扑：node_a --(1000 CKB, 公开 V2)--> node_b --(1000 CKB, 公开 V2)--> node_c。
        node_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        node_c = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        for peer in (node_a, node_b, node_c):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info

        ch_ab = self.open_channel(
            node_a, node_b, 1000 * CKB, 0, other_config={"public": True}
        )
        ch_bc = self.open_channel(
            node_b, node_c, 1000 * CKB, 0, other_config={"public": True}
        )
        outpoint_ab = get_channel(node_a, ch_ab)["channel_outpoint"]
        outpoint_bc = get_channel(node_b, ch_bc)["channel_outpoint"]
        wait_for_result(
            "node_a 图同步可见两条公开通道",
            lambda: {outpoint_ab, outpoint_bc}
            <= {
                c["channel_outpoint"]
                for c in node_a.get_client().graph_channels({})["channels"]
            },
            timeout=120,
        )

        pre_amount = 10 * CKB
        pre_preimage = self.generate_random_preimage()
        pre_hash = calculate_payment_hash(pre_preimage, "sha256")
        pre_inv = node_c.get_client().new_invoice(
            {
                "amount": hex(pre_amount),
                "currency": "Fibd",
                "description": "v2up-20 pre-upgrade route",
                "payment_preimage": pre_preimage,
                "hash_algorithm": "sha256",
            }
        )
        pre_sent = node_a.get_client().send_payment(
            {"invoice": pre_inv["invoice_address"], "max_parts": "0x1"}
        )
        assert pre_sent["payment_hash"] == pre_hash
        self.wait_payment_state(node_a, pre_hash, "Success", timeout=120)
        self.wait_invoice_state(node_c, pre_hash, "Paid", timeout=120)

        for peer, cid in (
            (node_a, ch_ab),
            (node_b, ch_ab),
            (node_b, ch_bc),
            (node_c, ch_bc),
        ):
            self.wait_channel_tlcs_settled(peer, cid, timeout=120)

        snap = {
            "a_ab": get_channel(node_a, ch_ab),
            "b_ab": get_channel(node_b, ch_ab),
            "b_bc": get_channel(node_b, ch_bc),
            "c_bc": get_channel(node_c, ch_bc),
        }
        assert len(node_b.get_client().list_channels({})["channels"]) == 2

        # 2. 三节点停机备份，全部由 CURRENT_DEV 预检并原地迁移。
        for peer in (node_a, node_b, node_c):
            peer.stop()
        with TemporaryDirectory(prefix="v2up-20-multi-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b, node_c), backup_dir)
            for peer in (node_a, node_b, node_c):
                mig_log = migrate_stopped_store(peer, FiberConfigPath.CURRENT_DEV)
                assert b"20260925120000" in mig_log, mig_log[-3000:]
                assert b"Migration complete" in mig_log, mig_log[-3000:]

        # 3. 重连后核对中继 B 保留全部两条原通道与四侧余额，历史付款可查。
        node_a.connect_peer(node_b)
        node_b.connect_peer(node_c)
        for peer, other, cid in (
            (node_a, node_b, ch_ab),
            (node_b, node_a, ch_ab),
            (node_b, node_c, ch_bc),
            (node_c, node_b, ch_bc),
        ):
            self.wait_for_channel_state(
                peer.get_client(),
                other.get_pubkey(),
                "ChannelReady",
                timeout=120,
                channel_id=cid,
            )

        b_channels = node_b.get_client().list_channels({})["channels"]
        assert {c["channel_id"] for c in b_channels} == {ch_ab, ch_bc}, b_channels
        assert {c["channel_outpoint"] for c in b_channels} == {
            outpoint_ab,
            outpoint_bc,
        }, b_channels
        for key, (peer, cid) in (
            ("a_ab", (node_a, ch_ab)),
            ("b_ab", (node_b, ch_ab)),
            ("b_bc", (node_b, ch_bc)),
            ("c_bc", (node_c, ch_bc)),
        ):
            after = get_channel(peer, cid)
            for field in (
                "channel_id",
                "channel_outpoint",
                "local_balance",
                "remote_balance",
                "latest_commitment_transaction_hash",
            ):
                assert after[field] == snap[key][field], (key, field)
        pre_payment = node_a.get_client().get_payment({"payment_hash": pre_hash})
        assert pre_payment["status"] == "Success", pre_payment
        assert pre_payment["payment_preimage"] == pre_preimage, pre_payment

        # 4. 在 CURRENT_DEV 上经 A→B→C 再次跨跳付款，核对三方净额与中继费。
        wait_for_result(
            "升级后 node_a 图同步可见两条原通道",
            lambda: {outpoint_ab, outpoint_bc}
            <= {
                c["channel_outpoint"]
                for c in node_a.get_client().graph_channels({})["channels"]
            },
            timeout=120,
        )
        post_amount = 5 * CKB
        post_preimage = self.generate_random_preimage()
        post_hash = calculate_payment_hash(post_preimage, "sha256")
        post_inv = node_c.get_client().new_invoice(
            {
                "amount": hex(post_amount),
                "currency": "Fibd",
                "description": "v2up-20 post-upgrade route",
                "payment_preimage": post_preimage,
                "hash_algorithm": "sha256",
            }
        )
        post_sent = node_a.get_client().send_payment(
            {"invoice": post_inv["invoice_address"], "max_parts": "0x1"}
        )
        assert post_sent["payment_hash"] == post_hash
        self.wait_payment_state(node_a, post_hash, "Success", timeout=120)
        self.wait_invoice_state(node_c, post_hash, "Paid", timeout=120)
        post_payment = node_a.get_client().get_payment({"payment_hash": post_hash})
        assert post_payment["payment_preimage"] == post_preimage, post_payment
        fee = int(post_payment["fee"], 16)

        for peer, cid in (
            (node_a, ch_ab),
            (node_b, ch_ab),
            (node_b, ch_bc),
            (node_c, ch_bc),
        ):
            self.wait_channel_tlcs_settled(peer, cid, timeout=120)

        a_ab_after = int(get_channel(node_a, ch_ab)["local_balance"], 16)
        b_ab_after = int(get_channel(node_b, ch_ab)["local_balance"], 16)
        b_bc_after = int(get_channel(node_b, ch_bc)["local_balance"], 16)
        c_bc_after = int(get_channel(node_c, ch_bc)["local_balance"], 16)

        assert int(snap["a_ab"]["local_balance"], 16) - a_ab_after == post_amount + fee
        assert b_ab_after - int(snap["b_ab"]["local_balance"], 16) == post_amount + fee
        assert int(snap["b_bc"]["local_balance"], 16) - b_bc_after == post_amount
        assert c_bc_after - int(snap["c_bc"]["local_balance"], 16) == post_amount
        assert fee >= 0
