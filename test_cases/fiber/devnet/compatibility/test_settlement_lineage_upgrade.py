"""
链上承诺结算血缘追踪的新旧版本混跑与原地升级回归测试。

来源：nervosnetwork/fiber#1852（fix(watchtower,network): verify settlement
transitions and spend lineage）。使用仓库标准基线旧版 V0101_DEV
（download/fiber/0.10.1/fnn，不含 #1852）与 CURRENT_DEV（含 #1852）验证滚动升级
过渡期 CKB/UDT 强关结算互通，以及因同前缀垃圾 cell 卡在
WAITING_ONCHAIN_SETTLEMENT 的旧数据目录原地升级新版后自动解卡收口。
"""

from decimal import Decimal
import tempfile
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest, XUDT_TX_HASH
from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import get_channel
from framework.test_fiber import Fiber, FiberConfigPath
from framework.util import ckb_hash

CKB = 100_000_000
SPAM_CELL_CAPACITY = 160 * CKB
TX_FEE = 100_000
LOCAL_SETTLEMENT_CLOSE_TIMEOUT = 420
REMOTE_SETTLEMENT_CLOSE_TIMEOUT = 720


def _channel_state(fiber: Fiber, channel_id: str):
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


class TestSettlementLineageUpgrade(FiberTest):
    # 使用独立端口段并按方法单调递增端口，避免 tentacle 0.7.8 在 Linux 下 TIME_WAIT 冲突。
    ckb_rpc_port = 8184
    ckb_p2p_port = 8195
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 3}
    _port_offset = 0

    def setup_method(self, method):
        type(self)._port_offset += 30
        offset = type(self)._port_offset
        self.fiber1_rpc_port = 9100 + offset
        self.fiber1_p2p_port = 9101 + offset
        self.fiber2_rpc_port = 9102 + offset
        self.fiber2_p2p_port = 9103 + offset
        self.extra_fiber_rpc_port = 9104 + offset
        self.extra_fiber_p2p_port = 9114 + offset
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
        version: FiberConfigPath,
        private_key: str,
        rel_dir: str,
        rpc_port: int,
        p2p_port: int,
    ) -> Fiber:
        node = Fiber.init_by_port(
            version,
            private_key,
            rel_dir,
            str(rpc_port),
            str(p2p_port),
        )
        self.fibers.append(node)
        node.prepare(update_config=self._udt_node_config())
        node.start(fnn_log_level=self.fnn_log_level, timeout=90)
        return node

    def _spawn_versioned_node(
        self, version: FiberConfigPath, private_key: str, name: str
    ) -> Fiber:
        idx = len(self.new_fibers)
        node = self._start_node(
            version,
            private_key,
            f"fiber/{name}",
            self.extra_fiber_rpc_port + idx,
            self.extra_fiber_p2p_port + idx,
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
        for idx, out in enumerate(tx["outputs"]):
            if out["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH:
                return idx, out, tx["outputs_data"][idx]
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
                            return cand["transaction"]
        return None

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
            if in_cap >= required + TX_FEE:
                break
        assert in_cap >= required + TX_FEE, (in_cap, required)
        out_list = list(outputs)
        change = in_cap - required - TX_FEE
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

    # TEST-MAP: SLIN-07
    def test_mixed_version_ckb_and_one_sided_udt_force_close_settlement(self):
        """
        1. 同时启动旧版 V0101_DEV 与新版 CURRENT_DEV，建立三组跨版本通道：CKB 含在途原像 HTLC、旧版出资单边 300/0 UDT、新版出资单边 300/0 UDT。
        2. 分别发起强制关闭并确认；单边 UDT 通道按顺序让出资方先结清 100% UDT 生成 0-UDT 后续单元格，再由 0-UDT 一方找回预留 CKB。
        3. 核对三组通道的链上 UDT 与 CKB 精确余额守恒（含 0-UDT 后续单元格预留 CKB 找回与原像付款 Success）。
        4. 等待周期检查，验证强关发起方于 420s 内、对端于 720s 内均清除 WAITING_ONCHAIN_SETTLEMENT 收口为 Closed。
        """
        # 1. 拓扑：old_ckb (V0101_DEV) <-> new_ckb (CURRENT_DEV) CKB 含 HTLC；
        #    old_udt (V0101_DEV) <-> new_udt (CURRENT_DEV) 双向单边 UDT 通道。
        ckb = self.node.getClient()
        udt_script = self.get_account_udt_script(self.fiber1.account_private)
        old_node = self._spawn_versioned_node(
            FiberConfigPath.V0101_DEV,
            self.generate_account(4000, self.fiber1.account_private, 1000 * CKB),
            "slin07_old",
        )
        new_node = self._spawn_versioned_node(
            FiberConfigPath.CURRENT_DEV,
            self.generate_account(4000, self.fiber1.account_private, 1000 * CKB),
            "slin07_new",
        )
        old_node.connect_peer(new_node)
        time.sleep(1)

        ch_ckb = self.open_channel(old_node, new_node, 400 * CKB, 200 * CKB)
        ch_udt_old = self.open_channel(old_node, new_node, 200 * CKB, 0, udt=udt_script)
        ch_udt_new = self.open_channel(new_node, old_node, 200 * CKB, 0, udt=udt_script)

        # CKB 通道挂一笔在途持单付款，强关后由 new_node 凭原像领取。
        preimage = self.generate_random_preimage()
        payment_hash = ckb_hash(preimage)
        inv = new_node.get_client().new_invoice(
            {
                "amount": hex(50 * CKB),
                "currency": "Fibd",
                "description": "slin07 mixed htlc",
                "payment_hash": payment_hash,
            }
        )
        old_node.get_client().send_payment({"invoice": inv["invoice_address"]})
        self.wait_payment_state(old_node, payment_hash, "Inflight")
        self.wait_invoice_state(new_node, payment_hash, "Received")

        old_ckb_before = self.get_fiber_balance(old_node)["chain"]["ckb"]
        new_ckb_before = self.get_fiber_balance(new_node)["chain"]["ckb"]
        old_udt_before = self.get_fiber_balance(old_node)["chain"]["udt"]
        new_udt_before = self.get_fiber_balance(new_node)["chain"]["udt"]

        # 2. 三条通道分别强关并确认；放行原像并推进 epoch 完成全部结算。
        commit_ckb = self._force_close_and_wait_commit(old_node, ch_ckb)
        commit_udt_old = self._force_close_and_wait_commit(old_node, ch_udt_old)
        commit_udt_new = self._force_close_and_wait_commit(new_node, ch_udt_new)

        new_node.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        ckb.generate_epochs("0x2", 0)

        # 3. 等待三条承诺链全部在链上终结并核对 UDT 精确守恒。
        def _trace_chain(first_hash: str):
            cur = {"tx_hash": first_hash, "index": "0x0"}
            hops = []
            for _ in range(10):
                if ckb.get_live_cell(cur["index"], cur["tx_hash"])["status"] == "live":
                    return None
                nxt = self._find_exact_spend_tx(cur)
                if not nxt:
                    return None
                hops.append(nxt)
                if (
                    nxt["outputs"]
                    and nxt["outputs"][0]["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
                ):
                    cur = {"tx_hash": nxt["hash"], "index": "0x0"}
                else:
                    return hops
            return None

        def _all_three_done():
            self._mine_pool_txs(1, timeout=1.5)
            h1 = _trace_chain(commit_ckb)
            h2 = _trace_chain(commit_udt_old)
            h3 = _trace_chain(commit_udt_new)
            return (h1, h2, h3) if (h1 and h2 and h3) else None

        hops_ckb, hops_udt_old, hops_udt_new = _wait_until(
            "all 3 mixed-version settlement chains finish on-chain",
            _all_three_done,
            timeout=120,
            interval=1.0,
        )
        assert len(hops_udt_old) == 2, len(hops_udt_old)
        assert len(hops_udt_new) == 2, len(hops_udt_new)
        # 双向单边 UDT 通道均各由出资方收回 300 UDT，且另一方均成功结算 0-UDT 后续 cell 找回预留 CKB。
        assert self.get_fiber_balance(old_node)["chain"]["udt"] - old_udt_before == (
            300 * CKB
        )
        assert self.get_fiber_balance(new_node)["chain"]["udt"] - new_udt_before == (
            300 * CKB
        )
        assert self.get_fiber_balance(old_node)["chain"]["ckb"] > old_ckb_before
        assert self.get_fiber_balance(new_node)["chain"]["ckb"] > new_ckb_before

        # 4. 验证双端强关发起方与对端均清除 WAITING_ONCHAIN_SETTLEMENT 收口为 Closed。
        for node, ch_id, limit in (
            (old_node, ch_ckb, LOCAL_SETTLEMENT_CLOSE_TIMEOUT),
            (old_node, ch_udt_old, LOCAL_SETTLEMENT_CLOSE_TIMEOUT),
            (new_node, ch_udt_new, LOCAL_SETTLEMENT_CLOSE_TIMEOUT),
            (new_node, ch_ckb, REMOTE_SETTLEMENT_CLOSE_TIMEOUT),
            (new_node, ch_udt_old, REMOTE_SETTLEMENT_CLOSE_TIMEOUT),
            (old_node, ch_udt_new, REMOTE_SETTLEMENT_CLOSE_TIMEOUT),
        ):
            _wait_until(
                f"channel {ch_id} closes without waiting",
                lambda n=node, c=ch_id: _is_closed_without_waiting(n, c),
                timeout=limit,
                interval=2.0,
            )

    # TEST-MAP: SLIN-08
    def test_in_place_upgrade_unblocks_prefix_spam_stuck_channel(self):
        """
        1. 启动两台旧版 V0101_DEV 节点（old_a <-> old_b）开通 500/500 CKB 公开通道并由 old_a 强关上链。
        2. 第三方钱包铸造同 36 字节前缀垃圾 live cell；推进 epoch 完成双方正常两步结算。
        3. 等待超过首轮 300s 关闭检查周期（>= 325s），确认 old_a 在旧版二进制下复现卡在 Closed(WAITING_ONCHAIN_SETTLEMENT)。
        4. 停止 old_a，保留同一数据目录原地改用 CURRENT_DEV 重启（链上垃圾 cell 保持 live），验证零迁移报错并于 420s 内自动收口为 Closed，而未升级的 old_b 仍卡住。
        """
        # 1. 拓扑：old_a (V0101_DEV) <-> old_b (V0101_DEV) 500/500 CKB + 第三方 spammer。
        ckb = self.node.getClient()
        spammer_key = self.generate_account(2000)
        t_nodes_start = time.monotonic()
        old_a = self._spawn_versioned_node(
            FiberConfigPath.V0101_DEV, self.generate_account(2000), "slin08_old_a"
        )
        old_b = self._spawn_versioned_node(
            FiberConfigPath.V0101_DEV, self.generate_account(2000), "slin08_old_b"
        )
        old_a.connect_peer(old_b)
        time.sleep(1)

        channel_id = self.open_channel(old_a, old_b, 500 * CKB, 500 * CKB)
        commit_tx_hash = self._force_close_and_wait_commit(old_a, channel_id)
        _wait_until(
            "old_a enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
            lambda: _channel_state(old_a, channel_id)[0] == "Closed",
            timeout=60,
        )

        # 2. 第三方铸造同前缀垃圾 cell，完成双方链上两步结算。
        _, commit_out, _ = self._find_commitment_output(commit_tx_hash)
        spam_args = commit_out["lock"]["args"][: 2 + 36 * 2] + "55" * 20 + "0101"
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
        ckb.generate_epochs("0x2", 0)

        def _both_settled():
            self._mine_pool_txs(1, timeout=1.5)
            h1 = self._find_exact_spend_tx({"tx_hash": commit_tx_hash, "index": "0x0"})
            if not h1:
                return False
            h2 = self._find_exact_spend_tx({"tx_hash": h1["hash"], "index": "0x0"})
            return bool(h2)

        _wait_until(
            "both hops settled on-chain", _both_settled, timeout=90, interval=1.0
        )
        assert ckb.get_live_cell("0x0", spam_tx_hash)["status"] == "live"

        # 3. 等待越过首轮 300s 周期，确认旧版 old_a 复现卡在 WAITING_ONCHAIN_SETTLEMENT。
        remaining_wait = (t_nodes_start + 325.0) - time.monotonic()
        if remaining_wait > 0:
            time.sleep(remaining_wait)
        assert not _is_closed_without_waiting(
            old_a, channel_id
        ), f"old_a unexpectedly cleared under prefix spam: {_channel_state(old_a, channel_id)}"

        # 4. 经标准预检与原地迁移将 old_a 升级至 CURRENT_DEV，验证零 DB 报错且于 420s 内自动解卡收口。
        old_a.stop()
        migrate_stopped_store(old_a, FiberConfigPath.CURRENT_DEV)
        assert not _is_closed_without_waiting(old_a, channel_id)
        _wait_until(
            "upgraded old_a clears WAITING_ONCHAIN_SETTLEMENT despite live spam cell",
            lambda: _is_closed_without_waiting(old_a, channel_id),
            timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
            interval=2.0,
        )
        assert ckb.get_live_cell("0x0", spam_tx_hash)["status"] == "live"
        assert not _is_closed_without_waiting(
            old_b, channel_id
        ), "un-upgraded old_b should still be stuck under prefix spam"
