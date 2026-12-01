"""v0.10.1 公开 UDT V2 通道原地自动迁移至 CURRENT_DEV 及二次重启幂等（V2UP-18）。"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    calculate_payment_hash,
    get_channel,
    start_with_confirm,
    wait_for_result,
)
from framework.test_fiber import FiberConfigPath

from ._helpers import MigrationFiberTest

UDT_UNIT = 100_000_000


class TestUdtChannelMigration(MigrationFiberTest):
    # TEST-MAP: V2UP-18
    def test_auto_migrate_v081_udt_channel(self):
        """
        1. 两个 v0.10.1 节点建立公开 UDT V2 通道并完成双向付款，记录资产脚本、通道与历史付款。
        2. 停机备份后由 CURRENT_DEV 预检并原地自动迁移两节点原目录。
        3. 重连后核对原 UDT 通道身份、资产脚本、余额与升级前付款历史保持完整。
        4. 在 CURRENT_DEV 上沿原 UDT 通道双向付款，核对代币净额与在途归零。
        5. 停启 node_a 并向迁移提示传入 n，核对无需再次迁移、RPC 就绪且 UDT 通道资金不变。
        """
        # 1. 拓扑：node_a --(1000 UDT, 公开 V2)--> node_b；双方先完成双向 UDT 付款。
        udt_script = self.get_account_udt_script(self.account1_private_key)
        node_a = self.start_new_fiber(
            self.generate_account(10000, self.account1_private_key, 2000 * UDT_UNIT),
            fiber_version=FiberConfigPath.V0101_DEV,
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V0101_DEV
        )
        for peer in (node_a, node_b):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info

        channel_id = self.open_channel(
            node_a,
            node_b,
            1000 * UDT_UNIT,
            0,
            udt=udt_script,
            other_config={"public": True},
        )
        before_a = get_channel(node_a, channel_id)
        before_b = get_channel(node_b, channel_id)
        expected_a = int(before_a["local_balance"], 16)
        expected_b = int(before_b["local_balance"], 16)

        history = []
        for payer, payee, amount in (
            (node_a, node_b, 10 * UDT_UNIT),
            (node_b, node_a, 3 * UDT_UNIT),
        ):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-18 udt pre-upgrade",
                    "payment_preimage": preimage,
                    "hash_algorithm": "sha256",
                    "udt_type_script": udt_script,
                }
            )
            sent = payer.get_client().send_payment(
                {"invoice": invoice["invoice_address"], "max_parts": "0x1"}
            )
            assert sent["payment_hash"] == payment_hash
            self.wait_payment_state(payer, payment_hash, "Success", timeout=120)
            self.wait_invoice_state(payee, payment_hash, "Paid", timeout=120)
            history.append((payer, payee, payment_hash, preimage))
            if payer is node_a:
                expected_a -= amount
                expected_b += amount
            else:
                expected_a += amount
                expected_b -= amount

        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, channel_id, timeout=120)
        snap_a = get_channel(node_a, channel_id)
        snap_b = get_channel(node_b, channel_id)
        assert snap_a["channel_outpoint"] == snap_b["channel_outpoint"]
        assert snap_a["funding_udt_type_script"] == udt_script
        assert snap_b["funding_udt_type_script"] == udt_script
        assert int(snap_a["local_balance"], 16) == expected_a
        assert int(snap_b["local_balance"], 16) == expected_b
        assert snap_a["latest_commitment_transaction_hash"]
        assert snap_b["latest_commitment_transaction_hash"]

        # 2. 停机备份两节点原目录，再由 CURRENT_DEV 预检并原地自动迁移。
        node_a.stop()
        node_b.stop()
        with TemporaryDirectory(prefix="v2up-18-udt-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            mig_a = migrate_stopped_store(node_a, FiberConfigPath.CURRENT_DEV)
            mig_b = migrate_stopped_store(node_b, FiberConfigPath.CURRENT_DEV)
        for migration_log in (mig_a, mig_b):
            assert b"20260925120000" in migration_log, migration_log[-3000:]
            assert b"Migration complete" in migration_log, migration_log[-3000:]

        # 3. 重连双方，核对原 UDT 通道身份、资产脚本、余额、承诺哈希及历史付款全部保留。
        node_a.connect_peer(node_b)
        for peer, other in ((node_a, node_b), (node_b, node_a)):
            self.wait_for_channel_state(
                peer.get_client(),
                other.get_pubkey(),
                "ChannelReady",
                timeout=120,
                channel_id=channel_id,
            )
        after_a = get_channel(node_a, channel_id)
        after_b = get_channel(node_b, channel_id)
        for before, after in ((snap_a, after_a), (snap_b, after_b)):
            for field in (
                "channel_id",
                "channel_outpoint",
                "funding_udt_type_script",
                "local_balance",
                "remote_balance",
                "latest_commitment_transaction_hash",
            ):
                assert after[field] == before[field], (
                    field,
                    before[field],
                    after[field],
                )
            assert int(after["offered_tlc_balance"], 16) == 0
            assert int(after["received_tlc_balance"], 16) == 0

        for payer, payee, payment_hash, preimage in history:
            payment = payer.get_client().get_payment({"payment_hash": payment_hash})
            assert payment["status"] == "Success", payment
            assert payment["payment_preimage"] == preimage, payment
            invoice = payee.get_client().get_invoice({"payment_hash": payment_hash})
            assert invoice["status"] == "Paid", invoice

        # 4. 在 CURRENT_DEV 上沿原 UDT 通道继续双向付款并核对净额。
        for payer, payee, amount in (
            (node_a, node_b, 2 * UDT_UNIT),
            (node_b, node_a, 1 * UDT_UNIT),
        ):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-18 udt post-upgrade",
                    "payment_preimage": preimage,
                    "hash_algorithm": "sha256",
                    "udt_type_script": udt_script,
                }
            )
            sent = payer.get_client().send_payment(
                {"invoice": invoice["invoice_address"], "max_parts": "0x1"}
            )
            assert sent["payment_hash"] == payment_hash
            self.wait_payment_state(payer, payment_hash, "Success", timeout=120)
            self.wait_invoice_state(payee, payment_hash, "Paid", timeout=120)
            payment = payer.get_client().get_payment({"payment_hash": payment_hash})
            assert payment["payment_preimage"] == preimage, payment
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

        # 5. 二次重启 node_a 时传入 n：若再次弹出迁移提示会直接退出，正常应无迁移且 UDT 资金不变。
        node_a.stop()
        log_path = Path(node_a.tmp_path) / "node.log"
        with log_path.open("rb") as log_file:
            log_file.seek(0, os.SEEK_END)
            start_with_confirm(node_a, confirm="n", fnn_log_level="info", timeout=90)
            second_boot_log = log_file.read().decode(errors="replace")

        assert "Database migration required" not in second_boot_log, second_boot_log[
            -3000:
        ]
        assert "Migrating" not in second_boot_log, second_boot_log[-3000:]
        node_a.connect_peer(node_b)
        wait_for_result(
            "二次重启后原 UDT 通道恢复 ChannelReady",
            lambda: get_channel(node_a, channel_id)["state"]["state_name"]
            == "ChannelReady",
            timeout=120,
        )
        restarted_a = get_channel(node_a, channel_id)
        assert restarted_a["channel_outpoint"] == snap_a["channel_outpoint"]
        assert restarted_a["funding_udt_type_script"] == udt_script
        assert int(restarted_a["local_balance"], 16) == expected_a
        assert int(restarted_a["remote_balance"], 16) == expected_b
        assert int(restarted_a["offered_tlc_balance"], 16) == 0
        assert int(restarted_a["received_tlc_balance"], 16) == 0
        for payer, _, payment_hash, preimage in history:
            payment = payer.get_client().get_payment({"payment_hash": payment_hash})
            assert (
                payment["status"] == "Success"
                and payment["payment_preimage"] == preimage
            )
