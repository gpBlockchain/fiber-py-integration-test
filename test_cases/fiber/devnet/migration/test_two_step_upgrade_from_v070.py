"""两步升级：v0.9.1 原库被拒后经 v0.10.1 合作结清，再原地升至 CURRENT_DEV 新开 V2（V2UP-21）。"""

from tempfile import TemporaryDirectory

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.config import DEFAULT_MIN_LEDGER_DEPOSIT_CKB
from framework.helper.channel_settlement import (
    ChannelSettlement,
    unpack_channel_outpoint,
)
from framework.helper.channel_upgrade import channel_state, migrate_stopped_store
from framework.helper.fiber_ops import (
    assert_rejects_old_database,
    back_up_stopped_fibers,
    calculate_payment_hash,
    get_channel,
    start_with_confirm,
    wait_for_result,
)
from framework.test_fiber import FiberConfigPath

from ._helpers import MigrationFiberTest

CKB = 100_000_000


class TestTwoStepUpgradeFromV070(MigrationFiberTest):
    # TEST-MAP: V2UP-21
    def test_v070_then_v081_migrate_then_current_autostart(self):
        """
        1. 两个 v0.9.1 节点建立公开 Legacy CKB 通道并完成多轮双向付款，记录原通道与账本。
        2. 停机备份后直接用 CURRENT_DEV 预检与启动原目录，验证两端均因库年代过旧被拒。
        3. 用 v0.10.1 打开刚被拒的同一目录恢复原通道、双向付款并合作关闭，核对链上净到账与双端 Closed。
        4. 两端原目录升级到 CURRENT_DEV，验证旧 Legacy 归档退出运行时、历史付款/发票保留，新开 V2 双向付款成功。
        """
        # 1. 拓扑：node_a --(1000 CKB, 公开 Legacy)--> node_b；v0.9.1 先做 10 轮共 20 笔双向付款。
        node_a = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V091_DEV
        )
        node_b = self.start_new_fiber(
            self.generate_account(10000), fiber_version=FiberConfigPath.V091_DEV
        )
        legacy_channel_id = self.open_channel(
            node_a, node_b, 1000 * CKB, 0, other_config={"public": True}
        )
        expected_a = int(get_channel(node_a, legacy_channel_id)["local_balance"], 16)
        expected_b = int(get_channel(node_b, legacy_channel_id)["local_balance"], 16)
        legacy_outpoint = get_channel(node_a, legacy_channel_id)["channel_outpoint"]

        v091_history = []
        for round_idx in range(10):
            for payer, payee, amount in (
                (node_a, node_b, 1000 + round_idx),
                (node_b, node_a, 500 + round_idx),
            ):
                preimage = self.generate_random_preimage()
                payment_hash = calculate_payment_hash(preimage, "sha256")
                invoice = payee.get_client().new_invoice(
                    {
                        "amount": hex(amount),
                        "currency": "Fibd",
                        "description": f"v2up-21 v091 round {round_idx}",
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
                v091_history.append((payer, payee, payment_hash, preimage))
                if payer is node_a:
                    expected_a -= amount
                    expected_b += amount
                else:
                    expected_a += amount
                    expected_b -= amount

        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, legacy_channel_id, timeout=120)
        snap_a = get_channel(node_a, legacy_channel_id)
        snap_b = get_channel(node_b, legacy_channel_id)
        assert int(snap_a["local_balance"], 16) == expected_a
        assert int(snap_b["local_balance"], 16) == expected_b

        # 2. 停机备份原目录，验证原始 v0.9.1 库直升 CURRENT_DEV 在预检和启动阶段均因年代过旧被拒。
        node_a.stop()
        node_b.stop()
        with TemporaryDirectory(prefix="v2up-21-v091-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            for peer in (node_a, node_b):
                peer.fiber_config_enum = FiberConfigPath.CURRENT_DEV
                assert_rejects_old_database(
                    peer, stored="20260618120000", minimum="20260925120000"
                )

        # 3. 用 v0.10.1 打开刚被拒的同一目录，核对原通道、双向付款并合作关闭，核对链上到账与双端 Closed。
        for peer in (node_a, node_b):
            peer.fiber_config_enum = FiberConfigPath.V0101_DEV
            start_with_confirm(peer, fnn_log_level="info", timeout=90)
            assert peer.get_client().node_info()["version"] == "0.10.1"
        node_a.connect_peer(node_b)
        for peer, other in ((node_a, node_b), (node_b, node_a)):
            self.wait_for_channel_state(
                peer.get_client(),
                other.get_pubkey(),
                "ChannelReady",
                timeout=120,
                channel_id=legacy_channel_id,
            )
        for peer, before in ((node_a, snap_a), (node_b, snap_b)):
            restored = get_channel(peer, legacy_channel_id)
            for field in (
                "channel_id",
                "channel_outpoint",
                "local_balance",
                "remote_balance",
                "latest_commitment_transaction_hash",
            ):
                assert restored[field] == before[field], (
                    field,
                    before[field],
                    restored[field],
                )

        v0101_history = []
        for payer, payee, amount in (
            (node_a, node_b, 2 * CKB),
            (node_b, node_a, 1 * CKB),
        ):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-21 v0101 bridge payment",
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
            v0101_history.append((payer, payee, payment_hash, preimage))
            if payer is node_a:
                expected_a -= amount
                expected_b += amount
            else:
                expected_a += amount
                expected_b -= amount

        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, legacy_channel_id, timeout=120)
        assert (
            int(get_channel(node_a, legacy_channel_id)["local_balance"], 16)
            == expected_a
        )
        assert (
            int(get_channel(node_b, legacy_channel_id)["local_balance"], 16)
            == expected_b
        )

        ckb = self.node.getClient()
        settlement = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
        locks = [
            self.get_account_script(node_a.account_private),
            self.get_account_script(node_b.account_private),
        ]

        def wallet_balances():
            return [
                int(
                    ckb.get_cells_capacity(
                        {
                            "script": lock,
                            "script_type": "lock",
                            "script_search_mode": "exact",
                        }
                    )["capacity"],
                    16,
                )
                for lock in locks
            ]

        funding_point = unpack_channel_outpoint(legacy_outpoint)
        assert (
            ckb.get_live_cell(funding_point["index"], funding_point["tx_hash"])[
                "status"
            ]
            == "live"
        )
        funding_block = ckb.get_transaction(funding_point["tx_hash"])["tx_status"][
            "block_hash"
        ]
        funding_height = int(ckb.get_block(funding_block)["header"]["number"], 16)
        wait_for_result(
            "钱包索引已计入原 funding",
            lambda: int(ckb.get_indexer_tip()["block_number"], 16) >= funding_height,
            180,
        )
        assert settlement.find_spending_transaction(funding_point) is None
        wallets_before_close = wallet_balances()

        node_a.get_client().shutdown_channel(
            {"channel_id": legacy_channel_id, "force": False, "fee_rate": hex(1000)}
        )
        close_tx = wait_for_result(
            "原 funding 的合作关闭已确认",
            lambda: settlement.find_spending_transaction(funding_point),
            180,
        )
        assert {locks.index(o["lock"]) for o in close_tx["outputs"]} == {0, 1}
        assert len(close_tx["inputs"]) == 1
        net, fee = settlement.net_amounts(close_tx, funding_point, locks)
        gross = [
            expected_a + DEFAULT_MIN_LEDGER_DEPOSIT_CKB,
            expected_b + DEFAULT_MIN_LEDGER_DEPOSIT_CKB,
        ]
        assert sum(gross) == int(settlement.get_output(funding_point)["capacity"], 16)
        gross[0] -= fee
        assert 0 < fee < CKB // 100 and net == gross, (
            close_tx["hash"],
            net,
            gross,
            fee,
        )
        wait_for_result(
            "原合作关闭双方的实际钱包净增",
            lambda: wallet_balances()
            == [v + n for v, n in zip(wallets_before_close, gross)],
            180,
        )
        for peer in (node_a, node_b):
            channel_state(
                peer,
                legacy_channel_id,
                "Closed",
                required=("COOPERATIVE",),
                absent=("WAITING_ONCHAIN_SETTLEMENT",),
                timeout=120,
            )
        wallets_after_close = wallet_balances()

        # 4. 两端原目录升级到 CURRENT_DEV：核对旧 Legacy 归档、原历史保留，再新开 V2 双向付款。
        node_a.stop()
        node_b.stop()
        with TemporaryDirectory(prefix="v2up-21-v0101-backup-") as backup_dir:
            back_up_stopped_fibers((node_a, node_b), backup_dir)
            for peer in (node_a, node_b):
                mig_log = migrate_stopped_store(peer, FiberConfigPath.CURRENT_DEV)
                assert b"20260925120000" in mig_log, mig_log[-3000:]
                assert b"Migration complete" in mig_log, mig_log[-3000:]

        for peer in (node_a, node_b):
            all_channels = peer.get_client().list_channels({"include_closed": True})[
                "channels"
            ]
            assert all(
                c["channel_id"] != legacy_channel_id for c in all_channels
            ), all_channels
        assert wallet_balances() == wallets_after_close

        for payer, payee, payment_hash, preimage in (
            v091_history[0],
            v091_history[-1],
            *v0101_history,
        ):
            payment = payer.get_client().get_payment({"payment_hash": payment_hash})
            assert payment["status"] == "Success", payment
            assert payment.get("payment_preimage") == preimage, payment
            invoice = payee.get_client().get_invoice({"payment_hash": payment_hash})
            assert invoice["status"] == "Paid", invoice

        node_a.connect_peer(node_b)
        new_channel_id = self.open_channel(
            node_a, node_b, 500 * CKB, 0, other_config={"public": True}
        )
        new_outpoint = get_channel(node_a, new_channel_id)["channel_outpoint"]
        assert new_channel_id != legacy_channel_id
        assert new_outpoint != legacy_outpoint

        new_expected_a = int(get_channel(node_a, new_channel_id)["local_balance"], 16)
        new_expected_b = int(get_channel(node_b, new_channel_id)["local_balance"], 16)
        for payer, payee, amount in (
            (node_a, node_b, 5 * CKB),
            (node_b, node_a, 2 * CKB),
        ):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            invoice = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "description": "v2up-21 new v2 channel payment",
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
                new_expected_a -= amount
                new_expected_b += amount
            else:
                new_expected_a += amount
                new_expected_b -= amount

        for peer in (node_a, node_b):
            self.wait_channel_tlcs_settled(peer, new_channel_id, timeout=120)
        assert (
            int(get_channel(node_a, new_channel_id)["local_balance"], 16)
            == new_expected_a
        )
        assert (
            int(get_channel(node_b, new_channel_id)["local_balance"], 16)
            == new_expected_b
        )
