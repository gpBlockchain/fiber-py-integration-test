"""
链上承诺结算转换校验与消费血缘追踪长期回归测试。

来源：nervosnetwork/fiber#1852（fix(watchtower,network): verify settlement
transitions and spend lineage）。覆盖第三方同前缀垃圾 cell 与精确锁输出诱饵、
单边 UDT 零余额合法 0-UDT 后续单元格重启恢复、惩罚撤销叠加前缀垃圾 cell、
多跳部分结算中途重启，以及纯 Python 构造的合法链上对抗终态交易（非零输入索引、
伪造同前缀 output[0]、同笔原像揭露保留）。关于 nervosnetwork/fiber#1941
扣费 0-UDT HTLC 后续单元格回归，见同目录 test_udt_zero_successor_settlement.py
（nervosnetwork/fiber-py-integration-test#195）。
"""

from decimal import Decimal
import shutil
import tempfile
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest, XUDT_TX_HASH
from framework.helper.fiber_ops import get_channel
from framework.helper.commitment_settlement_tx import (
    WatchtowerRpcRecorder,
    advance_settlement_witness_body,
    blake160,
    build_signed_settlement_tx,
    encode_settlement_body,
    pubkey_from_privkey,
    resolve_settlement_cell_deps,
)
from framework.test_fiber import Fiber
from framework.util import ckb_hash, to_big_uint128_le_compatible

CKB = 100_000_000
SPAM_CELL_CAPACITY = 160 * CKB
CRAFTED_TX_FEE = 100_000
SHORT_FINAL_EXPIRY_DELTA_MS = 9_600_000
# release fnn 中 CHECK_CHANNELS_SHUTDOWN_INTERVAL 硬编码为 300s，启动不立即触发：
# 强关发起方（UNCOOPERATIVE_LOCAL）首轮 ~300s 收口；对端（UNCOOPERATIVE_REMOTE）首轮入闭、次轮 ~600s 收口。
LOCAL_SETTLEMENT_CLOSE_TIMEOUT = 420
REMOTE_SETTLEMENT_CLOSE_TIMEOUT = 720


def _channel_state(fiber: Fiber, channel_id: str):
    """查询指定通道的 (state_name, state_flags_set, shutdown_transaction_hash)。"""
    ch = get_channel(fiber, channel_id)
    state = ch["state"]
    flags = {f.strip() for f in state.get("state_flags", "").split("|") if f.strip()}
    return state["state_name"], flags, ch.get("shutdown_transaction_hash")


def _is_closed_without_waiting(fiber: Fiber, channel_id: str) -> bool:
    name, flags, _ = _channel_state(fiber, channel_id)
    return name == "Closed" and "WAITING_ONCHAIN_SETTLEMENT" not in flags


