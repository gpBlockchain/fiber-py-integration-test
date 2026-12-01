"""v0.10.1 合格 V2 原库在 CURRENT_DEV 迁移提示答 n 中止、同目录答 y 恢复并继续付款（V2UP-22）。"""

from tempfile import TemporaryDirectory

from framework.basic_fiber import check_port
from framework.helper.channel_upgrade import _preflight, migrate_stopped_store
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    calculate_payment_hash,
    get_channel,
)
from framework.test_fiber import FiberConfigPath

from ._helpers import MigrationFiberTest, start_blocking

CKB = 100_000_000


class TestUserCancelMigration(MigrationFiberTest):
    # TEST-MAP: V2UP-22
    def test_decline_migration_aborts_startup(self):
        """
        1. 两个 v0.10.1 节点建立公开 CKB V2 通道并完成真实付款，记录原通道与付款账本。
        2. 停机备份后对 node_a 用 CURRENT_DEV 预检通过，并在首次启动迁移提示答 n，验证明确因用户取消退出且 RPC 未就绪。
        3. 不恢复备份，直接在 node_a 同一目录回答 y 完成迁移，并同步升级对端 node_b。
        4. 重连后核对原通道身份、余额与历史付款未损坏，继续完成双向付款。
        """
        # 1. 拓扑：node_a --(1000 CKB, 公开 V2)--> node_b；双方先完成双向付款。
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
        expected_a = int(get_channel(node_a, channel_id)["local_balance"], 16)
        expected_b = int(get_channel(node_b, channel_id)["local_balance"], 16)

        history = []
        for payer, payee, amount in (
            (node_a, node_b, 8 * CKB),
            (node_b, node_a, 2 * CKB),
        ):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-22 pre-cancel payment",
                    "payment_preimage": preimage,
                    "hash_algorithm": "sha256",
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

        # 2. 停机备份；node_a 经 CURRENT_DEV 预检合格后，在确认提示答 n 应安全中止。
        node_a.stop()
        node_b.stop()
        with TemporaryDirectory(prefix="v2up-22-cancel-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            preflight = _preflight(node_a, FiberConfigPath.CURRENT_DEV)
            assert preflight.returncode == 0, preflight.stdout[-3000:]

            node_a.fiber_config_enum = FiberConfigPath.CURRENT_DEV
            exit_code, output = start_blocking(node_a, confirm="n", timeout=60)
            assert exit_code != 0, "用户拒绝迁移时 fnn 不得启动"
            assert (
                "migration cancelled by user" in output.lower()
                or "usercancelled" in output.lower()
            ), f"未观察到用户取消迁移诊断:\n{output[-2000:]}"
            assert not check_port(int(node_a.rpc_port)), "用户取消后 RPC 端口不应开放"

            # 3. 不恢复备份，直接在 node_a 同一目录回答 y 启动迁移，并同步升级 node_b。
            mig_a = migrate_stopped_store(node_a, FiberConfigPath.CURRENT_DEV)
            mig_b = migrate_stopped_store(node_b, FiberConfigPath.CURRENT_DEV)
        for migration_log in (mig_a, mig_b):
            assert b"20260925120000" in migration_log, migration_log[-3000:]
            assert b"Migration complete" in migration_log, migration_log[-3000:]

        # 4. 重连核对原通道身份、余额与旧付款不变，并完成新的双向付款。
        node_a.connect_peer(node_b)
        for peer, other in ((node_a, node_b), (node_b, node_a)):
            self.wait_for_channel_state(
                peer.get_client(),
                other.get_pubkey(),
                "ChannelReady",
                timeout=120,
                channel_id=channel_id,
            )
        for peer, before in ((node_a, snap_a), (node_b, snap_b)):
            after = get_channel(peer, channel_id)
            for field in (
                "channel_id",
                "channel_outpoint",
                "local_balance",
                "remote_balance",
                "latest_commitment_transaction_hash",
            ):
                assert after[field] == before[field], (
                    field,
                    before[field],
                    after[field],
                )
        for payer, payee, payment_hash, preimage in history:
            payment = payer.get_client().get_payment({"payment_hash": payment_hash})
            assert payment["status"] == "Success", payment
            assert payment["payment_preimage"] == preimage, payment
            invoice = payee.get_client().get_invoice({"payment_hash": payment_hash})
            assert invoice["status"] == "Paid", invoice

        for payer, payee, amount in (
            (node_a, node_b, 3 * CKB),
            (node_b, node_a, 1 * CKB),
        ):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-22 post-retry payment",
                    "payment_preimage": preimage,
                    "hash_algorithm": "sha256",
                }
            )
            sent = payer.get_client().send_payment(
                {"invoice": invoice["invoice_address"], "max_parts": "0x1"}
            )
            assert sent["payment_hash"] == payment_hash
            self.wait_payment_state(payer, payment_hash, "Success", timeout=120)
            self.wait_invoice_state(payee, payment_hash, "Paid", timeout=120)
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
