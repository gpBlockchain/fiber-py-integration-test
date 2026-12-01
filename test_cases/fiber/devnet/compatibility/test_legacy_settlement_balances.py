"""PR #1728：v0.10.1 V2 通道升级至 CURRENT_DEV 后，并发兑现/取消与强关链上到账一致。"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import secrets
import shutil
import socket
import subprocess
import time

from parameterized import parameterized

from framework.basic_fiber import FiberTest, COMMIT_LOCK_CODE_HASH
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.helper.channel_settlement import commitment_hash_without_deps
from framework.helper.channel_upgrade import (
    channel_state,
    migrate_stopped_store,
    mine_until,
    pool_spend,
    tx_status,
)
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    wait_for_result,
)
from framework.helper.settlement_witness import SettlementWitness
from framework.test_fiber import FiberConfigPath
from framework.util import ckb_hash, get_project_root
from test_cases.fiber.devnet.compatibility.contract_upgrade_support import (
    ContractUpgradeSupport,
)

ROOT = Path(get_project_root())
CKB = 100_000_000
HOLD_FINAL_EXPIRY_DELTA = 43_200_000


def asset_test_name(method, _index, param):
    """保留原有的四个 pytest node ID，仍可单跑任意资产/结果。"""
    return f"{method.__name__}_{param.args[0]}_after_upgrade"


class TestLegacySettlementBalances(FiberTest):
    fiber_version = FiberConfigPath.V0101_DEV
    tmp_path_name = "tmp-pr1728"
    ckb_rpc_port, ckb_p2p_port = 27214, 27215
    fiber1_rpc_port, fiber1_p2p_port = 27228, 27227
    fiber2_rpc_port, fiber2_p2p_port = 27229, 27230
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 2}
    check_onchain_settlement = (
        os.getenv("FIBER_ASSERT_LEGACY_SETTLEMENT", "false").lower() == "true"
    )

    @classmethod
    def setup_class(cls):
        for port in (
            cls.ckb_rpc_port,
            cls.ckb_p2p_port,
            cls.fiber1_rpc_port,
            cls.fiber1_p2p_port,
            cls.fiber2_rpc_port,
            cls.fiber2_p2p_port,
        ):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        assert not (ROOT / cls.tmp_path_name).exists(), "测试目录已存在，请保留并检查"
        for version in (cls.fiber_version, FiberConfigPath.CURRENT_DEV):
            output = subprocess.check_output(
                [ROOT / version.fiber_bin_path, "--version"], text=True
            ).strip()
            print(f"binary: {version.fiber_bin_path}: {output}")
        super().setup_class()

    def setup_method(self, method):
        super().setup_method(method)
        self.ckb = self.node.getClient()
        for fiber in self.fibers:
            fiber.get_client().try_count = 1
            fiber.get_client().timeout = 10

    def teardown_method(self, method):
        for fiber in self.fibers:
            fiber.stop()
            fiber.clean()

    @classmethod
    def teardown_class(cls):
        super().teardown_class()
        # Only this class owns the isolated directory and its stopped-store backups.
        shutil.rmtree(ROOT / cls.tmp_path_name, ignore_errors=True)

    # TEST-MAP: PR1728-01
    @parameterized.expand(["ckb", "udt"], name_func=asset_test_name)
    def test_fulfilled_legacy(self, asset):
        """
        1. 两个 v0.10.1 节点建立公开 CKB / UDT V2 通道，双向付款并记下实际资金。
        2. 双方停机备份，由 CURRENT_DEV 预检并原地迁移同一通道和签名历史。
        3. CURRENT_DEV 上三轮并发兑现四笔持单并穿插反向付款，核对发票 Paid、付款 Success、原像正确与账本一致，再发探针。
        4. A 强关，核对 58 字节 V2 原承诺上链并逐方按账本与实际链费完成链上兑付。
        """
        # 1. 拓扑：sender(v0.10.1) → receiver(v0.10.1)，公开 V2 直连，sender 出资 500 CKB 或等量 xUDT。
        sender, receiver = self.fibers
        for peer in (sender, receiver):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info
        self.udt = (
            self.get_account_udt_script(sender.account_private)
            if asset == "udt"
            else None
        )
        sender.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "public": True,
                "funding_amount": hex(
                    500 * CKB + (0 if self.udt else DEFAULT_MIN_DEPOSIT_CKB)
                ),
                "funding_udt_type_script": self.udt,
            }
        )
        self.channel_id = self.wait_for_new_channel_state(
            sender.get_client(),
            receiver.get_pubkey(),
            "ChannelReady",
            set(),
            timeout=120,
        )
        self._record_channel_funding()
        self._assert_success([self._invoice_payment(0, 100 * CKB)])
        self._assert_success([self._invoice_payment(1, CKB)])

        # 2. CURRENT_DEV 从双方原目录预检并原地迁移，核对身份、出资和最新承诺；原通道再付一笔探针。
        self._upgrade_original_channel()
        self._assert_success([self._invoice_payment(0, CKB)])

        # 3. CURRENT_DEV 上三轮并发兑现与反向付款；探针也计入独立账本。
        for round_index in range(3):
            started = time.monotonic()
            held = self._send_four_held_payments(round_index)
            with ThreadPoolExecutor(max_workers=6) as pool:
                settles = [
                    pool.submit(
                        self.fiber2.get_client().settle_invoice,
                        {"payment_hash": p[2], "payment_preimage": p[3]},
                    )
                    for p in held
                ]
                reverse = [
                    pool.submit(self._invoice_payment, 1, CKB + i + 1) for i in range(2)
                ]
                for future in settles:
                    future.result(timeout=10)
                normal = [future.result(timeout=10) for future in reverse]
            assert time.monotonic() - started < 30, "持单操作超出 30 秒窗口"
            self._assert_success(held + normal)
            print("round:", round_index + 1, "expected balances:", self.expected)
        self._assert_success([self._invoice_payment(0, CKB + 17)])

        # 4. 所有付款均已终结；A 强关，验证 58 字节 V2 原承诺上链并逐方完成链上兑付。
        channels = self._assert_balances()
        signed = channels[0]["latest_commitment_transaction_hash"]
        wallets = self._wallets()
        self.node.stop_miner()
        try:
            sender.get_client().shutdown_channel(
                {"channel_id": self.channel_id, "force": True}
            )
            commitment = self._confirm_original_commitment(signed)
        finally:
            self.node.start_miner()
        self._assert_payouts(commitment, wallets)

    # TEST-MAP: PR1728-02
    @parameterized.expand(["ckb", "udt"], name_func=asset_test_name)
    def test_cancelled_legacy(self, asset):
        """
        1. 两个 v0.10.1 节点建立公开 CKB / UDT V2 通道，双向付款并记下实际资金。
        2. 双方停机备份，由 CURRENT_DEV 预检并原地迁移同一通道和签名历史。
        3. CURRENT_DEV 上三轮并发取消四笔持单并穿插反向付款，核对 Cancelled/Failed/无原像与退款归发方，再发探针。
        4. A 强关，核对 58 字节 V2 原承诺上链并逐方按账本与实际链费完成链上兑付。
        """
        # 1. 拓扑：sender(v0.10.1) → receiver(v0.10.1)，公开 V2 直连，sender 出资 500 CKB 或等量 xUDT。
        sender, receiver = self.fibers
        for peer in (sender, receiver):
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"]), info
        self.udt = (
            self.get_account_udt_script(sender.account_private)
            if asset == "udt"
            else None
        )
        sender.get_client().open_channel(
            {
                "pubkey": receiver.get_pubkey(),
                "public": True,
                "funding_amount": hex(
                    500 * CKB + (0 if self.udt else DEFAULT_MIN_DEPOSIT_CKB)
                ),
                "funding_udt_type_script": self.udt,
            }
        )
        self.channel_id = self.wait_for_new_channel_state(
            sender.get_client(),
            receiver.get_pubkey(),
            "ChannelReady",
            set(),
            timeout=120,
        )
        self._record_channel_funding()
        self._assert_success([self._invoice_payment(0, 100 * CKB)])
        self._assert_success([self._invoice_payment(1, CKB)])

        # 2. CURRENT_DEV 从双方原目录预检并原地迁移，核对身份、出资和最新承诺；原通道再付一笔探针。
        self._upgrade_original_channel()
        self._assert_success([self._invoice_payment(0, CKB)])

        # 3. CURRENT_DEV 上三轮并发取消与反向付款；探针也计入独立账本。
        for round_index in range(3):
            started = time.monotonic()
            held = self._send_four_held_payments(round_index)
            with ThreadPoolExecutor(max_workers=6) as pool:
                cancels = [
                    pool.submit(
                        self.fiber2.get_client().cancel_invoice,
                        {"payment_hash": p[2]},
                    )
                    for p in held
                ]
                reverse = [
                    pool.submit(self._invoice_payment, 1, CKB + i + 1) for i in range(2)
                ]
                for future in cancels:
                    future.result(timeout=10)
                normal = [future.result(timeout=10) for future in reverse]
            assert time.monotonic() - started < 30, "取消操作超出 30 秒窗口"
            for _, _, payment_hash, _ in held:
                self.wait_invoice_state(
                    self.fiber2, payment_hash, "Cancelled", timeout=60
                )
                self.wait_payment_state(self.fiber1, payment_hash, "Failed", timeout=60)
                payment = self.fiber1.get_client().get_payment(
                    {"payment_hash": payment_hash}
                )
                assert payment.get("payment_preimage") is None, payment
                assert payment["failed_error"] == "InvoiceCancelled", payment
            # 取消金额对账本贡献为零；只计反向成功付款，余额必须精确恢复。
            self._assert_success(normal, cancelled={p[2] for p in held})
            print(
                "cancel round:",
                round_index + 1,
                "cancelled payments:",
                len(held),
                "refunded amount:",
                sum(p[1] for p in held),
                "expected balances:",
                self.expected,
            )
        self._assert_success([self._invoice_payment(0, CKB + 17)])

        # 4. 所有付款均已终结；A 强关，验证 58 字节 V2 原承诺上链并逐方完成链上兑付。
        channels = self._assert_balances()
        signed = channels[0]["latest_commitment_transaction_hash"]
        wallets = self._wallets()
        self.node.stop_miner()
        try:
            sender.get_client().shutdown_channel(
                {"channel_id": self.channel_id, "force": True}
            )
            commitment = self._confirm_original_commitment(signed)
        finally:
            self.node.start_miner()
        self._assert_payouts(commitment, wallets)

    def _channels(self):
        return [
            next(
                c
                for c in f.get_client().list_channels({"include_closed": True})[
                    "channels"
                ]
                if c["channel_id"] == self.channel_id
            )
            for f in self.fibers
        ]

    def _wait(self, description, observe, accepted, timeout=60):
        deadline = time.monotonic() + timeout
        while True:
            value = observe()
            if accepted(value):
                return value
            if time.monotonic() >= deadline:
                self.fail(f"{description}，等待 {timeout}s 超时：{value}")
            time.sleep(0.5)

    def _assert_balances(self, cancelled=()):
        channels = self._wait(
            "付款后通道余额收敛且在途金额清零",
            self._channels,
            lambda rows: all(
                int(c["local_balance"], 16) == self.expected[i]
                and int(c["remote_balance"], 16) == self.expected[1 - i]
                and int(c["offered_tlc_balance"], 16) == 0
                and int(c["received_tlc_balance"], 16) == 0
                # RPC 也列出已确认移除的失败记录；只接受本轮已核验取消的 hash。
                and all(
                    tlc["payment_hash"] in cancelled
                    and tlc["status"]
                    in (
                        {"Inbound": "RemoveAckConfirmed"},
                        {"Outbound": "RemoveAckConfirmed"},
                    )
                    for tlc in c["pending_tlcs"]
                )
                for i, c in enumerate(rows)
            ),
        )
        assert all(c["state"]["state_name"] == "ChannelReady" for c in channels)
        return channels

    def _invoice_payment(self, sender_index, amount, hold=False):
        sender, receiver = self.fibers[sender_index], self.fibers[1 - sender_index]
        preimage = "0x" + secrets.token_hex(32)
        payment_hash = "0x" + hashlib.sha256(bytes.fromhex(preimage[2:])).hexdigest()
        params = {
            "amount": hex(amount),
            "currency": "Fibd",
            "hash_algorithm": "sha256",
            "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
            "expiry": "0xe10",
            "payment_hash" if hold else "payment_preimage": (
                payment_hash if hold else preimage
            ),
        }
        if self.udt:
            params["udt_type_script"] = self.udt
        invoice = receiver.get_client().new_invoice(params)
        result = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": "0x1",
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert result["payment_hash"] == payment_hash
        return sender_index, amount, payment_hash, preimage

    def _assert_success(self, payments, cancelled=()):
        for sender_index, amount, payment_hash, preimage in payments:
            sender, receiver = self.fibers[sender_index], self.fibers[1 - sender_index]
            self.wait_payment_state(sender, payment_hash, "Success", timeout=60)
            self.wait_invoice_state(receiver, payment_hash, "Paid", timeout=60)
            actual = sender.get_client().get_payment({"payment_hash": payment_hash})
            assert actual["payment_preimage"] == preimage, actual
            self.expected[sender_index] -= amount
            self.expected[1 - sender_index] += amount
        self._assert_balances(cancelled=cancelled)

    def _record_channel_funding(self):
        self.locks = [self.get_account_script(f.account_private) for f in self.fibers]
        code = ContractUpgradeSupport.contract_code_cell(self)
        self.contract_point = code["out_point"]
        print(
            "commitment code:",
            self.contract_point,
            "data_hash:",
            ckb_hash(code["output_data"]),
        )
        self._wait(
            "双方旧通道 Ready",
            self._channels,
            lambda rows: all(c["state"]["state_name"] == "ChannelReady" for c in rows),
            120,
        )
        self.expected = [int(c["local_balance"], 16) for c in self._channels()]
        old = self._assert_balances()
        raw_point = bytes.fromhex(old[0]["channel_outpoint"][2:])
        self.funding_point = {
            "tx_hash": "0x" + raw_point[:32].hex(),
            "index": hex(int.from_bytes(raw_point[32:], "little")),
        }
        assert self.funding_point["index"] == "0x0"
        self.funding = self.ckb.get_transaction(self.funding_point["tx_hash"])[
            "transaction"
        ]
        assert old[0]["channel_outpoint"] == old[1]["channel_outpoint"]
        assert all(c["funding_udt_type_script"] == self.udt for c in old)

    def _upgrade_original_channel(self):
        before = self._assert_balances()
        for peer in self.fibers:
            peer.stop()
        with TemporaryDirectory(prefix="pr1728-before-upgrade-") as backup:
            back_up_stopped_fibers(self.fibers, backup)
            for peer in self.fibers:
                mig_log = migrate_stopped_store(peer, FiberConfigPath.CURRENT_DEV)
                assert b"20260925120000" in mig_log, mig_log[-3000:]
                assert b"Migration complete" in mig_log, mig_log[-3000:]
        self.fiber1.connect_peer(self.fiber2)
        self._wait(
            "升级后原通道 Ready",
            self._channels,
            lambda rows: all(c["state"]["state_name"] == "ChannelReady" for c in rows),
            120,
        )
        after = self._assert_balances()
        for old, new in zip(before, after):
            for key in (
                "channel_id",
                "channel_outpoint",
                "local_balance",
                "remote_balance",
                "latest_commitment_transaction_hash",
            ):
                assert old[key] == new[key], (key, old[key], new[key])

    def _send_four_held_payments(self, round_index):
        held = [
            self._invoice_payment(0, (i + 1) * CKB + round_index + 1, hold=True)
            for i in range(4)
        ]
        for _, _, payment_hash, _ in held:
            self.wait_invoice_state(self.fiber2, payment_hash, "Received", timeout=20)
            self.wait_payment_state(self.fiber1, payment_hash, "Inflight", timeout=20)
        return held

    def _wallets(self):
        capacities = [
            int(
                self.ckb.get_cells_capacity(
                    {
                        "script": lock,
                        "script_type": "lock",
                        "script_search_mode": "exact",
                    }
                )["capacity"],
                16,
            )
            for lock in self.locks
        ]
        tokens = (
            [
                self.udtContract.balance(
                    self.ckb, self.account1["lock_arg"], lock["args"]
                )
                for lock in self.locks
            ]
            if self.udt
            else [0, 0]
        )
        return capacities, tokens

    def _spend(self, previous):
        def observe():
            tx_hash, _ = self.get_ln_cell_death_hash(previous["hash"])
            result = self.ckb.get_transaction(tx_hash) if tx_hash else None
            return (
                result["transaction"]
                if result and result["tx_status"]["status"] == "committed"
                else None
            )

        tx = self._wait(
            "链上 cell 消费确认", observe, lambda value: value is not None, 150
        )
        assert tx["inputs"][0]["previous_output"] == {
            "tx_hash": previous["hash"],
            "index": "0x0",
        }
        return tx

    def _confirm_original_commitment(self, signed):
        tx_hash = wait_for_result(
            "原 funding 强关进池", lambda: pool_spend(self.ckb, self.funding_point), 120
        )
        mine_until(
            self.ckb,
            "原承诺已上链",
            lambda: tx_status(self.ckb, tx_hash) == "committed",
        )
        for _ in range(4):  # 只补确认块；不推进到相对锁成熟。
            self.ckb.generate_block()
        channel_state(
            self.fiber1,
            self.channel_id,
            "Closed",
            required=("UNCOOPERATIVE_LOCAL", "WAITING_ONCHAIN_SETTLEMENT"),
        )
        commitment = self._spend(self.funding)
        assert commitment["hash"] == tx_hash
        packed = self.ckb.get_transaction(tx_hash, "0x0")["transaction"]
        assert signed and commitment_hash_without_deps(packed) == signed
        lock_args = bytes.fromhex(commitment["outputs"][0]["lock"]["args"][2:])
        assert len(lock_args) == 58 and lock_args[-1] == 0x01, lock_args.hex()
        assert self.ckb.get_live_cell("0x0", tx_hash)["status"] == "live"
        return commitment

    def _assert_payouts(self, commitment, wallets):
        wallets_before, tokens_before = wallets
        commitment_fee = self.get_tx_message(commitment["hash"])["fee"]
        assert 0 < commitment_fee < 10_000
        funding_capacity = int(self.funding["outputs"][0]["capacity"], 16)
        expected_capacity = [0, 0]
        principals = [amount + DEFAULT_MIN_DEPOSIT_CKB for amount in self.expected]
        if not self.udt:
            assert sum(principals) == funding_capacity
        seen = set()
        tx = commitment
        for step in range(2):
            self.ckb.generate_epochs("0x2")
            settled = self._spend(tx)
            assert {"out_point": self.contract_point, "dep_type": "code"} in settled[
                "cell_deps"
            ]
            witness = SettlementWitness.from_hex(settled["witnesses"][0], version="v1")
            assert not witness.tlcs and len(witness.unlocks) == 1
            owner = {0xFE: 0, 0xFF: 1}[witness.unlocks[0].unlock_type]
            assert owner not in seen
            seen.add(owner)
            if step == 0:
                expected_witness = self.expected if self.udt else principals
                assert [witness.remote_amount, witness.local_amount] == expected_witness
            inputs = [
                self.ckb.get_transaction(item["previous_output"]["tx_hash"])[
                    "transaction"
                ]["outputs"][int(item["previous_output"]["index"], 16)]
                for item in settled["inputs"]
            ]
            assert len(inputs) > 1 and all(
                c["lock"] == self.locks[owner] for c in inputs[1:]
            )
            fee = sum(int(c["capacity"], 16) for c in inputs) - sum(
                int(c["capacity"], 16) for c in settled["outputs"]
            )
            assert 0 < fee < 10_000
            locked = [
                c
                for c in settled["outputs"]
                if c["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            ]
            assert len(locked) == 1 - step
            if self.udt:
                # V2 58 字节锁参数占用容量按链上脚本字节数独立计算。
                occupied = (
                    8
                    + 32
                    + 1
                    + 58
                    + 32
                    + 1
                    + len(bytes.fromhex(self.udt["args"][2:]))
                    + 16
                ) * CKB
                released = (
                    funding_capacity - commitment_fee - occupied
                    if step == 0
                    else occupied
                )
                if step == 0:
                    assert int(locked[0]["capacity"], 16) == occupied
            else:
                released = principals[owner] - (commitment_fee if step == 1 else 0)
            expected_capacity[owner] = released - fee
            net = [
                sum(
                    int(c["capacity"], 16)
                    for c in settled["outputs"]
                    if c["lock"] == lock
                )
                - sum(int(c["capacity"], 16) for c in inputs[1:] if c["lock"] == lock)
                for lock in self.locks
            ]
            assert net[owner] == released - fee and net[1 - owner] == 0, (
                net,
                released,
                fee,
            )
            assert all(
                c["lock"] in self.locks or c in locked for c in settled["outputs"]
            )
            print(
                "settlement:",
                settled["hash"],
                "owner:",
                owner,
                "fee:",
                fee,
                "net capacity:",
                net,
            )
            tx = settled
        assert seen == {0, 1}
        self._wait(
            "钱包最终到账",
            self._wallets,
            lambda value: [a - b for a, b in zip(value[0], wallets_before)]
            == expected_capacity
            and (
                not self.udt
                or [a - b for a, b in zip(value[1], tokens_before)] == self.expected
            ),
        )
        channels = self._channels()
        if self.check_onchain_settlement:
            channels = self._wait(
                "双方通道最终关闭",
                self._channels,
                lambda rows: all(
                    c["state"]["state_name"] == "Closed"
                    and "WAITING_ONCHAIN_SETTLEMENT"
                    not in c["state"].get("state_flags", "")
                    for c in rows
                ),
                660,
            )
        assert all(not c["pending_tlcs"] for c in channels)
