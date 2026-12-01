"""真实 v0.9.1 旧库两步升级：CURRENT_DEV 拒绝过旧库，v0.10.1 恢复兑付并结清后原目录升至 CURRENT_DEV（H32V2-05）。"""

import hashlib
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

from framework.config import DEFAULT_MIN_LEDGER_DEPOSIT_CKB
from framework.helper.channel_upgrade import channel_state, migrate_stopped_store
from framework.helper.fiber_ops import (
    assert_rejects_old_database,
    back_up_stopped_fibers,
    consistent_backup,
    get_channel,
    start_with_confirm,
    wait_for_result,
)
from framework.test_fiber import FiberConfigPath
from framework.util import ckb_hash
from test_cases.fiber.devnet.compatibility.contract_upgrade_support import (
    CKB,
    FUNDING_LOCK_ARGS_LENGTH,
    FUNDING_LOCK_CODE_HASH,
    ROOT,
    ContractUpgradeSupport,
    tlc_is_terminal,
)

HOLD_FINAL_EXPIRY_DELTA = 43_200_000
EXPIRY_MARGIN_MS = 4 * 3600 * 1000 * 2 // 3 + 60_000


def tree_hashes(directory):
    return {
        p.relative_to(directory): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in directory.rglob("*")
        if p.is_file()
    }


