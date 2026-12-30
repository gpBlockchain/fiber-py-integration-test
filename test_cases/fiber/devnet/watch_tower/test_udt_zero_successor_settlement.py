"""
代币通道在途付款解锁归零且从后续承诺单元格扣减矿工费时的瞭望塔追踪与关闭收口回归测试。

来源：nervosnetwork/fiber#1941（fix(ckb): track valid 0-UDT HTLC successor cells
with fee-deducted capacity）。验证全部代币锁定在在途付款中的双向 UDT 通道强关后，
外部钱包或第三方瞭望塔在第一跳 HTLC 原像解锁归零并从合法 0-UDT 后续单元格富余本币
扣除少量或整笔矿工费时，诚实节点仍将其识别为有效后续输出：跨重启恢复追踪、转发原像、
在存活期间不提前清除 WAITING_ONCHAIN_SETTLEMENT、精确取回己方预留本币，并于终态后收口。
"""

import tempfile
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest
from framework.helper.commitment_settlement_tx import (
    WatchtowerRpcRecorder,
    advance_settlement_witness_body,
    blake160,
    build_signed_settlement_tx,
    encode_settlement_body,
    pubkey_from_privkey,
    resolve_settlement_cell_deps,
)
from framework.helper.fiber_ops import get_channel
from framework.test_fiber import Fiber
from framework.util import ckb_hash, to_big_uint128_le_compatible

CKB = 100_000_000
UDT_PAYOUT_CAPACITY = 142 * CKB
CRAFTED_TX_FEE = 100_000
SMALL_FEE_DEDUCTION = 1_000
FULL_FEE_DEDUCTION = 100_000
SHORT_FINAL_EXPIRY_DELTA_MS = 9_600_000
# release fnn 中 CHECK_CHANNELS_SHUTDOWN_INTERVAL 硬编码为 300s，启动不立即触发：
# 强关发起方（UNCOOPERATIVE_LOCAL）在结算完成后于首轮 ~300s 周期清除 WAITING_ONCHAIN_SETTLEMENT。
LIVE_HOLD_CHECK_WINDOW_SECONDS = 325
LOCAL_SETTLEMENT_CLOSE_TIMEOUT = 420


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