def _wait_until(desc: str, predicate, *, timeout: float = 120.0, interval: float = 1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    raise TimeoutError(f"Timeout ({timeout}s) waiting for: {desc}")


class TestSettlementLineage(FiberTest):
    # 使用独立端口段并按方法单调递增端口，避免 tentacle 0.7.8 在 Linux 下 TIME_WAIT 冲突。
    ckb_rpc_port = 8164
    ckb_p2p_port = 8175
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 3}
    _port_offset = 0

    def setup_method(self, method):
        type(self)._port_offset += 30
        offset = type(self)._port_offset
        self.fiber1_rpc_port = 8900 + offset
        self.fiber1_p2p_port = 8901 + offset
        self.fiber2_rpc_port = 8902 + offset
        self.fiber2_p2p_port = 8903 + offset
        self.extra_fiber_rpc_port = 8904 + offset
        self.extra_fiber_p2p_port = 8914 + offset
        super().setup_method(method)

    def _force_close_and_wait_commit(self, node: Fiber, channel_id: str) -> str:
        node.get_client().shutdown_channel({"channel_id": channel_id, "force": True})
        commit_tx_hash = _wait_until(
            f"shutdown_transaction_hash for {channel_id}",
            lambda: _channel_state(node, channel_id)[2],
            timeout=60,
            interval=0.5,
        )
        resp = self.Miner.miner_until_tx_committed(self.node, commit_tx_hash, True)
        commit_block = int(resp["tx_status"]["block_number"], 16)
        _wait_until(
            f"4 confirmations for {commit_tx_hash}",
            lambda: self.node.getClient().get_tip_block_number() >= commit_block + 4,
            timeout=60,
            interval=0.5,
        )
        return commit_tx_hash

    def _udt_node_config(self) -> dict:
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        return {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
            "fiber_watchtower_check_interval_seconds": 3,
        }

    def _start_node(
        self,
        private_key: str,
        rel_dir: str,
        rpc_port: int,
        p2p_port: int,
        extra_config: dict | None = None,
    ) -> Fiber:
        node = Fiber.init_by_port(
            self.fiber_version,
            private_key,
            rel_dir,
            str(rpc_port),
            str(p2p_port),
        )
        self.fibers.append(node)
        cfg = self._udt_node_config()
        if extra_config:
            cfg.update(extra_config)
        node.prepare(update_config=cfg)
        node.start(fnn_log_level=self.fnn_log_level, timeout=90)
        return node

    def _spawn_extra_node(
        self, private_key: str, name: str, extra_config: dict | None = None
    ) -> Fiber:
        idx = len(self.new_fibers)
        node = self._start_node(
            private_key,
            f"fiber/{name}",
            self.extra_fiber_rpc_port + idx,
            self.extra_fiber_p2p_port + idx,
            extra_config=extra_config,
        )
        self.new_fibers.append(node)
        return node

    def _mine_pool_txs(
        self, expected_count: int = 1, timeout: float = 45.0
    ) -> list[str]:
        committed = []
        deadline = time.monotonic() + timeout
        ckb = self.node.getClient()
        while len(committed) < expected_count and time.monotonic() < deadline:
            pool = ckb.get_raw_tx_pool(True)
            hashes = list(pool["pending"].keys()) + list(pool["proposed"].keys())
            if hashes:
                for tx_hash in hashes:
                    self.Miner.miner_until_tx_committed(self.node, tx_hash)
                    if tx_hash not in committed:
                        committed.append(tx_hash)
            else:
                time.sleep(0.5)
        return committed

    def _find_commitment_output(self, tx_hash: str):
        resp = self.node.getClient().get_transaction(tx_hash)
        tx = resp["transaction"]
        block_number = int(resp["tx_status"]["block_number"], 16)
        for idx, out in enumerate(tx["outputs"]):
            if out["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH:
                return idx, out, tx["outputs_data"][idx], block_number
        raise AssertionError(f"no commitment output found in {tx_hash}")

    def _find_exact_spend_tx(self, outpoint: dict):
        ckb = self.node.getClient()
        parent = ckb.get_transaction(outpoint["tx_hash"])
        lock = parent["transaction"]["outputs"][int(outpoint["index"], 16)]["lock"]
        created_block = int(parent["tx_status"]["block_number"], 16)
        page = ckb.get_transactions(
            {
                "script": lock,
                "script_type": "lock",
                "script_search_mode": "exact",
                "filter": {
                    "block_range": [hex(created_block), hex(0x7FFFFFFFFFFFFFFF)],
                },
                "group_by_transaction": True,
            },
            "asc",
            "0x64",
            None,
        )
        for obj in page["objects"]:
            if any(cell[0] == "input" for cell in obj.get("cells", [])):
                cand = ckb.get_transaction(obj["tx_hash"])
                if cand["tx_status"]["status"] == "committed":
                    for inp in cand["transaction"]["inputs"]:
                        if inp["previous_output"] == outpoint:
                            return cand["transaction"], page
        return None, page

    def _send_ckb_outputs(self, private_key: str, outputs: list[dict]) -> str:
        account = self.Ckb_cli.util_key_info_by_private_key(private_key)
        address = account["address"]["testnet"]
        live_cells = self.Ckb_cli.wallet_get_live_cells(
            address, api_url=self.node.rpcUrl
        )["live_cells"]
        required = sum(int(o["capacity"], 16) for o in outputs)
        in_cap = 0
        inputs = []
        for cell in live_cells:
            inputs.append({"tx_hash": cell["tx_hash"], "index": cell["output_index"]})
            in_cap += int(Decimal(cell["capacity"].replace("(CKB)", "").strip()) * CKB)
            if in_cap >= required + CRAFTED_TX_FEE:
                break
        assert in_cap >= required + CRAFTED_TX_FEE, (in_cap, required)
        out_list = list(outputs)
        change = in_cap - required - CRAFTED_TX_FEE
        if change >= 61 * CKB:
            out_list.append(
                {"capacity": hex(change), "lock": self.get_account_script(private_key)}
            )
        with tempfile.NamedTemporaryFile(suffix=".json") as tf:
            self.Ckb_cli.tx_init(tf.name, self.node.rpcUrl)
            for inp in inputs:
                self.Ckb_cli.tx_add_input(
                    inp["tx_hash"], inp["index"], tf.name, self.node.rpcUrl
                )
            for out in out_list:
                self.Ckb_cli.tx_add_output(out, "0x", tf.name)
            sigs = self.Ckb_cli.tx_sign_inputs(private_key, tf.name, self.node.rpcUrl)
            for sig in sigs:
                self.Ckb_cli.tx_add_signature(
                    sig["lock-arg"], sig["signature"], tf.name, self.node.rpcUrl
                )
            tx_hash = self.Ckb_cli.tx_send(tf.name, self.node.rpcUrl).strip()
        self.Miner.miner_until_tx_committed(self.node, tx_hash, True)
        return tx_hash

    def _pick_plain_ckb_cell(
        self, private_key: str, min_capacity: int
    ) -> tuple[dict, int]:
        """从非矿工账户钱包中挑选一枚纯 CKB live cell 供手动构造交易作手续费输入。"""
        lock = self.get_account_script(private_key)
        cells = self.node.getClient().get_cells(
            {
                "script": lock,
                "script_type": "lock",
                "script_search_mode": "exact",
                "filter": {
                    "output_data_len_range": ["0x0", "0x1"],
                },
            },
            "asc",
            "0x64",
            None,
        )["objects"]
        for cell in cells:
            if cell["output"]["type"] is not None:
                continue
            cap = int(cell["output"]["capacity"], 16)
            if cap >= min_capacity:
                return cell["out_point"], cap
        raise AssertionError(
            f"no plain CKB cell >= {min_capacity} found for lock {lock}"
        )

    def _tx_fee(self, tx: dict) -> int:
        ckb = self.node.getClient()
        in_sum = sum(
            int(
                ckb.get_transaction(inp["previous_output"]["tx_hash"])["transaction"][
                    "outputs"
                ][int(inp["previous_output"]["index"], 16)]["capacity"],
                16,
            )
            for inp in tx["inputs"]
        )
        out_sum = sum(int(o["capacity"], 16) for o in tx["outputs"])
        assert in_sum >= out_sum, (in_sum, out_sum)
        return in_sum - out_sum

    # TEST-MAP: SLIN-01
    def test_prefix_spam_and_exact_lock_decoy_do_not_block_settlement_closure(self):
        """
        1. 搭建 alice <-> bob 500/500 CKB 公开通道，记录双方链上初始余额。
        2. alice 强关上链并挖满确认进入 Closed(WAITING_ONCHAIN_SETTLEMENT)；第三方钱包在链上铸造同 36 字节前缀垃圾 live cell 与精确 58 字节锁 Output 诱饵。
        3. 推进 epoch 并挖出双方两步正常结算交易，通过精确锁分页查询核对 CKB v0.210.0 索引兼容与精确余额守恒。
        4. 在垃圾 cell 与精确锁诱饵保持 live 的前提下，验证 alice 于 420s 内、bob 于 720s 内均清除 WAITING_ONCHAIN_SETTLEMENT 收口为 Closed。
        """
        # 1. 拓扑：alice <-> bob (500/500 CKB 公开通道) + 第三方 spammer 钱包。
        ckb = self.node.getClient()
        spammer_key = self.generate_account(2000)
        alice = self._spawn_extra_node(self.generate_account(2000), "slin01_alice")
        bob = self._spawn_extra_node(self.generate_account(2000), "slin01_bob")
        alice.connect_peer(bob)
        time.sleep(1)

        bal_alice_before = self.get_fiber_balance(alice)["chain"]["ckb"]
        bal_bob_before = self.get_fiber_balance(bob)["chain"]["ckb"]
        self.open_channel(alice, bob, 500 * CKB, 500 * CKB)
        channel_id = alice.get_client().list_channels({})["channels"][0]["channel_id"]
        bal_alice_opened = self.get_fiber_balance(alice)["chain"]["ckb"]
        bal_bob_opened = self.get_fiber_balance(bob)["chain"]["ckb"]
        funding_outpoint = alice.get_client().list_channels({})["channels"][0][
            "channel_outpoint"
        ]
        funding_tx_hash = "0x" + bytes.fromhex(funding_outpoint[2:])[:32].hex()
        funding_tx = ckb.get_transaction(funding_tx_hash)["transaction"]
        funding_cap = int(funding_tx["outputs"][0]["capacity"], 16)

        # 2. alice 强关上链并挖满确认；第三方铸造同前缀垃圾 cell 与精确锁 Output 诱饵。
        commit_tx_hash = self._force_close_and_wait_commit(alice, channel_id)
        _wait_until(
            "alice enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
            lambda: _channel_state(alice, channel_id)[0] == "Closed",
            timeout=60,
        )
        _, commit_out, _, _ = self._find_commitment_output(commit_tx_hash)
        prefix_spam_args = commit_out["lock"]["args"][: 2 + 36 * 2] + "11" * 20 + "0101"
        spam_tx_hash = self._send_ckb_outputs(
            spammer_key,
            [
                {
                    "capacity": hex(SPAM_CELL_CAPACITY),
                    "lock": {
                        "code_hash": COMMIT_LOCK_CODE_HASH,
                        "hash_type": "type",
                        "args": prefix_spam_args,
                    },
                },
                {
                    "capacity": hex(SPAM_CELL_CAPACITY),
                    "lock": commit_out["lock"],
                },
            ],
        )

        # 3. 推进 epoch 完成两步结算，核对 CKB v0.210.0 精确锁分组索引与精确余额守恒。
        ckb.generate_epochs("0x2", 0)

        def _both_hops_confirmed():
            self._mine_pool_txs(1, timeout=1.5)
            h1, h1_page = self._find_exact_spend_tx(
                {"tx_hash": commit_tx_hash, "index": "0x0"}
            )
            if not h1:
                return None
            h2, _ = self._find_exact_spend_tx({"tx_hash": h1["hash"], "index": "0x0"})
            if not h2:
                return None
            return h1, h1_page, h2

        hop1_tx, hop1_page, hop2_tx = _wait_until(
            "both CKB settlement hops confirmed",
            _both_hops_confirmed,
            timeout=90,
            interval=1.0,
        )
        assert len(hop1_page["objects"]) >= 3, hop1_page
        assert ckb.get_live_cell("0x0", spam_tx_hash)["status"] == "live"
        assert ckb.get_live_cell("0x1", spam_tx_hash)["status"] == "live"

        commit_tx = ckb.get_transaction(commit_tx_hash)["transaction"]
        total_settle_fees = (
            self._tx_fee(commit_tx) + self._tx_fee(hop1_tx) + self._tx_fee(hop2_tx)
        )
        bal_alice_after = self.get_fiber_balance(alice)["chain"]["ckb"]
        bal_bob_after = self.get_fiber_balance(bob)["chain"]["ckb"]
        assert (bal_alice_after - bal_alice_opened) + (
            bal_bob_after - bal_bob_opened
        ) == funding_cap - total_settle_fees, (
            bal_alice_before,
            bal_bob_before,
            bal_alice_after,
            bal_bob_after,
            funding_cap,
            total_settle_fees,
        )

        # 4. 验证双端在垃圾 cell 与精确锁诱饵存活情况下均清除 WAITING_ONCHAIN_SETTLEMENT。
        _wait_until(
            "alice clears WAITING_ONCHAIN_SETTLEMENT",
            lambda: _is_closed_without_waiting(alice, channel_id),
            timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
            interval=2.0,
        )
        _wait_until(
            "bob clears WAITING_ONCHAIN_SETTLEMENT",
            lambda: _is_closed_without_waiting(bob, channel_id),
            timeout=REMOTE_SETTLEMENT_CLOSE_TIMEOUT,
            interval=2.0,
        )
        assert ckb.get_live_cell("0x0", spam_tx_hash)["status"] == "live"
        assert ckb.get_live_cell("0x1", spam_tx_hash)["status"] == "live"

    # TEST-MAP: SLIN-02
    def test_udt_zero_remaining_successor_tracks_reserved_ckb_across_restart(self):
        """
        1. 搭建 alice <-> bob 单边代币通道（alice 持有 300 UDT，bob 持有 0 UDT，双方均有预留 CKB 且公钥非零）。
        2. bob 强关上链并确认进入 Closed(WAITING_ONCHAIN_SETTLEMENT)；停止 bob 后推进 epoch 让 alice 先领走全部 UDT，产生携带 0 UDT 与 bob 预留 CKB 的合法后续 output[0]。
        3. 校验该 0-UDT 后续 cell 结构与存活状态，并确认此时 alice 不提前关闭；随后重启 bob，验证 bob 瞭望塔自动重建追踪并领回全部预留 CKB。
        4. 验证 bob 在 420s 内、alice 在 720s 内均清除 WAITING_ONCHAIN_SETTLEMENT 收口为 Closed。
        """
        # 1. 拓扑：alice <-> bob (单边 xUDT 通道，alice 持有 300 UDT，bob 持有 0 UDT)。
        ckb = self.node.getClient()
        udt_script = self.get_account_udt_script(self.fiber1.account_private)
        alice_key = self.generate_account(2000, self.fiber1.account_private, 1000 * CKB)
        bob_key = self.generate_account(2000)
        alice = self._spawn_extra_node(alice_key, "slin02_alice")
        bob = self._spawn_extra_node(bob_key, "slin02_bob")
        alice.connect_peer(bob)
        time.sleep(1)

        self.open_channel(alice, bob, 200 * CKB, 0, udt=udt_script)
        channel_id = alice.get_client().list_channels({})["channels"][0]["channel_id"]
        alice_udt_before_close = self.get_fiber_balance(alice)["chain"]["udt"]
        bob_ckb_before_close = self.get_fiber_balance(bob)["chain"]["ckb"]

        # 2. bob 强关并确认后先停机；推进 epoch 使 alice 结清全部 UDT 生成合法 0-UDT 后续 output[0]。
        commit_tx_hash = self._force_close_and_wait_commit(bob, channel_id)
        _wait_until(
            "bob enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
            lambda: _channel_state(bob, channel_id)[0] == "Closed",
            timeout=60,
        )
        bob.stop()

        ckb.generate_epochs("0x2", 0)

        def _alice_step1():
            self._mine_pool_txs(1, timeout=1.5)
            tx, _ = self._find_exact_spend_tx(
                {"tx_hash": commit_tx_hash, "index": "0x0"}
            )
            return tx

        step1_tx = _wait_until(
            "alice settles 100% UDT producing 0-UDT successor",
            _alice_step1,
            timeout=60,
            interval=1.0,
        )
        out0 = step1_tx["outputs"][0]
        out0_args = bytes.fromhex(out0["lock"]["args"][2:])
        out0_udt = int.from_bytes(
            bytes.fromhex(step1_tx["outputs_data"][0][2:34]), "little"
        )
        reserved_ckb = int(out0["capacity"], 16)
        assert out0["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
        assert len(out0_args) == 58 and out0_args[56] == 0x01 and out0_args[57] == 0x01
        assert out0["type"] == udt_script
        assert out0_udt == 0, out0_udt
        assert reserved_ckb >= 180 * CKB, reserved_ckb
        assert ckb.get_live_cell("0x0", step1_tx["hash"])["status"] == "live"
        assert self.get_fiber_balance(alice)["chain"][
            "udt"
        ] - alice_udt_before_close == (300 * CKB)

        # 3. 重启 bob，验证 bob 瞭望塔重建对 0-UDT 后续 cell 的追踪并找回全部预留 CKB。
        bob.start(fnn_log_level=self.fnn_log_level, timeout=90)
        assert not _is_closed_without_waiting(bob, channel_id)

        def _bob_step2():
            self._mine_pool_txs(1, timeout=1.5)
            tx, _ = self._find_exact_spend_tx(
                {"tx_hash": step1_tx["hash"], "index": "0x0"}
            )
            return tx

        step2_tx = _wait_until(
            "restarted bob settles 0-UDT successor via 0xFF",
            _bob_step2,
            timeout=60,
            interval=1.0,
        )
        step2_fee = self._tx_fee(step2_tx)
        bob_ckb_after = self.get_fiber_balance(bob)["chain"]["ckb"]
        assert bob_ckb_after - bob_ckb_before_close == reserved_ckb - step2_fee, (
            bob_ckb_after - bob_ckb_before_close,
            reserved_ckb,
            step2_fee,
        )

        # 4. 验证双端在第二步结算完成后均清除 WAITING_ONCHAIN_SETTLEMENT。
        _wait_until(
            "bob clears WAITING_ONCHAIN_SETTLEMENT",
            lambda: _is_closed_without_waiting(bob, channel_id),
            timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
            interval=2.0,
        )
        _wait_until(
            "alice clears WAITING_ONCHAIN_SETTLEMENT",
            lambda: _is_closed_without_waiting(alice, channel_id),
            timeout=REMOTE_SETTLEMENT_CLOSE_TIMEOUT,
            interval=2.0,
        )

    # TEST-MAP: SLIN-03
    def test_revocation_with_prefix_spam_closes_honest_channel(self):
        """
        1. 搭建 cheater <-> honest 500/500 CKB 公开通道，备份 cheater 状态 K 后发送 200 CKB 付款推进至 N > K。
        2. 回滚 cheater 到 K 并广播已撤销旧承诺 tx_K；第三方钱包铸造同 tx_K 36 字节前缀的垃圾 live cell。
        3. 启动 honest，验证其瞭望塔广播合法撤销交易 rev_tx（witness[16]=0x00）并精确扫回通道全部资金（扣两笔矿工费）。
        4. 重启 honest 一次，在垃圾 cell 保持 live 的前提下验证 honest 不重发惩罚交易且于 720s 内收口为不含 WAITING_ONCHAIN_SETTLEMENT 的 Closed。
        """
        # 1. 拓扑：cheater <-> honest (500/500 CKB 公开通道) + 第三方 spammer 钱包。
        ckb = self.node.getClient()
        spammer_key = self.generate_account(2000)
        cheater = self._spawn_extra_node(self.generate_account(2000), "slin03_cheater")
        honest = self._spawn_extra_node(self.generate_account(2000), "slin03_honest")
        cheater.connect_peer(honest)
        time.sleep(1)

        self.open_channel(cheater, honest, 500 * CKB, 500 * CKB)
        channel_id = cheater.get_client().list_channels({})["channels"][0]["channel_id"]
        funding_outpoint = cheater.get_client().list_channels({})["channels"][0][
            "channel_outpoint"
        ]
        funding_tx_hash = "0x" + bytes.fromhex(funding_outpoint[2:])[:32].hex()
        funding_cap = int(
            ckb.get_transaction(funding_tx_hash)["transaction"]["outputs"][0][
                "capacity"
            ],
            16,
        )

        # 备份 cheater 状态 K，再发一笔付款推进至 N > K。
        cheater.stop()
        shutil.copytree(f"{cheater.tmp_path}/fiber", f"{cheater.tmp_path}/fiber.bak")
        cheater.start(fnn_log_level=self.fnn_log_level, timeout=90)
        cheater.connect_peer(honest)
        time.sleep(2)
        payment = cheater.get_client().send_payment(
            {
                "amount": hex(200 * CKB),
                "target_pubkey": honest.get_pubkey(),
                "keysend": True,
            }
        )
        self.wait_payment_state(cheater, payment["payment_hash"], "Success")
        honest_bal_before = self.get_fiber_balance(honest)["chain"]["ckb"]

        # 2. 停双端，回滚 cheater 至 K 广播已撤销旧承诺 tx_K，并铸造同前缀垃圾 cell。
        cheater.stop()
        honest.stop()
        shutil.rmtree(f"{cheater.tmp_path}/fiber")
        shutil.copytree(f"{cheater.tmp_path}/fiber.bak", f"{cheater.tmp_path}/fiber")
        cheater.start(fnn_log_level=self.fnn_log_level, timeout=90)
        revoked_tx_hash = self._force_close_and_wait_commit(cheater, channel_id)
        _, revoked_out, _, _ = self._find_commitment_output(revoked_tx_hash)
        spam_args = revoked_out["lock"]["args"][: 2 + 36 * 2] + "33" * 20 + "0101"
        spam_tx_hash = self._send_ckb_outputs(
            spammer_key,
            [
                {
                    "capacity": hex(SPAM_CELL_CAPACITY),
                    "lock": {
                        "code_hash": COMMIT_LOCK_CODE_HASH,
                        "hash_type": "type",
                        "args": spam_args,
                    },
                }
            ],
        )
        cheater.stop()

        # 3. 启动 honest，验证 rev_tx 撤销消费与诚实方精确余额守恒。
        honest.start(fnn_log_level=self.fnn_log_level, timeout=90)

        def _rev_confirmed():
            self._mine_pool_txs(1, timeout=1.5)
            tx, _ = self._find_exact_spend_tx(
                {"tx_hash": revoked_tx_hash, "index": "0x0"}
            )
            return tx

        rev_tx = _wait_until(
            "honest watchtower broadcasts and commits revocation tx",
            _rev_confirmed,
            timeout=60,
            interval=1.0,
        )
        rev_witness = bytes.fromhex(rev_tx["witnesses"][0][2:])
        assert rev_witness[16] == 0x00 and len(rev_witness) >= 121, len(rev_witness)
        revoked_tx = ckb.get_transaction(revoked_tx_hash)["transaction"]
        expected_net = funding_cap - self._tx_fee(revoked_tx) - self._tx_fee(rev_tx)
        honest_bal_after = self.get_fiber_balance(honest)["chain"]["ckb"]
        assert honest_bal_after - honest_bal_before == expected_net, (
            honest_bal_after - honest_bal_before,
            expected_net,
        )

        # 4. 重启 honest 一次，验证在垃圾 cell 存活情况下 honest 正确收口为 Closed。
        honest.stop()
        honest.start(fnn_log_level=self.fnn_log_level, timeout=90)
        _wait_until(
            "honest clears WAITING_ONCHAIN_SETTLEMENT after revocation + restart",
            lambda: _is_closed_without_waiting(honest, channel_id),
            timeout=REMOTE_SETTLEMENT_CLOSE_TIMEOUT,
            interval=2.0,
        )
        assert ckb.get_live_cell("0x0", spam_tx_hash)["status"] == "live"

    # TEST-MAP: SLIN-04
    def test_multihop_partial_settlement_restart_with_prefix_spam(self):
        """
        1. 搭建三跳 payer <-> relay <-> payee 公开 CKB 通道（各 500/0 CKB），经 relay 发起两笔持单付款 P1（50 CKB）与 P2（60 CKB）。
        2. relay 强关 relay <-> payee 并确认；第三方钱包铸造同前缀垃圾 live cell；暂停 relay 后让 payee 揭露 P1 原像并推进 epoch 完成第一跳链上原像领取（使 P2 留在存活后续单元格并发生索引重排）。
        3. 中途重启 relay，验证其重放第一跳提取 P1 原像向上游结清（P1 为 Success），再由 payee 揭露 P2 原像完成第二跳及双方余额结算，验证重启后的 relay 准确提取 P2 原像（P2 为 Success）且 payer 通道余额精确守恒。
        4. 验证在垃圾 cell 存活情况下，relay 于重启后 420s 内收口为不含 WAITING_ONCHAIN_SETTLEMENT 的 Closed。
        """
        # 1. 拓扑：payer <-> relay <-> payee (各 500/0 CKB 公开通道) + 第三方 spammer。
        ckb = self.node.getClient()
        spammer_key = self.generate_account(2000)
        payer = self._spawn_extra_node(self.generate_account(2000), "slin04_payer")
        relay = self._spawn_extra_node(self.generate_account(2000), "slin04_relay")
        payee = self._spawn_extra_node(self.generate_account(2000), "slin04_payee")
        payer.connect_peer(relay)
        relay.connect_peer(payee)
        time.sleep(1)

        self.open_channel(payer, relay, 500 * CKB, 0)
        self.open_channel(relay, payee, 500 * CKB, 0)
        ch_pr = payer.get_client().list_channels({"pubkey": relay.get_pubkey()})[
            "channels"
        ][0]["channel_id"]
        ch_rp = relay.get_client().list_channels({"pubkey": payee.get_pubkey()})[
            "channels"
        ][0]["channel_id"]
        payer_ch_before = int(get_channel(payer, ch_pr)["local_balance"], 16)

        preimage1 = self.generate_random_preimage()
        hash1 = ckb_hash(preimage1)
        preimage2 = self.generate_random_preimage()
        hash2 = ckb_hash(preimage2)

        inv1 = payee.get_client().new_invoice(
            {
                "amount": hex(50 * CKB),
                "currency": "Fibd",
                "description": "slin04 p1 fulfill",
                "payment_hash": hash1,
                "final_expiry_delta": hex(SHORT_FINAL_EXPIRY_DELTA_MS),
                "allow_trampoline_routing": True,
            }
        )
        inv2 = payee.get_client().new_invoice(
            {
                "amount": hex(60 * CKB),
                "currency": "Fibd",
                "description": "slin04 p2 fulfill after restart",
                "payment_hash": hash2,
                "final_expiry_delta": hex(SHORT_FINAL_EXPIRY_DELTA_MS),
                "allow_trampoline_routing": True,
            }
        )
        for inv, ph in ((inv1, hash1), (inv2, hash2)):
            payer.get_client().send_payment(
                {
                    "invoice": inv["invoice_address"],
                    "trampoline_hops": [relay.get_pubkey()],
                }
            )
            self.wait_payment_state(payer, ph, "Inflight")
            self.wait_invoice_state(payee, ph, "Received")

        # 2. relay 强关 relay <-> payee，第三方铸造前缀垃圾 cell；暂停 relay 后让 payee 链上完成 P1 原像领取。
        commit_tx_hash = self._force_close_and_wait_commit(relay, ch_rp)
        _wait_until(
            "relay enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
            lambda: _channel_state(relay, ch_rp)[0] == "Closed",
            timeout=60,
        )
        _, commit_out, _, _ = self._find_commitment_output(commit_tx_hash)
        spam_args = commit_out["lock"]["args"][: 2 + 36 * 2] + "44" * 20 + "0101"
        spam_tx_hash = self._send_ckb_outputs(
            spammer_key,
            [
                {
                    "capacity": hex(SPAM_CELL_CAPACITY),
                    "lock": {
                        "code_hash": COMMIT_LOCK_CODE_HASH,
                        "hash_type": "type",
                        "args": spam_args,
                    },
                }
            ],
        )

        # 暂停 relay，让 payee 揭露 P1 原像并完成第一跳链上领取，形成中途存活后续单元格（仍含 P2）。
        relay.stop()
        payee.get_client().settle_invoice(
            {"payment_hash": hash1, "payment_preimage": preimage1}
        )
        ckb.generate_epochs("0x2", 0)

        def _hop1_confirmed():
            self._mine_pool_txs(1, timeout=1.5)
            tx, _ = self._find_exact_spend_tx(
                {"tx_hash": commit_tx_hash, "index": "0x0"}
            )
            return tx

        hop1_tx = _wait_until(
            "payee claims P1 on-chain producing successor cell",
            _hop1_confirmed,
            timeout=60,
            interval=1.0,
        )
        assert ckb.get_live_cell("0x0", hop1_tx["hash"])["status"] == "live"

        # 3. 重启 relay，验证其重放第一跳提取 P1 原像，再放行 P2 完成剩余多跳结算与上游对账。
        relay.start(fnn_log_level=self.fnn_log_level, timeout=90)
        payer.connect_peer(relay)
        self.wait_payment_state(payer, hash1, "Success", timeout=120)

        payee.get_client().settle_invoice(
            {"payment_hash": hash2, "payment_preimage": preimage2}
        )

        def _chain_finished():
            self._mine_pool_txs(1, timeout=1.5)
            cur = {"tx_hash": commit_tx_hash, "index": "0x0"}
            for _ in range(10):
                if ckb.get_live_cell(cur["index"], cur["tx_hash"])["status"] == "live":
                    return False
                nxt, _ = self._find_exact_spend_tx(cur)
                if not nxt:
                    return False
                if (
                    nxt["outputs"]
                    and nxt["outputs"][0]["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
                ):
                    cur = {"tx_hash": nxt["hash"], "index": "0x0"}
                else:
                    return True
            return False

        _wait_until(
            "all remaining settlement hops complete after relay restart",
            _chain_finished,
            timeout=120,
            interval=1.0,
        )
        self.wait_payment_state(payer, hash2, "Success", timeout=120)
        assert get_channel(payer, ch_pr)["state"]["state_name"] == "ChannelReady"
        payer_ch_after = int(get_channel(payer, ch_pr)["local_balance"], 16)
        p1_fee = int(payer.get_client().get_payment({"payment_hash": hash1})["fee"], 16)
        p2_fee = int(payer.get_client().get_payment({"payment_hash": hash2})["fee"], 16)
        assert payer_ch_before - payer_ch_after == 110 * CKB + p1_fee + p2_fee

        # 4. 验证在垃圾 cell 存活情况下，relay 于重启后 420s 内收口为 Closed。
        _wait_until(
            "relay clears WAITING_ONCHAIN_SETTLEMENT despite prefix spam",
            lambda: _is_closed_without_waiting(relay, ch_rp),
            timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
            interval=2.0,
        )
        assert ckb.get_live_cell("0x0", spam_tx_hash)["status"] == "live"

    # TEST-MAP: SLIN-05
    def test_crafted_terminal_sweep_at_non_zero_input_with_spoofed_output_zero(self):
        """
        1. 搭建三跳 payer <-> victim <-> peer 公开 CKB 通道（victim 为未修改节点，peer 通过 standalone_watchtower_rpc_url 记录自身密钥并关闭内置瞭望塔），由 payer 经 victim 向 peer 发出持单付款 P1（已知原像）。
        2. victim 强关 victim <-> peer 并停止 peer，推进 epoch；纯 Python 用捕获的 peer TLC 私钥在 input[1] 构造第一跳合法原像领取交易（释放 P1 并生成无在途 TLC 的合法后续 S1），验证上游 payer 处 P1 变为 Success 且余额精确守恒，随后等待未修改的 victim 自动结算己方余额（0xFE）生成 S2。
        3. 纯 Python 用捕获的 peer 结算私钥构造合法终态清扫交易：将 S2 放在 input[1]（手续费在 input[0]），解锁 peer 最终余额 0xFF（触发 two_parties_all_settled），并故意在 output[0] 放入携带精确下一状态哈希与 0x01 标志的伪造同前缀 live cell。
        4. 上链确认后重启 victim 一次，验证 victim 忽略伪造 output[0]（保持 live），并于 420s 内清除 WAITING_ONCHAIN_SETTLEMENT 收口为 Closed。
        """
        # 1. 拓扑：payer <-> victim (未修改 fnn) <-> peer (WatchtowerRpcRecorder)。
        ckb = self.node.getClient()
        recorder = WatchtowerRpcRecorder()
        recorder.start()
        try:
            payer_key = self.generate_account(2000)
            victim_key = self.generate_account(2000)
            peer_key = self.generate_account(2000)
            payer = self._spawn_extra_node(payer_key, "slin05_payer")
            victim = self._spawn_extra_node(victim_key, "slin05_victim")
            peer = self._spawn_extra_node(
                peer_key,
                "slin05_peer",
                extra_config={
                    "fiber_standalone_watchtower_rpc_url": recorder.url,
                    "fiber_disable_built_in_watchtower": "true",
                },
            )
            payer.connect_peer(victim)
            victim.connect_peer(peer)
            time.sleep(1)

            self.open_channel(payer, victim, 500 * CKB, 0)
            self.open_channel(victim, peer, 400 * CKB, 200 * CKB)
            ch_pv = payer.get_client().list_channels({"pubkey": victim.get_pubkey()})[
                "channels"
            ][0]["channel_id"]
            ch_vp = victim.get_client().list_channels({"pubkey": peer.get_pubkey()})[
                "channels"
            ][0]["channel_id"]
            payer_ch_before = int(get_channel(payer, ch_pv)["local_balance"], 16)

            create_call = recorder.wait_for_call(
                "create_watch_channel",
                lambda p: p.get("channel_id") == ch_vp,
                timeout=30,
            )
            peer_settlement_privkey = create_call["local_settlement_key"]
            assert peer_settlement_privkey, create_call
            victim_settlement_pubkey = bytes.fromhex(
                create_call["remote_settlement_key"].removeprefix("0x")
            )
            peer_settlement_pubkey = pubkey_from_privkey(peer_settlement_privkey)
            peer_settlement_pkh = blake160(peer_settlement_pubkey)

            # payer 经 victim 向 peer 发出持单付款 P1（40 CKB）。
            preimage1 = self.generate_random_preimage()
            hash1 = ckb_hash(preimage1)
            inv1 = peer.get_client().new_invoice(
                {
                    "amount": hex(40 * CKB),
                    "currency": "Fibd",
                    "description": "slin05 p1",
                    "payment_hash": hash1,
                    "final_expiry_delta": hex(SHORT_FINAL_EXPIRY_DELTA_MS),
                    "allow_trampoline_routing": True,
                }
            )
            payer.get_client().send_payment(
                {
                    "invoice": inv1["invoice_address"],
                    "trampoline_hops": [victim.get_pubkey()],
                }
            )
            self.wait_payment_state(payer, hash1, "Inflight")
            self.wait_invoice_state(peer, hash1, "Received")

            # 2. victim 强关 victim <-> peer 并停止 peer；纯 Python 在 input[1] 构造 P1 原像领取交易产生 S1。
            commit_tx_hash = self._force_close_and_wait_commit(victim, ch_vp)
            _wait_until(
                "victim enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
                lambda: _channel_state(victim, ch_vp)[0] == "Closed",
                timeout=60,
            )
            peer.stop()
            _, commit_out, _, _ = self._find_commitment_output(commit_tx_hash)
            commit_cap = int(commit_out["capacity"], 16)
            commit_args = bytes.fromhex(commit_out["lock"]["args"][2:])
            delay_epoch_since = int.from_bytes(commit_args[20:28], "little")

            matched_sd = None
            for method in ("update_revocation", "update_pending_remote_settlement"):
                for call_param in reversed(recorder.calls(method, ch_vp)):
                    sd = call_param.get("settlement_data")
                    if not sd:
                        continue
                    cand_body = encode_settlement_body(
                        sd,
                        peer_settlement_pubkey,
                        victim_settlement_pubkey,
                        for_remote=True,
                    )
                    if blake160(cand_body) == commit_args[36:56]:
                        matched_sd = (sd, cand_body)
                        break
                if matched_sd is not None:
                    break
            assert (
                matched_sd is not None
            ), "no recorded settlement_data matched on-chain args"
            settlement_data, commit_body = matched_sd
            p1_tlc_idx, p1_tlc_entry = next(
                (i, t)
                for i, t in enumerate(settlement_data["tlcs"])
                if t["payment_hash"] == hash1
            )
            p1_amt = int(p1_tlc_entry["payment_amount"], 16)
            ckb.generate_epochs("0x2", 0)

            # 计算移除 P1 后的 S1 witness body 与锁脚本。
            dummy_p1_witness = (
                "0x"
                + (
                    bytes([16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0])
                    + bytes([1])
                    + commit_body
                    + bytes([p1_tlc_idx, 1])
                    + bytes(65)
                    + bytes.fromhex(preimage1[2:])
                ).hex()
            )
            s1_body = advance_settlement_witness_body(dummy_p1_witness)
            assert s1_body[0] == 0
            s1_args = commit_args[:36] + blake160(s1_body) + bytes([0x01, 0x01])
            s1_cap = commit_cap - p1_amt
            fee1_outpoint, fee1_cap = self._pick_plain_ckb_cell(peer_key, 200 * CKB)
            hop1_crafted = build_signed_settlement_tx(
                cell_deps=resolve_settlement_cell_deps(ckb, include_udt=False),
                commitment_input={
                    "previous_output": {"tx_hash": commit_tx_hash, "index": "0x0"},
                    "since": hex(delay_epoch_since),
                },
                fee_input={"previous_output": fee1_outpoint, "since": "0x0"},
                fee_privkey=peer_key,
                outputs=[
                    {
                        "capacity": hex(s1_cap),
                        "lock": {
                            "code_hash": COMMIT_LOCK_CODE_HASH,
                            "hash_type": "type",
                            "args": "0x" + s1_args.hex(),
                        },
                    },
                    {
                        "capacity": hex(p1_amt + fee1_cap - CRAFTED_TX_FEE),
                        "lock": self.get_account_script(peer_key),
                    },
                ],
                outputs_data=["0x", "0x"],
                settlement_body=commit_body,
                unlocks=[
                    (
                        p1_tlc_idx,
                        p1_tlc_entry["local_key"],
                        bytes.fromhex(preimage1[2:]),
                    )
                ],
                commitment_input_index=1,
            )
            hop1_hash = ckb.send_transaction(hop1_crafted, "passthrough")
            self.Miner.miner_until_tx_committed(self.node, hop1_hash, True)

            # 验证 victim 从 input[1] 正确提取 P1 原像并向上游 payer 结清，且自动结算己方 0xFE 生成 S2。
            self.wait_payment_state(payer, hash1, "Success", timeout=120)
            assert get_channel(payer, ch_pv)["state"]["state_name"] == "ChannelReady"
            payer_ch_after = int(get_channel(payer, ch_pv)["local_balance"], 16)
            p1_fee = int(
                payer.get_client().get_payment({"payment_hash": hash1})["fee"], 16
            )
            assert payer_ch_before - payer_ch_after == 40 * CKB + p1_fee

            def _victim_step2():
                self._mine_pool_txs(1, timeout=1.5)
                tx, _ = self._find_exact_spend_tx(
                    {"tx_hash": hop1_hash, "index": "0x0"}
                )
                return tx

            step2_tx = _wait_until(
                "victim settles own party balance 0xFE producing S2",
                _victim_step2,
                timeout=60,
                interval=1.0,
            )
            s2_out = step2_tx["outputs"][0]
            s2_cap = int(s2_out["capacity"], 16)
            s2_args = bytes.fromhex(s2_out["lock"]["args"][2:])
            s2_body = advance_settlement_witness_body(step2_tx["witnesses"][0])
            assert blake160(s2_body) == s2_args[36:56], "S2 witness body hash mismatch"
            assert s2_body[-72:-52] == bytes(
                20
            ), "expected victim 0xFE slot cleared in S2"
            assert s2_body[-36:-16] == peer_settlement_pkh, "expected peer in 0xFF slot"

            # 3. 纯 Python 构造终态清扫交易（S2 在 input[1]，解锁 peer 0xFF 触发
            #    two_parties_all_settled，并在 output[0] 伪造精确 next_hash cell）。
            fee2_outpoint, fee2_cap = self._pick_plain_ckb_cell(peer_key, 200 * CKB)
            dummy_s2_witness = (
                "0x"
                + (
                    bytes([16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0])
                    + bytes([1])
                    + s2_body
                    + bytes([0xFF, 0])
                    + bytes(65)
                ).hex()
            )
            spoofed_next_body = advance_settlement_witness_body(dummy_s2_witness)
            spoofed_args = (
                s2_args[:36] + blake160(spoofed_next_body) + bytes([0x01, 0x01])
            )
            spoofed_lock = {
                "code_hash": COMMIT_LOCK_CODE_HASH,
                "hash_type": "type",
                "args": "0x" + spoofed_args.hex(),
            }
            payout_cap = s2_cap + fee2_cap - SPAM_CELL_CAPACITY - CRAFTED_TX_FEE
            crafted_tx = build_signed_settlement_tx(
                cell_deps=resolve_settlement_cell_deps(ckb, include_udt=False),
                commitment_input={
                    "previous_output": {"tx_hash": step2_tx["hash"], "index": "0x0"},
                    "since": "0x0",
                },
                fee_input={"previous_output": fee2_outpoint, "since": "0x0"},
                fee_privkey=peer_key,
                outputs=[
                    {"capacity": hex(SPAM_CELL_CAPACITY), "lock": spoofed_lock},
                    {
                        "capacity": hex(payout_cap),
                        "lock": self.get_account_script(peer_key),
                    },
                ],
                outputs_data=["0x", "0x"],
                settlement_body=s2_body,
                unlocks=[(0xFF, peer_settlement_privkey, None)],
                commitment_input_index=1,
            )
            crafted_hash = ckb.send_transaction(crafted_tx, "passthrough")
            self.Miner.miner_until_tx_committed(self.node, crafted_hash, True)
            assert ckb.get_live_cell("0x0", crafted_hash)["status"] == "live"

            # 4. 重启 victim 一次，验证其忽略伪造 output[0] 并于 420s 内收口为 Closed。
            victim.stop()
            victim.start(fnn_log_level=self.fnn_log_level, timeout=90)
            _wait_until(
                "victim clears WAITING_ONCHAIN_SETTLEMENT despite spoofed terminal output[0]",
                lambda: _is_closed_without_waiting(victim, ch_vp),
                timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
                interval=2.0,
            )
            assert ckb.get_live_cell("0x0", crafted_hash)["status"] == "live"
        finally:
            recorder.stop()

    # TEST-MAP: SLIN-06
    def test_udt_zero_amount_with_spoofed_wrong_hash_output_zero_preserves_preimage(
        self,
    ):
        """
        1. 搭建三跳 payer <-> victim <-> peer 代币通道（victim 未修改，peer 挂载 WatchtowerRpcRecorder 并关闭内置瞭望塔）；先将 victim <-> peer 余额调整为 victim=200 UDT、peer=800 UDT，再由 payer 经 victim 向 peer 发起 200 UDT 持单付款 P_udt（此时 victim 剩余 0 UDT、peer=800 UDT、P_udt=200 UDT）。
        2. victim 强关 victim <-> peer 并暂停 victim 与 peer；推进 epoch 越过延迟窗口。
        3. 纯 Python 用捕获的 peer 结算私钥与 P_udt TLC 私钥构造单笔合法 UDT 交易（承诺 cell 在 input[1]），同笔解锁 P_udt（附真实原像）与 peer 余额 0xFF 使剩余代币 new_amount == 0（victim 0xFE 公钥仍非零，未达双方全结清），并在 output[0] 放入错误状态哈希的伪造同前缀 0-UDT cell。
        4. 重启 victim，验证其将该交易归类为终态、忽略错误哈希伪造 output[0]、保留并转发 P_udt 原像使 payer 付款变为 Success，且于 420s 内收口为 Closed。
        """
        # 1. 拓扑：payer <-> victim (未修改 fnn) <-> peer (WatchtowerRpcRecorder) 代币通道。
        ckb = self.node.getClient()
        udt_script = self.get_account_udt_script(self.fiber1.account_private)
        recorder = WatchtowerRpcRecorder()
        recorder.start()
        try:
            payer_key = self.generate_account(
                2000, self.fiber1.account_private, 1000 * CKB
            )
            victim_key = self.generate_account(
                2000, self.fiber1.account_private, 2000 * CKB
            )
            peer_key = self.generate_account(2000)

            payer = self._spawn_extra_node(payer_key, "slin06_payer")
            victim = self._spawn_extra_node(victim_key, "slin06_victim")
            peer = self._spawn_extra_node(
                peer_key,
                "slin06_peer",
                extra_config={
                    "fiber_standalone_watchtower_rpc_url": recorder.url,
                    "fiber_disable_built_in_watchtower": "true",
                },
            )
            payer.connect_peer(victim)
            victim.connect_peer(peer)
            time.sleep(1)

            self.open_channel(payer, victim, 400 * CKB, 0, udt=udt_script)
            self.open_channel(victim, peer, 900 * CKB, 0, udt=udt_script)
            ch_vp = victim.get_client().list_channels({"pubkey": peer.get_pubkey()})[
                "channels"
            ][0]["channel_id"]

            create_call = recorder.wait_for_call(
                "create_watch_channel",
                lambda p: p.get("channel_id") == ch_vp,
                timeout=30,
            )
            peer_settlement_privkey = create_call["local_settlement_key"]
            victim_settlement_pubkey = bytes.fromhex(
                create_call["remote_settlement_key"].removeprefix("0x")
            )
            peer_settlement_pubkey = pubkey_from_privkey(peer_settlement_privkey)

            # 调整 victim <-> peer 余额为 victim=200 UDT、peer=800 UDT（通道总额 1000 UDT）。
            ch_vp_info = get_channel(victim, ch_vp)
            total_udt = int(ch_vp_info["local_balance"], 16)
            assert total_udt > 200 * CKB, total_udt
            self.send_payment(victim, peer, total_udt - 200 * CKB, True, udt_script, 10)
            self.wait_channel_tlcs_settled(victim, ch_vp)
            self.wait_channel_tlcs_settled(peer, ch_vp)

            # payer 经 victim 向 peer 发起 200 UDT 持单付款 P_udt，使 victim 余额恰好归零。
            preimage_udt = self.generate_random_preimage()
            hash_udt = ckb_hash(preimage_udt)
            inv_udt = peer.get_client().new_invoice(
                {
                    "amount": hex(200 * CKB),
                    "currency": "Fibd",
                    "description": "slin06 udt preimage",
                    "payment_hash": hash_udt,
                    "udt_type_script": udt_script,
                    "final_expiry_delta": hex(SHORT_FINAL_EXPIRY_DELTA_MS),
                    "allow_trampoline_routing": True,
                }
            )
            payer.get_client().send_payment(
                {
                    "invoice": inv_udt["invoice_address"],
                    "trampoline_hops": [victim.get_pubkey()],
                }
            )
            self.wait_payment_state(payer, hash_udt, "Inflight")
            self.wait_invoice_state(peer, hash_udt, "Received")

            # 2. victim 强关 victim <-> peer，暂停 victim 与 peer，推进 epoch。
            commit_tx_hash = self._force_close_and_wait_commit(victim, ch_vp)
            _wait_until(
                "victim enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
                lambda: _channel_state(victim, ch_vp)[0] == "Closed",
                timeout=60,
            )
            _, commit_out, commit_data, _ = self._find_commitment_output(commit_tx_hash)
            commit_cap = int(commit_out["capacity"], 16)
            commit_udt = int.from_bytes(bytes.fromhex(commit_data[2:34]), "little")
            commit_args = bytes.fromhex(commit_out["lock"]["args"][2:])
            delay_epoch_since = int.from_bytes(commit_args[20:28], "little")

            # 从 recorder 中找到哈希精确匹配 commit_args[36:56] 的那份 settlement_data。
            matched_sd = None
            for method in ("update_revocation", "update_pending_remote_settlement"):
                for call_param in reversed(recorder.calls(method, ch_vp)):
                    sd = call_param.get("settlement_data")
                    if not sd:
                        continue
                    cand_body = encode_settlement_body(
                        sd,
                        peer_settlement_pubkey,
                        victim_settlement_pubkey,
                        for_remote=True,
                    )
                    if blake160(cand_body) == commit_args[36:56]:
                        matched_sd = (sd, cand_body)
                        break
                if matched_sd is not None:
                    break
            assert (
                matched_sd is not None
            ), "no recorded settlement_data matched on-chain args"
            settlement_data, commit_body = matched_sd
            tlc_idx, tlc_entry = next(
                (i, t)
                for i, t in enumerate(settlement_data["tlcs"])
                if t["payment_hash"] == hash_udt
            )
            assert int(settlement_data["remote_amount"], 16) == 0
            assert (
                int(settlement_data["local_amount"], 16)
                + int(tlc_entry["payment_amount"], 16)
                == commit_udt
            )
            # SettlementWitness 中前 36B 是 remote (0xFE = victim)，后 36B 是 local (0xFF = peer)。
            assert commit_body[-72:-52] == blake160(victim_settlement_pubkey)
            assert commit_body[-36:-16] == blake160(peer_settlement_pubkey)

            victim.stop()
            peer.stop()
            ckb.generate_epochs("0x2", 0)

            # 3. 构造单笔合法 UDT 交易（input[1] 为承诺 cell，同笔解锁 P_udt 原像 + peer 0xFF 归零 UDT），
            #    并在 output[0] 放入错误状态哈希的伪造 0-UDT 同前缀 cell。
            fee_outpoint, fee_cap = self._pick_plain_ckb_cell(peer_key, 250 * CKB)
            spoofed_wrong_hash_args = (
                commit_args[:36] + bytes([0xAA] * 20) + bytes([0x01, 0x01])
            )
            spoofed_out0 = {
                "capacity": hex(180 * CKB),
                "lock": {
                    "code_hash": COMMIT_LOCK_CODE_HASH,
                    "hash_type": "type",
                    "args": "0x" + spoofed_wrong_hash_args.hex(),
                },
                "type": udt_script,
            }
            payout_udt_cap = commit_cap + fee_cap - 180 * CKB - CRAFTED_TX_FEE
            payout_out1 = {
                "capacity": hex(payout_udt_cap),
                "lock": self.get_account_script(peer_key),
                "type": udt_script,
            }
            crafted_tx = build_signed_settlement_tx(
                cell_deps=resolve_settlement_cell_deps(ckb, include_udt=True),
                commitment_input={
                    "previous_output": {"tx_hash": commit_tx_hash, "index": "0x0"},
                    "since": hex(delay_epoch_since),
                },
                fee_input={"previous_output": fee_outpoint, "since": "0x0"},
                fee_privkey=peer_key,
                outputs=[spoofed_out0, payout_out1],
                outputs_data=[
                    to_big_uint128_le_compatible(0),
                    to_big_uint128_le_compatible(commit_udt),
                ],
                settlement_body=commit_body,
                unlocks=[
                    (tlc_idx, tlc_entry["local_key"], bytes.fromhex(preimage_udt[2:])),
                    (0xFF, peer_settlement_privkey, None),
                ],
                commitment_input_index=1,
            )
            crafted_hash = ckb.send_transaction(crafted_tx, "passthrough")
            self.Miner.miner_until_tx_committed(self.node, crafted_hash, True)
            assert ckb.get_live_cell("0x0", crafted_hash)["status"] == "live"

            # 4. 重启 victim，验证 P_udt 原像转发使 payer 付款 Success，且 victim 忽略伪造 output[0] 收口为 Closed。
            victim.start(fnn_log_level=self.fnn_log_level, timeout=90)
            payer.connect_peer(victim)
            self.wait_payment_state(payer, hash_udt, "Success", timeout=120)
            _wait_until(
                "victim clears WAITING_ONCHAIN_SETTLEMENT despite wrong-hash 0-UDT output[0]",
                lambda: _is_closed_without_waiting(victim, ch_vp),
                timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
                interval=2.0,
            )
            assert ckb.get_live_cell("0x0", crafted_hash)["status"] == "live"
        finally:
            recorder.stop()