def validate_store_copy(version, checkpoint):
    """离线校验使用单独副本；校验命令本身不应触碰保留的 checkpoint。"""
    with TemporaryDirectory() as destination:
        root = Path(destination)
        shutil.copytree(checkpoint, root / "fiber/store")
        (root / "config.yml").write_text("fiber: {}\nservices: []\n")
        command = [
            str(ROOT / version.fiber_bin_path),
            "--check-validate",
            "-d",
            destination,
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, (command, result.stdout, result.stderr)


class TestFullHashOldData(ContractUpgradeSupport):
    fiber_version = FiberConfigPath.V091_DEV
    tmp_path_name = "tmp-h32-old-stores"
    ckb_rpc_port, ckb_p2p_port = 22414, 22415
    fiber1_rpc_port, fiber1_p2p_port = 22428, 22427
    fiber2_rpc_port, fiber2_p2p_port = 22429, 22430
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 2}
    shared_fiber1_extra_config = {"fiber_auto_accept_channel_ckb_funding_amount": 0}
    commitment_version = "legacy"
    rpc_modules = "channel,payment,graph,info,invoice,peer,pubsub,dev,watchtower,admin"

    @classmethod
    def setup_class(cls):
        for port in (22414, 22415, 22428, 22427, 22429, 22430):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        for name in ("contract/node", "fiber/node1", "fiber/node2"):
            path = ROOT / cls.tmp_path_name / name
            assert not path.exists(), f"测试目录已有数据：{path}"
        previous = os.environ.get("RPC_ENABLED_MODULES")
        os.environ["RPC_ENABLED_MODULES"] = cls.rpc_modules
        try:
            super().setup_class()
        finally:
            if previous is None:
                os.environ.pop("RPC_ENABLED_MODULES", None)
            else:
                os.environ["RPC_ENABLED_MODULES"] = previous
        cls.ckb = cls.node.getClient()
        cls.processes = cls.node_processes()

    # TEST-MAP: H32V2-05
    def test_real_old_stores_start_and_settle_original_legacy_channel(self):
        """
        1. v0.9.1 两端建立公开 Legacy CKB 通道并双向付款；另向发方提交一笔未接受的开通请求。
        2. 在请求仍可见、双方仍连接时取两端一致 checkpoint，旧版分别离线校验。
        3. 停双方；用 CURRENT_DEV 预检并启动旧库副本，验证均因年代过旧被拒且 RPC 未就绪。
        4. 用 v0.10.1 直接打开刚被拒的两个目录，校验新 checkpoint、原通道身份且待接受请求无额外出资。
        5. 沿原通道双向付款并留显式足量 final_expiry_delta 持单；收方强关后按 57/85 字节 Legacy 领款，无条件等双端清标 Closed。
        6. 两端原目录经预检升级到 CURRENT_DEV，验证旧通道与待开请求退出运行时、原历史付款保留且钱包不变，新开 V2 通道双向付款成功。
        """
        # 1. 拓扑：sender → receiver，公开、CKB，发方出资 1000 CKB，收方不另出资。
        sender, receiver = self.fibers
        self.assert_legacy_fiber_version()
        self.channel_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, other_config={"public": True}
        )
        opened = [self.channel(peer) for peer in self.fibers]
        assert all(not c["pending_tlcs"] for c in opened)
        raw_point = bytes.fromhex(opened[0]["channel_outpoint"][2:])
        assert len(raw_point) == 36 and raw_point[32:] == bytes(4)
        self.funding_tx = "0x" + raw_point[:32].hex()
        self.signed_hashes = [c["latest_commitment_transaction_hash"] for c in opened]
        for peer, row in zip(self.fibers, opened):
            point = bytes.fromhex(row["channel_outpoint"][2:])
            funding_output = self.ckb.get_transaction("0x" + point[:32].hex())[
                "transaction"
            ]["outputs"][int.from_bytes(point[32:], "little")]
            lock = funding_output["lock"]
            assert (lock["code_hash"], lock["hash_type"]) == (
                FUNDING_LOCK_CODE_HASH,
                "type",
            ), (peer.tmp_path, lock)
            assert (
                len(bytes.fromhex(lock["args"].removeprefix("0x")))
                == FUNDING_LOCK_ARGS_LENGTH
            ), lock
        self.principals = [
            int(c["local_balance"], 16) + DEFAULT_MIN_LEDGER_DEPOSIT_CKB for c in opened
        ]
        self.wallet_before = self.wallet_balances()
        code_tx = self.current_contract_code_tx()
        self.send_invoice_payment(sender, receiver, CKB, True)
        self.send_invoice_payment(receiver, sender, CKB // 2, True)
        old_channels = [self.channel(peer) for peer in self.fibers]
        assert all(
            all(tlc_is_terminal(t) for t in row["pending_tlcs"]) for row in old_channels
        )
        assert all(row["latest_commitment_transaction_hash"] for row in old_channels)
        self.node.stop_miner()
        height_before = self.ckb.get_tip_block_number()
        wallets_before = self.wallet_balances()
        pending_id = receiver.get_client().open_channel(
            {
                "pubkey": sender.get_pubkey(),
                "funding_amount": hex(100 * CKB),
                "public": True,
            }
        )["temporary_channel_id"]

        def unfunded_request():
            return next(
                (
                    row
                    for row in sender.get_client().list_channels(
                        {"only_pending": True}
                    )["channels"]
                    if row["channel_id"] == pending_id
                    and row["channel_outpoint"] is None
                ),
                None,
            )

        # 2. 不用停机后的冷拷贝代替在线 checkpoint：断连可能清除这个待接受请求。
        wait_for_result(
            "v0.9.1 的收方可见原待接受请求且没有 funding", unfunded_request, timeout=60
        )
        backups = {}
        for peer in self.fibers:
            checkpoint = Path(peer.tmp_path) / "h32-v091-checkpoint"
            shutil.copytree(consistent_backup(peer) / "db", checkpoint)
            backups[peer] = checkpoint, tree_hashes(checkpoint)
            validate_store_copy(FiberConfigPath.V091_DEV, checkpoint)
        assert unfunded_request(), "取两份 checkpoint 期间原待接受请求已消失"
        old_processes = self.processes

        # 3. 每个原目录只装入 checkpoint 一次；拒绝后不换目录、不再装入备份。
        for peer in self.fibers:
            peer.stop()
        for peer, (checkpoint, _) in backups.items():
            live_store = Path(peer.tmp_path) / "fiber/store"
            live_store.rename(live_store.with_name("store-after-stop"))
            shutil.copytree(checkpoint, live_store)
            peer.extra_env["RPC_ENABLED_MODULES"] = self.rpc_modules
            peer.fiber_config_enum = FiberConfigPath.CURRENT_DEV
            assert_rejects_old_database(
                peer, stored="20260618120000", minimum="20260925120000"
            )

        # 4. 仅切换可执行文件；v0.10.1 迁移刚被拒的库，再用该版本校验新 checkpoint。
        for peer in self.fibers:
            peer.fiber_config_enum = FiberConfigPath.V0101_DEV
            start_with_confirm(peer, fnn_log_level="info", timeout=90)
            info = peer.get_client().node_info()
            assert info["version"] == "0.10.1", info["version"]
            print(
                f"恢复原目录：port={peer.rpc_port} v{info['version']} ({info['commit_hash']})"
            )
            validate_store_copy(
                FiberConfigPath.V0101_DEV, consistent_backup(peer) / "db"
            )
        self.processes = self.node_processes()
        assert old_processes[0] == self.processes[0], "CKB 不应重启"
        assert all(a != b for a, b in zip(old_processes[1:], self.processes[1:]))
        sender.connect_peer(receiver)
        self.wait_for_channel_state(
            sender.get_client(),
            receiver.get_pubkey(),
            "ChannelReady",
            60,
            channel_id=self.channel_id,
        )
        self.wait_for_channel_state(
            receiver.get_client(),
            sender.get_pubkey(),
            "ChannelReady",
            60,
            channel_id=self.channel_id,
        )
        restored = [self.channel(peer) for peer in self.fibers]
        for peer, before, after in zip(self.fibers, old_channels, restored):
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
            rows = peer.get_client().list_channels({"include_closed": True})["channels"]
            assert [
                (c["channel_id"], c["channel_outpoint"])
                for c in rows
                if c["channel_outpoint"]
            ] == [(self.channel_id, before["channel_outpoint"])], rows
        assert self.wallet_balances() == wallets_before
        assert self.ckb.get_live_cell("0x0", self.funding_tx)["status"] == "live"
        pool = self.ckb.get_raw_tx_pool()
        transactions = [
            self.ckb.get_transaction(h)["transaction"]
            for h in (*pool["pending"], *pool["proposed"])
        ]
        for height in range(height_before + 1, self.ckb.get_tip_block_number() + 1):
            transactions.extend(
                self.ckb.get_block_by_number(hex(height))["transactions"]
            )
        assert not [
            tx["hash"]
            for tx in transactions
            if any(
                o["lock"]["code_hash"] == FUNDING_LOCK_CODE_HASH for o in tx["outputs"]
            )
        ], "未接受请求产生了额外 funding 交易"
        self.node.start_miner()

        # 5. 原付款通道仍双向可用；持单显式设足量 final_expiry_delta，原像仅在收方原承诺上链后交付。
        self.send_invoice_payment(sender, receiver, CKB, True)
        self.send_invoice_payment(receiver, sender, CKB, True)
        preimage = "0x" + secrets.token_hex(32)
        payment_hash = ckb_hash(preimage)
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(CKB),
                "currency": "Fibd",
                "expiry": hex(3600),
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
            }
        )
        sent = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
                "timeout": hex(600),
            }
        )
        assert sent["payment_hash"] == payment_hash
        self.wait_invoice_state(receiver, payment_hash, "Received")

        def both_committed():
            channels = [self.channel(peer) for peer in self.fibers]
            for row in channels:
                active = [t for t in row["pending_tlcs"] if not tlc_is_terminal(t)]
                if (
                    len(active) != 1
                    or active[0]["payment_hash"] != payment_hash
                    or "Committed" not in active[0]["status"].values()
                ):
                    return None
            return channels

        channels = wait_for_result(
            "原通道两端均已承诺同一持单", both_committed, timeout=60
        )
        now_ms = int(time.time() * 1000)
        for row in channels:
            active_tlc = next(
                t for t in row["pending_tlcs"] if t["payment_hash"] == payment_hash
            )
            assert (
                int(active_tlc["expiry"], 16) - now_ms - EXPIRY_MARGIN_MS >= 600_000
            ), active_tlc
        self.signed_hashes = [c["latest_commitment_transaction_hash"] for c in channels]
        self.principals = [
            int(c["local_balance"], 16) + DEFAULT_MIN_LEDGER_DEPOSIT_CKB
            for c in restored
        ]
        self.wallet_before = self.wallet_balances()
        commitment = self.force_close(receiver)
        assert len(bytes.fromhex(commitment["outputs"][0]["lock"]["args"][2:])) == 57
        self.ckb.generate_epochs("0x1")
        receiver.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        settled = self.wait_for_spend(commitment["hash"])
        # Legacy 结算 witness 按 85 字节 TLC 条目解析，同时核实原像、金额和收款方净增。
        self.assert_tlc_settlement(
            commitment, settled, code_tx, [(payment_hash, CKB)], preimage
        )
        self.principals[0] -= CKB
        self.principals[1] += CKB
        self.assert_settled(
            settled, code_tx, self.get_tx_message(commitment["hash"])["fee"]
        )
        # 标准配置下无条件等待原付款终态与双端清除 WAITING_ONCHAIN_SETTLEMENT，作为升级 CURRENT_DEV 硬前置。
        self.wait_payment_state(sender, payment_hash, "Success", timeout=660)
        assert (
            sender.get_client().get_payment({"payment_hash": payment_hash})[
                "payment_preimage"
            ]
            == preimage
        )
        self.wait_invoice_state(receiver, payment_hash, "Paid", timeout=120)
        for peer in self.fibers:
            channel_state(
                peer,
                self.channel_id,
                "Closed",
                absent=("WAITING_ONCHAIN_SETTLEMENT",),
                timeout=660,
            )
        for checkpoint, hashes in backups.values():
            assert tree_hashes(checkpoint) == hashes, "原始 v0.9.1 checkpoint 被改写"

        # 6. 双端原目录经预检升级至 CURRENT_DEV：旧通道与待开请求退出运行时、历史保留，新开 V2 双向付款。
        legacy_channel_id = self.channel_id
        legacy_outpoint = old_channels[0]["channel_outpoint"]
        wallets_after_close = self.wallet_balances()
        for peer in self.fibers:
            peer.stop()
        with TemporaryDirectory(prefix="h32v2-05-v0101-backup-") as backup_dir:
            back_up_stopped_fibers(self.fibers, backup_dir)
            for peer in self.fibers:
                mig_log = migrate_stopped_store(peer, FiberConfigPath.CURRENT_DEV)
                assert b"20260925120000" in mig_log, mig_log[-3000:]
                assert b"Migration complete" in mig_log, mig_log[-3000:]
        self.processes = self.node_processes()

        for peer in self.fibers:
            all_rows = peer.get_client().list_channels({"include_closed": True})[
                "channels"
            ]
            assert all(c["channel_id"] != legacy_channel_id for c in all_rows), all_rows
            pending_rows = peer.get_client().list_channels({"only_pending": True})[
                "channels"
            ]
            assert all(
                c["channel_id"] != pending_id for c in pending_rows
            ), pending_rows
        hist_payment = sender.get_client().get_payment({"payment_hash": payment_hash})
        assert hist_payment["status"] == "Success", hist_payment
        assert hist_payment["payment_preimage"] == preimage, hist_payment
        hist_invoice = receiver.get_client().get_invoice({"payment_hash": payment_hash})
        assert hist_invoice["status"] == "Paid", hist_invoice
        assert self.wallet_balances() == wallets_after_close

        sender.connect_peer(receiver)
        new_channel_id = self.open_channel(
            sender, receiver, 500 * CKB, 0, other_config={"public": True}
        )
        new_outpoint = get_channel(sender, new_channel_id)["channel_outpoint"]
        assert new_channel_id != legacy_channel_id
        assert new_outpoint != legacy_outpoint
        exp_sender = int(get_channel(sender, new_channel_id)["local_balance"], 16)
        exp_receiver = int(get_channel(receiver, new_channel_id)["local_balance"], 16)
        for payer, payee, amount in (
            (sender, receiver, 5 * CKB),
            (receiver, sender, 2 * CKB),
        ):
            new_preimage = "0x" + secrets.token_hex(32)
            new_hash = ckb_hash(new_preimage)
            new_inv = payee.get_client().new_invoice(
                {
                    "amount": hex(amount),
                    "currency": "Fibd",
                    "payment_preimage": new_preimage,
                    "hash_algorithm": "ckb_hash",
                }
            )
            new_sent = payer.get_client().send_payment(
                {"invoice": new_inv["invoice_address"], "max_parts": "0x1"}
            )
            assert new_sent["payment_hash"] == new_hash
            self.wait_payment_state(payer, new_hash, "Success", timeout=120)
            self.wait_invoice_state(payee, new_hash, "Paid", timeout=120)
            if payer is sender:
                exp_sender -= amount
                exp_receiver += amount
            else:
                exp_sender += amount
                exp_receiver -= amount
        for peer in (sender, receiver):
            self.wait_channel_tlcs_settled(peer, new_channel_id, timeout=120)
        assert (
            int(get_channel(sender, new_channel_id)["local_balance"], 16) == exp_sender
        )
        assert (
            int(get_channel(receiver, new_channel_id)["local_balance"], 16)
            == exp_receiver
        )