class TestUdtZeroSuccessorSettlement(FiberTest):
    # 使用独立端口段并按方法单调递增端口，避免 tentacle 0.7.8 在 Linux 下 TIME_WAIT 冲突。
    ckb_rpc_port = 8168
    ckb_p2p_port = 8179
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 3}
    _port_offset = 0

    def setup_method(self, method):
        type(self)._port_offset += 30
        offset = type(self)._port_offset
        self.fiber1_rpc_port = 9020 + offset
        self.fiber1_p2p_port = 9021 + offset
        self.fiber2_rpc_port = 9022 + offset
        self.fiber2_p2p_port = 9023 + offset
        self.extra_fiber_rpc_port = 9024 + offset
        self.extra_fiber_p2p_port = 9034 + offset
        super().setup_method(method)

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

    def _spawn_extra_node(
        self, private_key: str, name: str, extra_config: dict | None = None
    ) -> Fiber:
        idx = len(self.new_fibers)
        node = Fiber.init_by_port(
            self.fiber_version,
            private_key,
            f"fiber/{name}",
            str(self.extra_fiber_rpc_port + idx),
            str(self.extra_fiber_p2p_port + idx),
        )
        self.fibers.append(node)
        self.new_fibers.append(node)
        cfg = self._udt_node_config()
        if extra_config:
            cfg.update(extra_config)
        node.prepare(update_config=cfg)
        node.start(fnn_log_level=self.fnn_log_level, timeout=90)
        return node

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
                    for idx, inp in enumerate(cand["transaction"]["inputs"]):
                        if inp["previous_output"] == outpoint:
                            return cand["transaction"], idx
        return None, None

    def _pick_plain_ckb_cell(
        self, private_key: str, min_capacity: int
    ) -> tuple[dict, int]:
        """从非矿工账户钱包中挑选一枚纯 CKB live cell 供外部交易作手续费输入。"""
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

    def _drain_plain_ckb_cells(self, private_key: str, recipient_privkey: str) -> None:
        """将账户全部纯 CKB 单元格转出至收款账户（保留 UDT 单元格），模拟钱包暂缺手续费单元格。"""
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
        plain_cells = [c for c in cells if c["output"]["type"] is None]
        if not plain_cells:
            return
        total_cap = sum(int(c["output"]["capacity"], 16) for c in plain_cells)
        assert total_cap > 61 * CKB + CRAFTED_TX_FEE, total_cap
        with tempfile.NamedTemporaryFile(suffix=".json") as tf:
            self.Ckb_cli.tx_init(tf.name, self.node.rpcUrl)
            for cell in plain_cells:
                self.Ckb_cli.tx_add_input(
                    cell["out_point"]["tx_hash"],
                    int(cell["out_point"]["index"], 16),
                    tf.name,
                    self.node.rpcUrl,
                )
            self.Ckb_cli.tx_add_output(
                {
                    "capacity": hex(total_cap - CRAFTED_TX_FEE),
                    "lock": self.get_account_script(recipient_privkey),
                },
                "0x",
                tf.name,
            )
            sigs = self.Ckb_cli.tx_sign_inputs(private_key, tf.name, self.node.rpcUrl)
            for sig in sigs:
                self.Ckb_cli.tx_add_signature(
                    sig["lock-arg"], sig["signature"], tf.name, self.node.rpcUrl
                )
            tx_hash = self.Ckb_cli.tx_send(tf.name, self.node.rpcUrl).strip()
        self.Miner.miner_until_tx_committed(self.node, tx_hash, True)
        remaining = [
            c
            for c in self.node.getClient().get_cells(
                {
                    "script": lock,
                    "script_type": "lock",
                    "script_search_mode": "exact",
                    "filter": {"output_data_len_range": ["0x0", "0x1"]},
                },
                "asc",
                "0x64",
                None,
            )["objects"]
            if c["output"]["type"] is None
        ]
        assert not remaining, remaining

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

    def _chain_balance(self, private_key: str) -> tuple[int, int]:
        """直接经 CKB RPC 查询账户的链上 (ckb_shannons, udt_amount)，不依赖 Fiber 进程在线。"""
        lock = self.get_account_script(private_key)
        ckb_balance = int(
            self.node.getClient().get_cells_capacity(
                {
                    "script": lock,
                    "script_type": "lock",
                    "script_search_mode": "exact",
                }
            )["capacity"],
            16,
        )
        udt_balance = self.udtContract.balance(
            self.node.getClient(),
            self.get_account_script(self.fiber1.account_private)["args"],
            lock["args"],
        )
        return ckb_balance, udt_balance

    def _match_recorded_settlement(
        self,
        recorder: WatchtowerRpcRecorder,
        channel_id: str,
        commit_args: bytes,
        peer_settlement_pubkey: bytes,
        victim_settlement_pubkey: bytes,
    ) -> tuple[dict, bytes]:
        for method in ("update_revocation", "update_pending_remote_settlement"):
            for call_param in reversed(recorder.calls(method, channel_id)):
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
                    return sd, cand_body
        raise AssertionError("no recorded settlement_data matched on-chain args")

    # TEST-MAP: UDT-ZERO-01
    def test_fee_deducted_zero_udt_htlc_successor_recovers_reserved_ckb_and_forwards_preimage(
        self,
    ):
        """
        1. 搭建三跳 payer <-> victim <-> peer 代币通道，使 victim <-> peer 全部 300 UDT 锁定在在途持单付款中（双方未结代币余额均为 0，各自保有预留本币）。
        2. victim 强关 victim <-> peer 并挖满确认后暂停双端、推进 epoch。
        3. 外部构造第一跳合法 HTLC 原像解锁交易（承诺单元格位于 input[1]），将剩余代币清零并从合法 0-UDT 后续单元格 output[0] 扣除 1,000 Shannon 矿工费后上链确认。
        4. 重启 victim 并重连 payer，验证上游付款 Success 且金额守恒、victim 瞭望塔自动追踪扣费后的 0-UDT 后续单元格并精确收回己方预留本币，且第二跳后续存活期间不提前清除 WAITING_ONCHAIN_SETTLEMENT。
        5. peer 结清最后一份预留本币完成第三跳终态结算，验证 peer 精确收齐本币与代币且 victim 在 420s 内清除 WAITING_ONCHAIN_SETTLEMENT 收口为 Closed。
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
                2000, self.fiber1.account_private, 1000 * CKB
            )
            peer_key = self.generate_account(2000)

            payer = self._spawn_extra_node(payer_key, "udt_zero01_payer")
            victim = self._spawn_extra_node(victim_key, "udt_zero01_victim")
            peer = self._spawn_extra_node(
                peer_key,
                "udt_zero01_peer",
                extra_config={
                    "fiber_standalone_watchtower_rpc_url": recorder.url,
                    "fiber_disable_built_in_watchtower": "true",
                },
            )
            victim.connect_peer(payer)
            victim.connect_peer(peer)
            time.sleep(1)

            ch_pv = self.open_channel(payer, victim, 400 * CKB, 0, udt=udt_script)
            ch_vp = self.open_channel(victim, peer, 200 * CKB, 0, udt=udt_script)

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

            # 锁定 victim <-> peer 全部代币余额于一笔经 victim 转发至 peer 的持单付款。
            payer_ch_before = get_channel(payer, ch_pv)
            payer_local_before = int(payer_ch_before["local_balance"], 16)
            victim_ch_pv_before = get_channel(victim, ch_pv)
            victim_pv_local_before = int(victim_ch_pv_before["local_balance"], 16)
            total_udt = int(get_channel(victim, ch_vp)["local_balance"], 16)
            assert total_udt == 300 * CKB, total_udt

            preimage_udt = self.generate_random_preimage()
            hash_udt = ckb_hash(preimage_udt)
            inv_udt = peer.get_client().new_invoice(
                {
                    "amount": hex(total_udt),
                    "currency": "Fibd",
                    "description": "udt-zero-01 all-in-flight htlc",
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

            victim_ckb_before_close, victim_udt_before_close = self._chain_balance(
                victim_key
            )
            _, peer_udt_before_close = self._chain_balance(peer_key)

            # 2. victim 强关 victim <-> peer，确认进入 Closed(WAITING_ONCHAIN_SETTLEMENT) 后暂停双端并推进 epoch。
            commit_tx_hash = self._force_close_and_wait_commit(victim, ch_vp)
            _wait_until(
                "victim enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
                lambda: _channel_state(victim, ch_vp)[0] == "Closed"
                and "WAITING_ONCHAIN_SETTLEMENT" in _channel_state(victim, ch_vp)[1],
                timeout=60,
            )
            _, commit_out, commit_data, _ = self._find_commitment_output(commit_tx_hash)
            commit_cap = int(commit_out["capacity"], 16)
            commit_udt = int.from_bytes(bytes.fromhex(commit_data[2:34]), "little")
            commit_args = bytes.fromhex(commit_out["lock"]["args"][2:])
            delay_epoch_since = int.from_bytes(commit_args[20:28], "little")
            assert commit_udt == total_udt, (commit_udt, total_udt)

            settlement_data, commit_body = self._match_recorded_settlement(
                recorder,
                ch_vp,
                commit_args,
                peer_settlement_pubkey,
                victim_settlement_pubkey,
            )
            tlc_idx, tlc_entry = next(
                (i, t)
                for i, t in enumerate(settlement_data["tlcs"])
                if t["payment_hash"] == hash_udt
            )
            assert int(settlement_data["local_amount"], 16) == 0
            assert int(settlement_data["remote_amount"], 16) == 0
            assert int(tlc_entry["payment_amount"], 16) == commit_udt
            assert commit_body[-72:-52] == blake160(victim_settlement_pubkey)
            assert commit_body[-36:-16] == blake160(peer_settlement_pubkey)

            peer.stop()
            victim.stop()
            ckb.generate_epochs("0x2", 0)

            # 3. 第一跳：承诺 cell 在 input[1]，仅解锁在途付款归零并从合法 0-UDT 后续 output[0] 扣减 1,000 Shannon 矿工费。
            fee1_outpoint, fee1_cap = self._pick_plain_ckb_cell(peer_key, 250 * CKB)
            step1_next_body = bytes([0]) + commit_body[-72:]
            step1_out0_cap = commit_cap - SMALL_FEE_DEDUCTION
            step1_out0_args = (
                commit_args[:36] + blake160(step1_next_body) + bytes([0x01, 0x01])
            )
            step1_out0 = {
                "capacity": hex(step1_out0_cap),
                "lock": {
                    "code_hash": COMMIT_LOCK_CODE_HASH,
                    "hash_type": "type",
                    "args": "0x" + step1_out0_args.hex(),
                },
                "type": udt_script,
            }
            step1_out1 = {
                "capacity": hex(UDT_PAYOUT_CAPACITY),
                "lock": self.get_account_script(peer_key),
                "type": udt_script,
            }
            step1_change_cap = (
                fee1_cap - UDT_PAYOUT_CAPACITY + SMALL_FEE_DEDUCTION - CRAFTED_TX_FEE
            )
            step1_out2 = {
                "capacity": hex(step1_change_cap),
                "lock": self.get_account_script(peer_key),
                "type": None,
            }
            step1_tx = build_signed_settlement_tx(
                cell_deps=resolve_settlement_cell_deps(ckb, include_udt=True),
                commitment_input={
                    "previous_output": {"tx_hash": commit_tx_hash, "index": "0x0"},
                    "since": hex(delay_epoch_since),
                },
                fee_input={"previous_output": fee1_outpoint, "since": "0x0"},
                fee_privkey=peer_key,
                outputs=[step1_out0, step1_out1, step1_out2],
                outputs_data=[
                    to_big_uint128_le_compatible(0),
                    to_big_uint128_le_compatible(commit_udt),
                    "0x",
                ],
                settlement_body=commit_body,
                unlocks=[
                    (tlc_idx, tlc_entry["local_key"], bytes.fromhex(preimage_udt[2:])),
                ],
                commitment_input_index=1,
            )
            step1_hash = ckb.send_transaction(step1_tx, "passthrough")
            self.Miner.miner_until_tx_committed(self.node, step1_hash, True)
            assert ckb.get_live_cell("0x0", step1_hash)["status"] == "live"

            # 4. 重启 victim 并重连 payer，验证原像转发与扣费 0-UDT 后续单元格追踪回收预留本币。
            victim.start(fnn_log_level=self.fnn_log_level, timeout=90)
            victim.connect_peer(payer)

            self.wait_payment_state(payer, hash_udt, "Success", timeout=120)
            payment_info = payer.get_client().get_payment({"payment_hash": hash_udt})
            assert payment_info["status"] == "Success", payment_info
            payment_fee = int(payment_info["fee"], 16)
            self.wait_channel_tlcs_settled(payer, ch_pv)
            self.wait_channel_tlcs_settled(victim, ch_pv)

            payer_ch_after = get_channel(payer, ch_pv)
            victim_ch_pv_after = get_channel(victim, ch_pv)
            assert payer_ch_after["state"]["state_name"] == "ChannelReady"
            assert victim_ch_pv_after["state"]["state_name"] == "ChannelReady"
            assert (
                payer_local_before - int(payer_ch_after["local_balance"], 16)
                == total_udt + payment_fee
            )
            assert (
                int(victim_ch_pv_after["local_balance"], 16) - victim_pv_local_before
                == total_udt + payment_fee
            )

            def _victim_step2():
                self._mine_pool_txs(1, timeout=1.5)
                tx, commit_idx = self._find_exact_spend_tx(
                    {"tx_hash": step1_hash, "index": "0x0"}
                )
                return (tx, commit_idx) if tx is not None else None

            step2_tx, step2_commit_idx = _wait_until(
                "victim watchtower settles fee-deducted 0-UDT successor via 0xFE",
                _victim_step2,
                timeout=60,
                interval=1.0,
            )
            step2_out0 = step2_tx["outputs"][0]
            step2_out0_cap = int(step2_out0["capacity"], 16)
            step2_out0_udt = int.from_bytes(
                bytes.fromhex(step2_tx["outputs_data"][0][2:34]), "little"
            )
            step2_out0_args = bytes.fromhex(step2_out0["lock"]["args"][2:])
            assert step2_out0["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            assert (
                len(step2_out0_args) == 58
                and step2_out0_args[:36] == commit_args[:36]
                and step2_out0_args[56] == 0x01
                and step2_out0_args[57] == 0x01
            )
            assert step2_out0["type"] == udt_script
            assert step2_out0_udt == 0
            assert step2_out0_cap >= 180 * CKB
            assert ckb.get_live_cell("0x0", step2_tx["hash"])["status"] == "live"

            step2_fee = self._tx_fee(step2_tx)
            victim_ckb_after, victim_udt_after = self._chain_balance(victim_key)
            assert (
                victim_ckb_after - victim_ckb_before_close
                == step1_out0_cap - step2_out0_cap - step2_fee
            ), (
                victim_ckb_after - victim_ckb_before_close,
                step1_out0_cap,
                step2_out0_cap,
                step2_fee,
            )
            assert victim_udt_after == victim_udt_before_close
            assert not _is_closed_without_waiting(victim, ch_vp)

            # 5. 第三跳：peer 结清 0xFF 完成双方全结清终态，验证 peer 余额守恒与 victim 关闭收口。
            peer_ckb_before_step3, _ = self._chain_balance(peer_key)
            step2_body = advance_settlement_witness_body(
                step2_tx["witnesses"][step2_commit_idx]
            )
            assert blake160(step2_body) == step2_out0_args[36:56]

            fee3_outpoint, fee3_cap = self._pick_plain_ckb_cell(peer_key, 100 * CKB)
            step3_tx = build_signed_settlement_tx(
                cell_deps=resolve_settlement_cell_deps(ckb, include_udt=True),
                commitment_input={
                    "previous_output": {"tx_hash": step2_tx["hash"], "index": "0x0"},
                    "since": "0x0",
                },
                fee_input={"previous_output": fee3_outpoint, "since": "0x0"},
                fee_privkey=peer_key,
                outputs=[
                    {
                        "capacity": hex(step2_out0_cap + fee3_cap - CRAFTED_TX_FEE),
                        "lock": self.get_account_script(peer_key),
                        "type": udt_script,
                    }
                ],
                outputs_data=[to_big_uint128_le_compatible(0)],
                settlement_body=step2_body,
                unlocks=[(0xFF, peer_settlement_privkey, None)],
                commitment_input_index=0,
            )
            step3_hash = ckb.send_transaction(step3_tx, "passthrough")
            self.Miner.miner_until_tx_committed(self.node, step3_hash, True)

            peer_ckb_after, peer_udt_after = self._chain_balance(peer_key)
            assert (
                peer_ckb_after - peer_ckb_before_step3
                == step2_out0_cap - CRAFTED_TX_FEE
            )
            assert peer_udt_after - peer_udt_before_close == commit_udt

            _wait_until(
                "victim clears WAITING_ONCHAIN_SETTLEMENT after final 0xFF settlement",
                lambda: _is_closed_without_waiting(victim, ch_vp),
                timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
                interval=2.0,
            )
        finally:
            recorder.stop()

    # TEST-MAP: UDT-ZERO-02
    def test_fee_deducted_zero_udt_htlc_successor_keeps_waiting_until_settled(self):
        """
        1. 搭建两跳 victim <-> peer 代币通道，使全部 300 UDT 锁定在 victim 发往 peer 的在途持单付款中；victim 强关并确认后暂停双端、转空 victim 钱包纯本币手续费单元格并推进 epoch。
        2. 外部构造第一跳合法 HTLC 原像解锁交易（承诺单元格位于 input[0]），将剩余代币清零并从合法 0-UDT 后续单元格 output[0] 直接扣除整笔 100,000 Shannon（0.001 CKB）矿工费后上链确认。
        3. 以默认内置瞭望塔重启 victim，确认付款先通过链上原像对账为 Success 而 step1_tx:0 因暂缺手续费单元格仍保持 live，随后等待超过 325s（完整一轮关闭检查周期），断言 victim 持续保持 Closed(WAITING_ONCHAIN_SETTLEMENT) 不提前误判完成。
        4. 向 victim 钱包补充 300 CKB 手续费单元格，验证 victim 自动追踪扣费后的 0-UDT 后续单元格并精确收回己方预留本币，随后 peer 完成第三跳终态结算且 victim 在 420s 内清除 WAITING_ONCHAIN_SETTLEMENT 收口为 Closed。
        """
        # 1. 拓扑：victim (未修改 fnn) <-> peer (WatchtowerRpcRecorder) 代币通道。
        ckb = self.node.getClient()
        udt_script = self.get_account_udt_script(self.fiber1.account_private)
        recorder = WatchtowerRpcRecorder()
        recorder.start()
        try:
            victim_key = self.generate_account(
                2000, self.fiber1.account_private, 1000 * CKB
            )
            peer_key = self.generate_account(2000)

            victim = self._spawn_extra_node(victim_key, "udt_zero02_victim")
            peer = self._spawn_extra_node(
                peer_key,
                "udt_zero02_peer",
                extra_config={
                    "fiber_standalone_watchtower_rpc_url": recorder.url,
                    "fiber_disable_built_in_watchtower": "true",
                },
            )
            victim.connect_peer(peer)
            time.sleep(1)

            ch_vp = self.open_channel(victim, peer, 200 * CKB, 0, udt=udt_script)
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

            total_udt = int(get_channel(victim, ch_vp)["local_balance"], 16)
            assert total_udt == 300 * CKB, total_udt

            preimage_udt = self.generate_random_preimage()
            hash_udt = ckb_hash(preimage_udt)
            inv_udt = peer.get_client().new_invoice(
                {
                    "amount": hex(total_udt),
                    "currency": "Fibd",
                    "description": "udt-zero-02 live holdback htlc",
                    "payment_hash": hash_udt,
                    "udt_type_script": udt_script,
                    "final_expiry_delta": hex(SHORT_FINAL_EXPIRY_DELTA_MS),
                }
            )
            victim.get_client().send_payment({"invoice": inv_udt["invoice_address"]})
            self.wait_payment_state(victim, hash_udt, "Inflight")
            self.wait_invoice_state(peer, hash_udt, "Received")

            _, peer_udt_before_close = self._chain_balance(peer_key)

            commit_tx_hash = self._force_close_and_wait_commit(victim, ch_vp)
            _wait_until(
                "victim enters Closed(WAITING_ONCHAIN_SETTLEMENT)",
                lambda: _channel_state(victim, ch_vp)[0] == "Closed"
                and "WAITING_ONCHAIN_SETTLEMENT" in _channel_state(victim, ch_vp)[1],
                timeout=60,
            )
            _, commit_out, commit_data, _ = self._find_commitment_output(commit_tx_hash)
            commit_cap = int(commit_out["capacity"], 16)
            commit_udt = int.from_bytes(bytes.fromhex(commit_data[2:34]), "little")
            commit_args = bytes.fromhex(commit_out["lock"]["args"][2:])
            delay_epoch_since = int.from_bytes(commit_args[20:28], "little")
            assert commit_udt == total_udt

            settlement_data, commit_body = self._match_recorded_settlement(
                recorder,
                ch_vp,
                commit_args,
                peer_settlement_pubkey,
                victim_settlement_pubkey,
            )
            tlc_idx, tlc_entry = next(
                (i, t)
                for i, t in enumerate(settlement_data["tlcs"])
                if t["payment_hash"] == hash_udt
            )
            assert int(settlement_data["local_amount"], 16) == 0
            assert int(settlement_data["remote_amount"], 16) == 0
            assert int(tlc_entry["payment_amount"], 16) == commit_udt

            peer.stop()
            victim.stop()
            self._drain_plain_ckb_cells(victim_key, self.account1_private_key)
            ckb.generate_epochs("0x2", 0)

            # 2. 第一跳：承诺 cell 在 input[0]，仅解锁在途付款归零并从合法 0-UDT 后续 output[0] 扣除整笔 100,000 Shannon 矿工费。
            fee1_outpoint, fee1_cap = self._pick_plain_ckb_cell(peer_key, 250 * CKB)
            step1_next_body = bytes([0]) + commit_body[-72:]
            step1_out0_cap = commit_cap - FULL_FEE_DEDUCTION
            step1_out0_args = (
                commit_args[:36] + blake160(step1_next_body) + bytes([0x01, 0x01])
            )
            step1_out0 = {
                "capacity": hex(step1_out0_cap),
                "lock": {
                    "code_hash": COMMIT_LOCK_CODE_HASH,
                    "hash_type": "type",
                    "args": "0x" + step1_out0_args.hex(),
                },
                "type": udt_script,
            }
            step1_out1 = {
                "capacity": hex(UDT_PAYOUT_CAPACITY),
                "lock": self.get_account_script(peer_key),
                "type": udt_script,
            }
            step1_out2 = {
                "capacity": hex(fee1_cap - UDT_PAYOUT_CAPACITY),
                "lock": self.get_account_script(peer_key),
                "type": None,
            }
            step1_tx = build_signed_settlement_tx(
                cell_deps=resolve_settlement_cell_deps(ckb, include_udt=True),
                commitment_input={
                    "previous_output": {"tx_hash": commit_tx_hash, "index": "0x0"},
                    "since": hex(delay_epoch_since),
                },
                fee_input={"previous_output": fee1_outpoint, "since": "0x0"},
                fee_privkey=peer_key,
                outputs=[step1_out0, step1_out1, step1_out2],
                outputs_data=[
                    to_big_uint128_le_compatible(0),
                    to_big_uint128_le_compatible(commit_udt),
                    "0x",
                ],
                settlement_body=commit_body,
                unlocks=[
                    (tlc_idx, tlc_entry["local_key"], bytes.fromhex(preimage_udt[2:])),
                ],
                commitment_input_index=0,
            )
            step1_hash = ckb.send_transaction(step1_tx, "passthrough")
            self.Miner.miner_until_tx_committed(self.node, step1_hash, True)
            assert ckb.get_live_cell("0x0", step1_hash)["status"] == "live"

            # 3. 以默认配置重启 victim：原像对账使付款变为 Success，但钱包暂缺手续费单元格令 step1_tx:0 保持 live；
            #    跨越完整一轮 325s 关闭检查周期，验证绝不提前清除 WAITING_ONCHAIN_SETTLEMENT。
            victim.start(fnn_log_level=self.fnn_log_level, timeout=90)
            self.wait_payment_state(victim, hash_udt, "Success", timeout=120)

            hold_deadline = time.monotonic() + LIVE_HOLD_CHECK_WINDOW_SECONDS
            while time.monotonic() < hold_deadline:
                state_name, state_flags, _ = _channel_state(victim, ch_vp)
                assert state_name == "Closed", (state_name, state_flags)
                assert "WAITING_ONCHAIN_SETTLEMENT" in state_flags, (
                    "fee-deducted 0-UDT HTLC successor must not prematurely clear "
                    f"WAITING_ONCHAIN_SETTLEMENT while live: {state_flags}"
                )
                assert ckb.get_live_cell("0x0", step1_hash)["status"] == "live"
                time.sleep(5)

            # 4. 向 victim 钱包补充 300 CKB 手续费单元格，验证无需重启即自动追踪扣费 0-UDT 后续单元格取回预留本币，并于第三跳后收口。
            victim_ckb_before_topup, victim_udt_before_topup = self._chain_balance(
                victim_key
            )
            self.faucet(victim_key, 300)

            def _victim_step2():
                self._mine_pool_txs(1, timeout=1.5)
                tx, commit_idx = self._find_exact_spend_tx(
                    {"tx_hash": step1_hash, "index": "0x0"}
                )
                return (tx, commit_idx) if tx is not None else None

            step2_tx, step2_commit_idx = _wait_until(
                "victim watchtower settles fee-deducted 0-UDT successor after fee top-up",
                _victim_step2,
                timeout=60,
                interval=1.0,
            )
            step2_out0 = step2_tx["outputs"][0]
            step2_out0_cap = int(step2_out0["capacity"], 16)
            step2_out0_udt = int.from_bytes(
                bytes.fromhex(step2_tx["outputs_data"][0][2:34]), "little"
            )
            step2_out0_args = bytes.fromhex(step2_out0["lock"]["args"][2:])
            assert step2_out0["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            assert (
                len(step2_out0_args) == 58
                and step2_out0_args[:36] == commit_args[:36]
                and step2_out0_args[56] == 0x01
                and step2_out0_args[57] == 0x01
            )
            assert step2_out0["type"] == udt_script
            assert step2_out0_udt == 0
            assert step2_out0_cap >= 180 * CKB

            step2_fee = self._tx_fee(step2_tx)
            victim_ckb_after, victim_udt_after = self._chain_balance(victim_key)
            assert (
                victim_ckb_after - victim_ckb_before_topup
                == 300 * CKB + step1_out0_cap - step2_out0_cap - step2_fee
            ), (
                victim_ckb_after - victim_ckb_before_topup,
                step1_out0_cap,
                step2_out0_cap,
                step2_fee,
            )
            assert victim_udt_after == victim_udt_before_topup

            peer_ckb_before_step3, _ = self._chain_balance(peer_key)
            step2_body = advance_settlement_witness_body(
                step2_tx["witnesses"][step2_commit_idx]
            )
            assert blake160(step2_body) == step2_out0_args[36:56]

            fee3_outpoint, fee3_cap = self._pick_plain_ckb_cell(peer_key, 100 * CKB)
            step3_tx = build_signed_settlement_tx(
                cell_deps=resolve_settlement_cell_deps(ckb, include_udt=True),
                commitment_input={
                    "previous_output": {"tx_hash": step2_tx["hash"], "index": "0x0"},
                    "since": "0x0",
                },
                fee_input={"previous_output": fee3_outpoint, "since": "0x0"},
                fee_privkey=peer_key,
                outputs=[
                    {
                        "capacity": hex(step2_out0_cap + fee3_cap - CRAFTED_TX_FEE),
                        "lock": self.get_account_script(peer_key),
                        "type": udt_script,
                    }
                ],
                outputs_data=[to_big_uint128_le_compatible(0)],
                settlement_body=step2_body,
                unlocks=[(0xFF, peer_settlement_privkey, None)],
                commitment_input_index=0,
            )
            step3_hash = ckb.send_transaction(step3_tx, "passthrough")
            self.Miner.miner_until_tx_committed(self.node, step3_hash, True)

            peer_ckb_after, peer_udt_after = self._chain_balance(peer_key)
            assert (
                peer_ckb_after - peer_ckb_before_step3
                == step2_out0_cap - CRAFTED_TX_FEE
            )
            assert peer_udt_after - peer_udt_before_close == commit_udt

            _wait_until(
                "victim clears WAITING_ONCHAIN_SETTLEMENT after final 0xFF settlement",
                lambda: _is_closed_without_waiting(victim, ch_vp),
                timeout=LOCAL_SETTLEMENT_CLOSE_TIMEOUT,
                interval=2.0,
            )
        finally:
            recorder.stop()
