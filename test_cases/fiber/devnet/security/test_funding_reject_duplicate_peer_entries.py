"""
Fiber PR #1850 (`fix(funding): reject duplicate peer transaction entries`):
black-box devnet regression tests verifying that an unmodified stock `fnn`
node rejects peer `TxUpdate` messages containing duplicate input outpoints,
duplicate `cell_deps`, or duplicate `header_deps` before issuing any on-chain
`get_live_cell` query or counting funding contributions, while allowing the
valid same-outpoint / different-`dep_type` `cell_deps` boundary.
"""

import copy
import hashlib
import re
import struct
import time

from framework.attack_fnn import requires_attack_fnn_v011
from framework.basic_fiber import FiberTest, XUDT_TX_HASH
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.fiber_rpc import FiberRPCClient
from framework.helper.udt_contract import UdtContract, issue_udt_tx
from framework.p2p_peer import P2pPeer, WILDCARD_CHANNEL_ID
from framework.test_fiber import Fiber, FiberConfigPath
from framework.util import generate_account_privakey, to_big_uint128_le_compatible

CKB = 100000000
SECP256K1_BLAKE160_CODE_HASH = (
    "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8"
)
INVALID_PEER_FUNDING_TX_DETAIL = "Peer sent us an invalid funding tx"
PUBLIC_TX_ABORT_PAYLOAD = "Funding aborted"
MAX_FUNDING_TX_BYTES = 133120
DEFAULT_FUNDING_FEE_RATE = 1000

_HASH_TYPE_BYTES = {
    "data": 0,
    "type": 1,
    "data1": 2,
    "data2": 4,
}
_DEP_TYPE_BYTES = {
    "code": 0,
    "dep_group": 1,
}


def _hex_bytes(value: str) -> bytes:
    raw = value[2:] if value.startswith(("0x", "0X")) else value
    return bytes.fromhex(raw)


def _mol_fixvec(items: list[bytes]) -> bytes:
    return struct.pack("<I", len(items)) + b"".join(items)


def _mol_bytes(raw: bytes) -> bytes:
    return struct.pack("<I", len(raw)) + raw


def _mol_table_or_dynvec(items: list[bytes]) -> bytes:
    if not items:
        return struct.pack("<I", 4)
    header_size = 4 + 4 * len(items)
    offsets = []
    pos = header_size
    for item in items:
        offsets.append(struct.pack("<I", pos))
        pos += len(item)
    return struct.pack("<I", pos) + b"".join(offsets) + b"".join(items)


def _mol_out_point(out_point: dict) -> bytes:
    return _hex_bytes(out_point["tx_hash"]) + struct.pack(
        "<I", int(out_point["index"], 16)
    )


def _mol_script(script: dict) -> bytes:
    return _mol_table_or_dynvec(
        [
            _hex_bytes(script["code_hash"]),
            bytes([_HASH_TYPE_BYTES[script["hash_type"]]]),
            _mol_bytes(_hex_bytes(script["args"])),
        ]
    )


def _mol_raw_tx(tx: dict) -> bytes:
    version = struct.pack("<I", int(tx["version"], 16))
    cell_deps = _mol_fixvec(
        [
            _mol_out_point(dep["out_point"]) + bytes([_DEP_TYPE_BYTES[dep["dep_type"]]])
            for dep in tx["cell_deps"]
        ]
    )
    header_deps = _mol_fixvec([_hex_bytes(h) for h in tx["header_deps"]])
    inputs = _mol_fixvec(
        [
            struct.pack("<Q", int(inp["since"], 16))
            + _mol_out_point(inp["previous_output"])
            for inp in tx["inputs"]
        ]
    )
    outputs = _mol_table_or_dynvec(
        [
            _mol_table_or_dynvec(
                [
                    struct.pack("<Q", int(out["capacity"], 16)),
                    _mol_script(out["lock"]),
                    _mol_script(out["type"]) if out.get("type") else b"",
                ]
            )
            for out in tx["outputs"]
        ]
    )
    outputs_data = _mol_table_or_dynvec(
        [_mol_bytes(_hex_bytes(data)) for data in tx["outputs_data"]]
    )
    return _mol_table_or_dynvec(
        [version, cell_deps, header_deps, inputs, outputs, outputs_data]
    )


def _ckb_tx_serialized_size_in_block(tx: dict) -> int:
    raw = _mol_raw_tx(tx)
    witnesses = _mol_table_or_dynvec(
        [_mol_bytes(_hex_bytes(w)) for w in tx.get("witnesses", [])]
    )
    packed_tx = _mol_table_or_dynvec([raw, witnesses])
    return len(packed_tx) + 4


def _ckb_raw_tx_hash(tx: dict) -> str:
    raw = _mol_raw_tx(tx)
    digest = hashlib.blake2b(
        raw, digest_size=32, person=b"ckb-default-hash"
    ).hexdigest()
    return f"0x{digest}"


def _required_ckb_fee(size_in_block: int, fee_rate: int) -> int:
    return (size_in_block * fee_rate + 999) // 1000


def _adjust_change_for_added_bytes(
    tx: dict,
    baseline_tx: dict,
    fee_rate: int = DEFAULT_FUNDING_FEE_RATE,
    change_index: int = 1,
) -> dict:
    """Deduct any incremental byte fee from the change output while keeping >= 61 CKB."""
    base_size = _ckb_tx_serialized_size_in_block(baseline_tx)
    new_size = _ckb_tx_serialized_size_in_block(tx)
    assert (
        new_size < MAX_FUNDING_TX_BYTES
    ), f"forged tx serialized size {new_size} exceeds limit {MAX_FUNDING_TX_BYTES}"
    base_fee = _required_ckb_fee(base_size, fee_rate)
    new_fee = _required_ckb_fee(new_size, fee_rate)
    fee_delta = max(0, new_fee - base_fee)
    change_cap = int(tx["outputs"][change_index]["capacity"], 16)
    updated_cap = change_cap - fee_delta
    assert (
        updated_cap >= 61 * CKB
    ), f"change output capacity {updated_cap} fell below 61 CKB after fee delta {fee_delta}"
    tx["outputs"][change_index]["capacity"] = hex(updated_cap)
    return tx


@requires_attack_fnn_v011
class TestFundingRejectDuplicatePeerEntries(FiberTest):
    """Black-box regressions for Fiber PR #1850 using unmodified stock victim + p2p-tap-v0.11.0."""

    # Dedicated ports isolated from the default devnet suite.
    ckb_rpc_port = 18114
    ckb_p2p_port = 18125
    fiber1_rpc_port = 18228
    fiber1_p2p_port = 18227
    fiber2_rpc_port = 18229
    fiber2_p2p_port = 18230
    extra_fiber_rpc_port = 18251
    extra_fiber_p2p_port = 18402
    fnn_log_level = "debug"

    # Monotonic across test methods so no node reuses a P2P port still in Linux TIME_WAIT
    # (tentacle 0.7.8 disables SO_REUSEADDR by default on listening sockets).
    _next_port_offset = 0

    victim_proxy: CkbRpcProxy

    def setup_method(self, method):
        self.did_pass = None
        self.beginNum = hex(self.node.getClient().get_tip_block_number())
        self.fibers = []
        self.new_fibers = []

        self.udtContract = UdtContract(XUDT_TX_HASH, 0)
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()

        self.node.getClient().clear_tx_pool()
        for _ in range(5):
            self.Miner.miner_with_version(self.node, "0x0")
        self.node.start_miner()

        self.victim_proxy = CkbRpcProxy(self.node.rpcUrl)
        self.victim_proxy.start()

        self._base_udt_config = {
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }
        self.logger.debug("Setting up method: %s", method.__name__)

    def teardown_method(self, method):
        try:
            super().teardown_method(method)
        finally:
            proxy = getattr(self, "victim_proxy", None)
            if proxy is not None:
                proxy.stop()

    def _start_node(
        self,
        role: str,
        private_key: str,
        *,
        fiber_version: FiberConfigPath,
        ckb_rpc_url: str,
        extra_config: dict | None = None,
    ) -> Fiber:
        idx = type(self)._next_port_offset
        type(self)._next_port_offset += 1
        rpc_port = str(self.extra_fiber_rpc_port + idx)
        p2p_port = str(self.extra_fiber_p2p_port + idx)
        fiber = Fiber.init_by_port(
            fiber_version,
            private_key,
            f"fiber/{role}_{idx}",
            rpc_port,
            p2p_port,
        )
        config = {
            "ckb_rpc_url": ckb_rpc_url,
            **self._base_udt_config,
            **(extra_config or {}),
        }
        fiber.prepare(update_config=config)
        fiber.start(fnn_log_level=self.fnn_log_level)
        self.fibers.append(fiber)
        return fiber

    def _single_try_client(self, fiber: Fiber, timeout: float = 10.0) -> FiberRPCClient:
        return FiberRPCClient(
            f"http://127.0.0.1:{fiber.rpc_port}",
            try_count=1,
            timeout=timeout,
        )

    def _connect_peer_bidirectional(
        self, initiator: Fiber, acceptor: Fiber, timeout: float = 30.0
    ):
        """Connect initiator -> acceptor outbound and wait until both peer tables converge."""
        initiator.connect_peer(acceptor)
        initiator_pubkey = initiator.get_pubkey()
        acceptor_pubkey = acceptor.get_pubkey()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            init_peers = {
                p.get("pubkey")
                for p in (
                    self._single_try_client(initiator).list_peers().get("peers") or []
                )
            }
            acc_peers = {
                p.get("pubkey")
                for p in (
                    self._single_try_client(acceptor).list_peers().get("peers") or []
                )
            }
            if acceptor_pubkey in init_peers and initiator_pubkey in acc_peers:
                return
            time.sleep(0.3)
        raise TimeoutError(
            f"bidirectional peer connection {initiator.tmp_path} -> {acceptor.tmp_path} "
            f"did not converge within {timeout}s"
        )

    def _restart_fiber(self, fiber: Fiber, timeout: float = 120.0):
        # Graceful stop flushes RocksDB and waits for store/LOCK release before restart.
        fiber.stop()
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=timeout)
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            try:
                self._single_try_client(fiber, timeout=5.0).node_info()
                return
            except Exception as exc:
                last_err = exc
                time.sleep(0.5)
        raise TimeoutError(
            f"restarted fiber {fiber.tmp_path} RPC did not recover in {timeout}s: {last_err}"
        )

    def _account_live_cells(self, private_key: str) -> list[dict]:
        account = self.Ckb_cli.util_key_info_by_private_key(private_key)
        result = self.node.getClient().get_cells(
            {
                "script": {
                    "code_hash": SECP256K1_BLAKE160_CODE_HASH,
                    "hash_type": "type",
                    "args": account["lock_arg"],
                },
                "script_type": "lock",
            },
            "asc",
            "0x64",
            None,
        )
        return list(result.get("objects") or [])

    def _wait_channel_entry(
        self,
        fiber: Fiber,
        channel_id: str,
        *,
        only_pending: bool = False,
        include_closed: bool = False,
        expected_state: str | None = None,
        expected_flags: str | None = None,
        timeout: float = 30.0,
    ) -> dict:
        deadline = time.monotonic() + timeout
        last_channels = []
        while time.monotonic() < deadline:
            try:
                params = {}
                if only_pending:
                    params["only_pending"] = True
                if include_closed:
                    params["include_closed"] = True
                resp = self._single_try_client(fiber).list_channels(params)
                last_channels = resp.get("channels") or []
            except Exception:
                time.sleep(0.5)
                continue
            for ch in last_channels:
                if ch.get("channel_id") != channel_id:
                    continue
                state = ch.get("state") or {}
                if expected_state and state.get("state_name") != expected_state:
                    continue
                if expected_flags and state.get("state_flags") != expected_flags:
                    continue
                return ch
            time.sleep(0.3)
        raise TimeoutError(
            f"channel {channel_id} (state={expected_state}, flags={expected_flags}, "
            f"only_pending={only_pending}) not found on {fiber.tmp_path}; "
            f"last={last_channels}"
        )

    def _wait_settled_failed_opening(
        self,
        fiber: Fiber,
        channel_id: str,
        *,
        timeout: float = 30.0,
    ) -> dict:
        """Wait until ``on_channel_actor_stopped`` has removed ``ChannelActorState``
        (absent from ``include_closed=True``) and the persisted ``ChannelOpenRecord``
        is visible in ``only_pending=True`` as ``Closed/FUNDING_ABORTED`` with
        non-empty ``failure_detail``."""
        deadline = time.monotonic() + timeout
        last_actor = None
        last_pending = None
        while time.monotonic() < deadline:
            try:
                client = self._single_try_client(fiber)
                actor_channels = (
                    client.list_channels({"include_closed": True}).get("channels") or []
                )
                pending_channels = (
                    client.list_channels({"only_pending": True}).get("channels") or []
                )
            except Exception:
                time.sleep(0.5)
                continue
            last_actor = next(
                (ch for ch in actor_channels if ch.get("channel_id") == channel_id),
                None,
            )
            last_pending = next(
                (ch for ch in pending_channels if ch.get("channel_id") == channel_id),
                None,
            )
            if last_actor is None and last_pending is not None:
                state = last_pending.get("state") or {}
                if (
                    state.get("state_name") == "Closed"
                    and state.get("state_flags") == "FUNDING_ABORTED"
                    and (last_pending.get("failure_detail") or "")
                ):
                    return last_pending
            time.sleep(0.3)
        raise TimeoutError(
            f"channel {channel_id} did not settle to persisted failed opening on "
            f"{fiber.tmp_path} within {timeout}s; "
            f"include_closed={last_actor}, only_pending={last_pending}"
        )

    def _wait_both_channel_ready(
        self,
        initiator: Fiber,
        acceptor: Fiber,
        channel_id: str | None = None,
        *,
        existing_ids: set[str] | None = None,
        timeout: float = 120.0,
    ) -> str:
        existing_ids = set(existing_ids or ())
        deadline = time.monotonic() + timeout
        resolved_id = channel_id
        while time.monotonic() < deadline:
            init_channels = self._single_try_client(initiator).list_channels(
                {"pubkey": acceptor.get_pubkey()}
            )["channels"]
            acc_channels = self._single_try_client(acceptor).list_channels(
                {"pubkey": initiator.get_pubkey()}
            )["channels"]
            init_ready = {
                ch["channel_id"]: ch
                for ch in init_channels
                if ch["state"]["state_name"] == "ChannelReady"
                and ch["channel_id"] not in existing_ids
            }
            acc_ready = {
                ch["channel_id"]: ch
                for ch in acc_channels
                if ch["state"]["state_name"] == "ChannelReady"
                and ch["channel_id"] not in existing_ids
            }
            if resolved_id is not None:
                if resolved_id in init_ready and resolved_id in acc_ready:
                    return resolved_id
            else:
                common = set(init_ready).intersection(acc_ready)
                if common:
                    return next(iter(common))
            time.sleep(1.0)
        raise TimeoutError(
            f"recovery channel did not reach ChannelReady on both peers within {timeout}s"
        )

    @staticmethod
    def _matching_get_live_cell_calls(
        requests: list[dict], target_outpoints: list[dict]
    ) -> list[dict]:
        targets = {(op["tx_hash"], int(op["index"], 16)) for op in target_outpoints}
        matched = []
        for req in requests:
            if req.get("method") != "get_live_cell":
                continue
            params = req.get("params") or []
            if len(params) < 2 or not isinstance(params[0], dict):
                continue
            out_point = params[0]
            with_data = params[1]
            if with_data is not True:
                continue
            key = (out_point.get("tx_hash"), int(out_point.get("index", "0x0"), 16))
            if key in targets:
                matched.append(req)
        return matched

    def _assert_no_broadcast(self, window_requests: list[dict], forged_tx_hash: str):
        send_tx_calls = [
            req for req in window_requests if req.get("method") == "send_transaction"
        ]
        assert send_tx_calls == [], (
            f"victim unexpectedly called send_transaction during rejection window: "
            f"{send_tx_calls}"
        )
        pool = self.node.getClient().get_raw_tx_pool()
        assert forged_tx_hash not in (
            pool.get("pending") or []
        ), f"forged tx {forged_tx_hash} found in pending tx pool"
        assert forged_tx_hash not in (
            pool.get("proposed") or []
        ), f"forged tx {forged_tx_hash} found in proposed tx pool"
        tx_info = self.node.getClient().get_transaction(forged_tx_hash)
        assert tx_info is None or (
            tx_info.get("transaction") is None
            and (tx_info.get("tx_status") or {}).get("status") == "unknown"
        ), f"forged tx {forged_tx_hash} unexpectedly exists on CKB node: {tx_info}"

    def _assert_live_cells_unspent(
        self,
        outpoints: list[dict],
        expected_capacities: list[int],
        expected_data_hex: list[str] | None = None,
    ):
        ckb = self.node.getClient()
        for idx, (op, cap) in enumerate(zip(outpoints, expected_capacities)):
            res = ckb.get_live_cell(op["index"], op["tx_hash"], True)
            assert res["status"] == "live", f"cell {op} is no longer live: {res}"
            actual_cap = int(res["cell"]["output"]["capacity"], 16)
            assert (
                actual_cap == cap
            ), f"cell {op} capacity changed: {actual_cap} != {cap}"
            if expected_data_hex is not None:
                actual_data = res["cell"]["data"]["content"]
                assert (
                    actual_data == expected_data_hex[idx]
                ), f"cell {op} data changed: {actual_data} != {expected_data_hex[idx]}"

    def _assert_dual_side_rejected(
        self,
        victim: Fiber,
        attacker: Fiber,
        peer: P2pPeer,
        channel_id: str,
        proxy_cursor: int,
        target_outpoints: list[dict],
        forged_tx_hash: str,
    ):
        """Assert both victim and attacker outcomes before any recovery opening."""
        victim_failed = self._wait_settled_failed_opening(
            victim,
            channel_id,
            timeout=30.0,
        )
        window_requests = self.victim_proxy.recorded_requests(since=proxy_cursor)

        # Victim assertions: zero target get_live_cell(with_data=true), zero broadcast,
        # exact persisted local failure_detail, no funding outpoint.
        live_cell_hits = self._matching_get_live_cell_calls(
            window_requests, target_outpoints
        )
        assert live_cell_hits == [], (
            f"victim queried get_live_cell(with_data=true) for duplicate entry: "
            f"{live_cell_hits}"
        )
        self._assert_no_broadcast(window_requests, forged_tx_hash)
        assert victim_failed.get("channel_outpoint") is None
        assert victim_failed.get("failure_detail") == INVALID_PEER_FUNDING_TX_DETAIL

        # Attacker assertions: wire TxAbort payload exact, no advancing/signing messages,
        # actor transitions to Closed/FUNDING_ABORTED without leaked local diagnostics.
        delivered_aborts = peer.wait_deliver_messages("TxAbort", count=1, timeout=15)
        abort_msg = delivered_aborts[0]
        assert abort_msg.get("channel_id") == channel_id
        assert abort_msg.get("abort_message") == PUBLIC_TX_ABORT_PAYLOAD

        unexpected_advance = peer.take(
            ("TxCompleteV2", "CommitmentSignedV2", "TxSignatures")
        )
        assert unexpected_advance == [], (
            f"attacker unexpectedly received advancing/signing messages: "
            f"{unexpected_advance}"
        )

        attacker_failed = self._wait_settled_failed_opening(
            attacker,
            channel_id,
            timeout=30.0,
        )
        assert attacker_failed.get("channel_outpoint") is None
        attacker_detail = attacker_failed.get("failure_detail") or ""
        pattern = (
            rf"^\[Channel Hash256\({re.escape(channel_id)}\)\] "
            rf"Received TxAbort from peer during state .+?: "
            rf"{re.escape(PUBLIC_TX_ABORT_PAYLOAD)}$"
        )
        assert re.match(
            pattern, attacker_detail
        ), f"attacker failure_detail mismatch: {attacker_detail!r}"
        assert INVALID_PEER_FUNDING_TX_DETAIL not in attacker_detail

    # TEST-MAP: FDUP-01
    def test_reject_duplicate_ckb_peer_inputs_same_and_different_since(self):
        """
        1. 搭建 attacker(两枚 220 CKB cell)、独占代理的未修改 victim 与 healthy_peer；
        2. 两次独立开通中 attacker 发起 300 CKB 通道，扣留首轮合法 TxUpdate，分别将 inputs[1]
           替换为 inputs[0] 副本（变体 A 同 since=0x0；变体 B 不同 since=0x1）经 P2P 注入；
        3. 双端核对：victim 代理窗口内目标输入 get_live_cell(with_data=true) 与 send_transaction
           均为 0，30 秒内记录精确本地失败详情；attacker 未收推进/签名消息，收到精确
           "Funding aborted" 的 TxAbort 并转为 Closed/FUNDING_ABORTED，原输入仍 live；
        4. 同进程内 victim 与 healthy_peer 正常建成新 CKB 通道，随后重启 victim 验证两次失败记录持久化。
        """
        # 拓扑: attacker (p2p-tap-v0.11.0) <-> victim (current/fnn + CkbRpcProxy) <-> healthy_peer (current/fnn)

        # 1. 准备精确 UTXO 并启动三台节点（victim 独占只读 CkbRpcProxy）。
        victim_priv = self.generate_account(1000)
        healthy_priv = self.generate_account(1000)
        attacker_priv = generate_account_privakey()
        self.faucet(attacker_priv, 220)
        self.faucet(attacker_priv, 220)
        attacker_cells = self._account_live_cells(attacker_priv)
        assert len(attacker_cells) == 2
        attacker_outpoints = [cell["out_point"] for cell in attacker_cells]

        victim = self._start_node(
            "victim",
            victim_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.victim_proxy.url,
        )
        healthy_peer = self._start_node(
            "healthy",
            healthy_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        attacker = self._start_node(
            "attacker",
            attacker_priv,
            fiber_version=FiberConfigPath.ATTACK_P2P_V011_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        peer = P2pPeer(attacker)
        # Initiate outbound from victim so victim's listening P2P port never holds
        # inbound TIME_WAIT sockets when victim restarts in-place.
        self._connect_peer_bidirectional(victim, attacker)
        self._connect_peer_bidirectional(victim, healthy_peer)

        failed_channel_ids = []

        # 2-3. 依次执行变体 A（同 since=0x0）与变体 B（不同 since=0x1）两次独立开通与双端断言。
        for variant_since in ("0x0", "0x1"):
            peer.intercept(
                WILDCARD_CHANNEL_ID,
                hold_out=["TxUpdate"],
                capture_in=[
                    "TxAbort",
                    "TxCompleteV2",
                    "CommitmentSignedV2",
                    "TxSignatures",
                ],
            )
            attacker.get_client().open_channel(
                {
                    "pubkey": victim.get_pubkey(),
                    "funding_amount": hex(300 * CKB),
                    "public": True,
                }
            )
            held = peer.wait_held("TxUpdate", timeout=30)
            held_msg = held[0]
            final_channel_id = held_msg["channel_id"]
            baseline_tx = held_msg["tx"]
            assert baseline_tx is not None
            assert len(baseline_tx["inputs"]) == 2
            assert int(baseline_tx["outputs"][0]["capacity"], 16) == 300 * CKB
            assert int(baseline_tx["outputs"][1]["capacity"], 16) >= 61 * CKB

            # 注入前公开屏障：确认双方映射到同一最终 channel_id 且处于可中止状态。
            self._wait_channel_entry(
                victim,
                final_channel_id,
                expected_state="NegotiatingFunding",
                timeout=30.0,
            )
            self._wait_channel_entry(
                attacker,
                final_channel_id,
                expected_state="CollaboratingFundingTx",
                timeout=30.0,
            )

            forged_tx = copy.deepcopy(baseline_tx)
            dup_input = copy.deepcopy(forged_tx["inputs"][0])
            dup_input["since"] = variant_since
            forged_tx["inputs"][1] = dup_input
            assert _ckb_tx_serialized_size_in_block(
                forged_tx
            ) == _ckb_tx_serialized_size_in_block(baseline_tx)
            forged_tx_hash = _ckb_raw_tx_hash(forged_tx)
            target_outpoint = forged_tx["inputs"][0]["previous_output"]

            proxy_cursor = self.victim_proxy.request_cursor()
            peer.send_tx_update(final_channel_id, forged_tx)

            self._assert_dual_side_rejected(
                victim,
                attacker,
                peer,
                final_channel_id,
                proxy_cursor,
                [target_outpoint],
                forged_tx_hash,
            )
            self._assert_live_cells_unspent(attacker_outpoints, [220 * CKB, 220 * CKB])
            peer.clear_intercept(WILDCARD_CHANNEL_ID)
            failed_channel_ids.append(final_channel_id)

        # 4. 同进程内 victim 与 healthy_peer 正常新建 CKB 通道，随后重启 victim 复查两次失败记录持久化。
        victim.get_client().open_channel(
            {
                "pubkey": healthy_peer.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        recovery_channel_id = self._wait_both_channel_ready(
            victim, healthy_peer, timeout=120.0
        )
        assert recovery_channel_id not in failed_channel_ids

        self._restart_fiber(victim, timeout=120.0)
        for failed_id in failed_channel_ids:
            persisted = self._wait_settled_failed_opening(
                victim,
                failed_id,
                timeout=30.0,
            )
            assert persisted.get("channel_outpoint") is None
            assert persisted.get("failure_detail") == INVALID_PEER_FUNDING_TX_DETAIL

    # TEST-MAP: FDUP-02
    def test_reject_duplicate_udt_peer_inputs_prevent_double_counting(self):
        """
        1. 准备同类型 XUDT：attacker 仅持有两枚 600*10^8 UDT（各含 500 CKB）的 UDT cell，
           victim 与 healthy_peer 持有该 UDT 与纯 CKB 并开启相同白名单；
        2. attacker 发起 1000*10^8 UDT 通道，扣留首轮合法 TxUpdate 并将 inputs[1] 替换为
           inputs[0] 副本（真实 UDT 600*10^8 不足、双算 1200*10^8 达标）后经 P2P 注入；
        3. 双端核对：victim 查链前零 get_live_cell(with_data=true) 与零广播并中止持久化，
           attacker 收到精确 "Funding aborted" 的 TxAbort 且两枚 UDT cell 容量与代币数据均 live；
        4. 同进程内 victim 与 healthy_peer 新建同类型 UDT 通道至双端 ChannelReady，
           随后重启 victim 验证原失败记录持久化。
        """
        # 拓扑: attacker (p2p-tap-v0.11.0) <-> victim (current/fnn + CkbRpcProxy) <-> healthy_peer (current/fnn)

        # 1. 发行同类型 XUDT（attacker 仅持两枚 600*10^8 UDT cell）并启动节点。
        udt_script = self.get_account_udt_script(self.account1_private_key)
        victim_priv = self.generate_account(1000, self.account1_private_key, 2000 * CKB)
        healthy_priv = self.generate_account(
            1000, self.account1_private_key, 2000 * CKB
        )
        attacker_priv = generate_account_privakey()
        for _ in range(2):
            tx_hash = issue_udt_tx(
                self.udtContract,
                self.node.rpcUrl,
                self.account1_private_key,
                attacker_priv,
                600 * CKB,
            )
            self.Miner.miner_until_tx_committed(self.node, tx_hash, True)

        attacker_cells = self._account_live_cells(attacker_priv)
        assert len(attacker_cells) == 2
        attacker_outpoints = [cell["out_point"] for cell in attacker_cells]
        attacker_caps = [int(cell["output"]["capacity"], 16) for cell in attacker_cells]
        expected_udt_data = to_big_uint128_le_compatible(600 * CKB)

        victim = self._start_node(
            "victim",
            victim_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.victim_proxy.url,
        )
        healthy_peer = self._start_node(
            "healthy",
            healthy_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        attacker = self._start_node(
            "attacker",
            attacker_priv,
            fiber_version=FiberConfigPath.ATTACK_P2P_V011_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        peer = P2pPeer(attacker)
        # Initiate outbound from victim so victim's listening P2P port never holds
        # inbound TIME_WAIT sockets when victim restarts in-place.
        self._connect_peer_bidirectional(victim, attacker)
        self._connect_peer_bidirectional(victim, healthy_peer)

        # 2. 扣留首轮 UDT TxUpdate，复制 inputs[0] 到 inputs[1] 构造单枚不足但双算达标的重复输入并注入。
        peer.intercept(
            WILDCARD_CHANNEL_ID,
            hold_out=["TxUpdate"],
            capture_in=[
                "TxAbort",
                "TxCompleteV2",
                "CommitmentSignedV2",
                "TxSignatures",
            ],
        )
        attacker.get_client().open_channel(
            {
                "pubkey": victim.get_pubkey(),
                "funding_amount": hex(1000 * CKB),
                "funding_udt_type_script": udt_script,
                "public": True,
            }
        )
        held_msg = peer.wait_held("TxUpdate", timeout=30)[0]
        final_channel_id = held_msg["channel_id"]
        baseline_tx = held_msg["tx"]
        assert baseline_tx is not None
        assert len(baseline_tx["inputs"]) == 2
        assert baseline_tx["outputs"][0]["type"] == udt_script

        self._wait_channel_entry(
            victim,
            final_channel_id,
            expected_state="NegotiatingFunding",
            timeout=30.0,
        )
        self._wait_channel_entry(
            attacker,
            final_channel_id,
            expected_state="CollaboratingFundingTx",
            timeout=30.0,
        )

        forged_tx = copy.deepcopy(baseline_tx)
        forged_tx["inputs"][1] = copy.deepcopy(forged_tx["inputs"][0])
        forged_tx_hash = _ckb_raw_tx_hash(forged_tx)
        target_outpoint = forged_tx["inputs"][0]["previous_output"]

        proxy_cursor = self.victim_proxy.request_cursor()
        peer.send_tx_update(final_channel_id, forged_tx)

        # 3. 双端断言查链前拒绝、TxAbort 载荷与 UDT/CKB cell 链上守恒。
        self._assert_dual_side_rejected(
            victim,
            attacker,
            peer,
            final_channel_id,
            proxy_cursor,
            [target_outpoint],
            forged_tx_hash,
        )
        self._assert_live_cells_unspent(
            attacker_outpoints,
            attacker_caps,
            [expected_udt_data, expected_udt_data],
        )
        peer.clear_intercept(WILDCARD_CHANNEL_ID)

        # 4. 同进程内 victim 与 healthy_peer 正常新建同类型 UDT 通道，并重启 victim 验证失败详情持久化。
        victim.get_client().open_channel(
            {
                "pubkey": healthy_peer.get_pubkey(),
                "funding_amount": hex(1000 * CKB),
                "funding_udt_type_script": udt_script,
                "public": True,
            }
        )
        recovery_channel_id = self._wait_both_channel_ready(
            victim, healthy_peer, timeout=120.0
        )
        assert recovery_channel_id != final_channel_id

        self._restart_fiber(victim, timeout=120.0)
        persisted = self._wait_settled_failed_opening(
            victim,
            final_channel_id,
            timeout=30.0,
        )
        assert persisted.get("channel_outpoint") is None
        assert persisted.get("failure_detail") == INVALID_PEER_FUNDING_TX_DETAIL

    # TEST-MAP: FDUP-03
    def test_reject_peer_reusing_local_input_and_release_reservation_in_process(self):
        """
        1. victim 账户仅持有单一 400 CKB cell `local_in`，attacker 关闭自动接受且仅持单一 400 CKB cell；
        2. victim 向 attacker 发起 300 CKB 通道，attacker 扣留出站 TxUpdate 并阻断出站 TxCompleteV2，
           以 300 CKB 调用 accept_channel 后将双边 TxUpdate 的 inputs[1] 替换为 local_in 注入 victim；
        3. 双端核对：victim 零新增 get_live_cell(local_in, with_data=true) 与零广播，
           30 秒内转为 Closed/FUNDING_ABORTED 且本地 failure_detail 精确为
           "Peer sent us an invalid funding tx"；attacker 收到精确 "Funding aborted" 并中止，
           attacker_in 链上仍 live；
        4. 重启前、同进程、不补资下 victim 立即与 healthy_peer 新开 300 CKB 通道至双端 ChannelReady，
           并查链上已确认 funding 交易核实确已花费 local_in；随后重启 victim 验证原失败记录仍在。
        """
        # 拓扑: victim (current/fnn + CkbRpcProxy) <-> attacker (p2p-tap-v0.11.0, auto-accept off)
        #       victim <-> healthy_peer (current/fnn)

        # 1. 构造精确单 cell 账户（经 CKB 索引器确认 victim 仅有唯一 cell `local_in`）。
        victim_priv = generate_account_privakey()
        self.faucet(victim_priv, 400)
        victim_cells = self._account_live_cells(victim_priv)
        assert len(victim_cells) == 1, f"expected 1 victim cell, got {victim_cells}"
        local_in = victim_cells[0]["out_point"]

        attacker_priv = generate_account_privakey()
        self.faucet(attacker_priv, 400)
        attacker_cells = self._account_live_cells(attacker_priv)
        assert len(attacker_cells) == 1
        attacker_in = attacker_cells[0]["out_point"]

        healthy_priv = self.generate_account(1000)

        victim = self._start_node(
            "victim",
            victim_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.victim_proxy.url,
        )
        healthy_peer = self._start_node(
            "healthy",
            healthy_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        attacker = self._start_node(
            "attacker",
            attacker_priv,
            fiber_version=FiberConfigPath.ATTACK_P2P_V011_DEV,
            ckb_rpc_url=self.node.rpcUrl,
            extra_config={
                "fiber_open_channel_auto_accept_min_ckb_funding_amount": hex(10**18),
            },
        )
        peer = P2pPeer(attacker)
        self._connect_peer_bidirectional(victim, attacker)
        self._connect_peer_bidirectional(victim, healthy_peer)

        # 2. victim 发起 300 CKB 通道，attacker 扣留出站 TxUpdate 并阻断 TxCompleteV2 后接受，
        #    将双边 TxUpdate 的 inputs[1] 替换为 local_in（[local_in, local_in]）注入 victim。
        peer.intercept(
            WILDCARD_CHANNEL_ID,
            hold_out=["TxUpdate"],
            drop_out=["TxCompleteV2"],
            capture_in=[
                "TxAbort",
                "TxCompleteV2",
                "CommitmentSignedV2",
                "TxSignatures",
            ],
        )
        open_res = victim.get_client().open_channel(
            {
                "pubkey": attacker.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        temp_channel_id = open_res["temporary_channel_id"]
        # 等待 OpenChannelV2 抵达 attacker 后再调用 accept_channel。
        self._wait_channel_entry(
            attacker,
            temp_channel_id,
            only_pending=True,
            timeout=30.0,
        )
        accept_res = attacker.get_client().accept_channel(
            {
                "temporary_channel_id": temp_channel_id,
                "funding_amount": hex(300 * CKB),
            }
        )
        final_channel_id = accept_res["channel_id"]

        held_msg = peer.wait_held("TxUpdate", timeout=30)[0]
        assert held_msg["channel_id"] == final_channel_id
        baseline_tx = held_msg["tx"]
        assert baseline_tx is not None
        assert len(baseline_tx["inputs"]) == 2
        assert baseline_tx["inputs"][0]["previous_output"] == local_in
        assert baseline_tx["inputs"][1]["previous_output"] == attacker_in
        assert int(baseline_tx["outputs"][0]["capacity"], 16) == 600 * CKB

        # 注入前公开屏障：确认双方均处于 CollaboratingFundingTx。
        self._wait_channel_entry(
            victim,
            final_channel_id,
            expected_state="CollaboratingFundingTx",
            timeout=30.0,
        )
        self._wait_channel_entry(
            attacker,
            final_channel_id,
            expected_state="CollaboratingFundingTx",
            timeout=30.0,
        )

        forged_tx = copy.deepcopy(baseline_tx)
        forged_tx["inputs"][1] = copy.deepcopy(forged_tx["inputs"][0])
        forged_tx_hash = _ckb_raw_tx_hash(forged_tx)

        proxy_cursor = self.victim_proxy.request_cursor()
        peer.send_tx_update(final_channel_id, forged_tx)

        # 3. 双端核对查链前拒绝、精确本地文案（由锁冲突文案变为通用文案）及对端中止。
        self._assert_dual_side_rejected(
            victim,
            attacker,
            peer,
            final_channel_id,
            proxy_cursor,
            [local_in],
            forged_tx_hash,
        )
        self._assert_live_cells_unspent([local_in, attacker_in], [400 * CKB, 400 * CKB])
        peer.clear_intercept(WILDCARD_CHANNEL_ID)

        # 4. 重启前、同进程、不补资：victim 必须能立即复用 local_in 与 healthy_peer 建成新通道。
        victim.get_client().open_channel(
            {
                "pubkey": healthy_peer.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        recovery_channel_id = self._wait_both_channel_ready(
            victim, healthy_peer, timeout=120.0
        )
        assert recovery_channel_id != final_channel_id

        recovery_ch = self._wait_channel_entry(
            victim,
            recovery_channel_id,
            expected_state="ChannelReady",
            timeout=30.0,
        )
        funding_outpoint_hex = recovery_ch["channel_outpoint"]
        recovery_tx_hash = funding_outpoint_hex[:66]
        recovery_tx = self.node.getClient().get_transaction(recovery_tx_hash)[
            "transaction"
        ]
        assert _ckb_raw_tx_hash(recovery_tx) == recovery_tx_hash
        spent_outpoints = [inp["previous_output"] for inp in recovery_tx["inputs"]]
        assert local_in in spent_outpoints, (
            f"recovery funding tx {recovery_tx_hash} did not spend local_in {local_in}: "
            f"{spent_outpoints}"
        )

        # 随后重启 victim，确认原失败通道记录仍持久化保留精确 failure_detail。
        self._restart_fiber(victim, timeout=120.0)
        persisted = self._wait_settled_failed_opening(
            victim,
            final_channel_id,
            timeout=30.0,
        )
        assert persisted.get("channel_outpoint") is None
        assert persisted.get("failure_detail") == INVALID_PEER_FUNDING_TX_DETAIL

    # TEST-MAP: FDUP-04
    def test_reject_duplicate_cell_deps(self):
        """
        1. 准备 attacker（单一 400 CKB cell）、独占代理的 victim 与 healthy_peer；
        2. attacker 发起 300 CKB 通道，扣留首轮合法 TxUpdate 后在 cell_deps 追加一条与已有条目
           同 out_point 且同 dep_type 的重复依赖（总依赖数 <= 8），并扣减找零补足增量字节手续费后注入；
        3. 双端核对：victim 查链前零 get_live_cell(with_data=true) 与零广播并中止持久化，
           attacker 收到精确 "Funding aborted" 并中止，原输入仍 live；
        4. 同进程内 victim 与 healthy_peer 正常新建 CKB 通道，随后重启 victim 验证失败记录持久化。
        """
        # 拓扑: attacker (p2p-tap-v0.11.0) <-> victim (current/fnn + CkbRpcProxy) <-> healthy_peer (current/fnn)

        # 1. 准备 UTXO 并启动三台节点。
        victim_priv = self.generate_account(1000)
        healthy_priv = self.generate_account(1000)
        attacker_priv = generate_account_privakey()
        self.faucet(attacker_priv, 400)
        attacker_cells = self._account_live_cells(attacker_priv)
        assert len(attacker_cells) == 1
        attacker_in = attacker_cells[0]["out_point"]

        victim = self._start_node(
            "victim",
            victim_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.victim_proxy.url,
        )
        healthy_peer = self._start_node(
            "healthy",
            healthy_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        attacker = self._start_node(
            "attacker",
            attacker_priv,
            fiber_version=FiberConfigPath.ATTACK_P2P_V011_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        peer = P2pPeer(attacker)
        # Initiate outbound from victim so victim's listening P2P port never holds
        # inbound TIME_WAIT sockets when victim restarts in-place.
        self._connect_peer_bidirectional(victim, attacker)
        self._connect_peer_bidirectional(victim, healthy_peer)

        # 2. 扣留首轮 TxUpdate，追加完全相同的 cell_dep 并补足增量字节手续费后经 P2P 注入。
        peer.intercept(
            WILDCARD_CHANNEL_ID,
            hold_out=["TxUpdate"],
            capture_in=[
                "TxAbort",
                "TxCompleteV2",
                "CommitmentSignedV2",
                "TxSignatures",
            ],
        )
        attacker.get_client().open_channel(
            {
                "pubkey": victim.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        held_msg = peer.wait_held("TxUpdate", timeout=30)[0]
        final_channel_id = held_msg["channel_id"]
        baseline_tx = held_msg["tx"]
        assert baseline_tx is not None
        assert len(baseline_tx["cell_deps"]) >= 1

        self._wait_channel_entry(
            victim,
            final_channel_id,
            expected_state="NegotiatingFunding",
            timeout=30.0,
        )
        self._wait_channel_entry(
            attacker,
            final_channel_id,
            expected_state="CollaboratingFundingTx",
            timeout=30.0,
        )

        forged_tx = copy.deepcopy(baseline_tx)
        forged_tx["cell_deps"].append(copy.deepcopy(forged_tx["cell_deps"][0]))
        assert len(forged_tx["cell_deps"]) <= 8
        _adjust_change_for_added_bytes(forged_tx, baseline_tx)
        forged_tx_hash = _ckb_raw_tx_hash(forged_tx)
        target_outpoint = forged_tx["inputs"][0]["previous_output"]

        proxy_cursor = self.victim_proxy.request_cursor()
        peer.send_tx_update(final_channel_id, forged_tx)

        # 3. 双端断言零查链、零广播、精确中止与资金守恒。
        self._assert_dual_side_rejected(
            victim,
            attacker,
            peer,
            final_channel_id,
            proxy_cursor,
            [target_outpoint],
            forged_tx_hash,
        )
        self._assert_live_cells_unspent([attacker_in], [400 * CKB])
        peer.clear_intercept(WILDCARD_CHANNEL_ID)

        # 4. 同进程恢复开通道并重启验证失败记录持久化。
        victim.get_client().open_channel(
            {
                "pubkey": healthy_peer.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        recovery_channel_id = self._wait_both_channel_ready(
            victim, healthy_peer, timeout=120.0
        )
        assert recovery_channel_id != final_channel_id

        self._restart_fiber(victim, timeout=120.0)
        persisted = self._wait_settled_failed_opening(
            victim,
            final_channel_id,
            timeout=30.0,
        )
        assert persisted.get("channel_outpoint") is None
        assert persisted.get("failure_detail") == INVALID_PEER_FUNDING_TX_DETAIL

    # TEST-MAP: FDUP-05
    def test_reject_duplicate_header_deps(self):
        """
        1. 准备 attacker（单一 400 CKB cell）、独占代理的 victim 与 healthy_peer；
        2. attacker 发起 300 CKB 通道，扣留首轮合法 TxUpdate 后在 header_deps 写入两个相同的
           真实 devnet 区块头哈希（总大小低于 133,120 字节），扣减找零补足增量费用后经 P2P 注入；
        3. 双端核对：victim 查链前零 get_live_cell(with_data=true) 与零广播并中止持久化，
           attacker 收到精确 "Funding aborted" 并中止，原输入仍 live；
        4. 同进程内 victim 与 healthy_peer 正常新建 CKB 通道，随后重启 victim 验证失败记录持久化。
        """
        # 拓扑: attacker (p2p-tap-v0.11.0) <-> victim (current/fnn + CkbRpcProxy) <-> healthy_peer (current/fnn)

        # 1. 准备 UTXO 并启动三台节点。
        victim_priv = self.generate_account(1000)
        healthy_priv = self.generate_account(1000)
        attacker_priv = generate_account_privakey()
        self.faucet(attacker_priv, 400)
        attacker_cells = self._account_live_cells(attacker_priv)
        assert len(attacker_cells) == 1
        attacker_in = attacker_cells[0]["out_point"]

        victim = self._start_node(
            "victim",
            victim_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.victim_proxy.url,
        )
        healthy_peer = self._start_node(
            "healthy",
            healthy_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        attacker = self._start_node(
            "attacker",
            attacker_priv,
            fiber_version=FiberConfigPath.ATTACK_P2P_V011_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        peer = P2pPeer(attacker)
        # Initiate outbound from victim so victim's listening P2P port never holds
        # inbound TIME_WAIT sockets when victim restarts in-place.
        self._connect_peer_bidirectional(victim, attacker)
        self._connect_peer_bidirectional(victim, healthy_peer)

        # 2. 扣留首轮 TxUpdate，写入两个相同的真实 devnet 区块头哈希并补足增量费用后注入。
        peer.intercept(
            WILDCARD_CHANNEL_ID,
            hold_out=["TxUpdate"],
            capture_in=[
                "TxAbort",
                "TxCompleteV2",
                "CommitmentSignedV2",
                "TxSignatures",
            ],
        )
        attacker.get_client().open_channel(
            {
                "pubkey": victim.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        held_msg = peer.wait_held("TxUpdate", timeout=30)[0]
        final_channel_id = held_msg["channel_id"]
        baseline_tx = held_msg["tx"]
        assert baseline_tx is not None

        self._wait_channel_entry(
            victim,
            final_channel_id,
            expected_state="NegotiatingFunding",
            timeout=30.0,
        )
        self._wait_channel_entry(
            attacker,
            final_channel_id,
            expected_state="CollaboratingFundingTx",
            timeout=30.0,
        )

        real_block_hash = self.node.getClient().get_tip_header()["hash"]
        forged_tx = copy.deepcopy(baseline_tx)
        forged_tx["header_deps"] = list(forged_tx.get("header_deps") or []) + [
            real_block_hash,
            real_block_hash,
        ]
        _adjust_change_for_added_bytes(forged_tx, baseline_tx)
        forged_tx_hash = _ckb_raw_tx_hash(forged_tx)
        target_outpoint = forged_tx["inputs"][0]["previous_output"]

        proxy_cursor = self.victim_proxy.request_cursor()
        peer.send_tx_update(final_channel_id, forged_tx)

        # 3. 双端断言零查链、零广播、精确中止与资金守恒。
        self._assert_dual_side_rejected(
            victim,
            attacker,
            peer,
            final_channel_id,
            proxy_cursor,
            [target_outpoint],
            forged_tx_hash,
        )
        self._assert_live_cells_unspent([attacker_in], [400 * CKB])
        peer.clear_intercept(WILDCARD_CHANNEL_ID)

        # 4. 同进程恢复开通道并重启验证失败记录持久化。
        victim.get_client().open_channel(
            {
                "pubkey": healthy_peer.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        recovery_channel_id = self._wait_both_channel_ready(
            victim, healthy_peer, timeout=120.0
        )
        assert recovery_channel_id != final_channel_id

        self._restart_fiber(victim, timeout=120.0)
        persisted = self._wait_settled_failed_opening(
            victim,
            final_channel_id,
            timeout=30.0,
        )
        assert persisted.get("channel_outpoint") is None
        assert persisted.get("failure_detail") == INVALID_PEER_FUNDING_TX_DETAIL

    # TEST-MAP: FDUP-06
    def test_allow_same_outpoint_different_dep_type_cell_deps_boundary(self):
        """
        1. 准备 attacker（单一 400 CKB cell，预先阻断入站 TxUpdate/TxCompleteV2/TxAbort 投递）
           与自动接受（负 100 CKB 储备）的独占代理 victim；
        2. attacker 发起 300 CKB 通道，扣留首轮合法 TxUpdate 后在 cell_deps 追加与已有 dep_group
           同 out_point 但 dep_type=code 的条目并补足增量费用后经 P2P 注入；
        3. 双端核对正向推进：victim 代理窗口记录到目标输入 get_live_cell(with_data=true) >= 1
           且通道未中止；attacker 未收 TxAbort，捕获到 victim 发回同 channel_id 的下一轮 TxUpdate
           （保留两条不同 dep_type 依赖且 outputs[0] 增额覆盖双方出资与储备）；
        4. 按序收尾：先由 attacker 经 p2p-tap 发 TxAbort 使 victim 中止，再调公开 abandon_channel
           清理对端记录，确认对端退出活动通道并在 only_pending 中显示 Channel was abandoned，
           双方原输入链上均保持 live。
        """
        # 拓扑: attacker (p2p-tap-v0.11.0) <-> victim (current/fnn + CkbRpcProxy)

        # 1. 准备 UTXO 并启动 victim 与 attacker。
        victim_priv = generate_account_privakey()
        self.faucet(victim_priv, 400)
        victim_cells = self._account_live_cells(victim_priv)
        assert len(victim_cells) == 1
        victim_in = victim_cells[0]["out_point"]

        attacker_priv = generate_account_privakey()
        self.faucet(attacker_priv, 400)
        attacker_cells = self._account_live_cells(attacker_priv)
        assert len(attacker_cells) == 1
        attacker_in = attacker_cells[0]["out_point"]

        victim = self._start_node(
            "victim",
            victim_priv,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            ckb_rpc_url=self.victim_proxy.url,
        )
        attacker = self._start_node(
            "attacker",
            attacker_priv,
            fiber_version=FiberConfigPath.ATTACK_P2P_V011_DEV,
            ckb_rpc_url=self.node.rpcUrl,
        )
        peer = P2pPeer(attacker)
        # Initiate outbound from victim so victim's listening P2P port never holds
        # inbound TIME_WAIT sockets when victim restarts in-place.
        self._connect_peer_bidirectional(victim, attacker)

        # 2. 预先阻断入站 TxUpdate/TxCompleteV2/TxAbort 投递并扣留出站 TxUpdate，
        #    追加同 out_point 但 dep_type=code 的 cell_dep 并补足增量费用后注入。
        peer.intercept(
            WILDCARD_CHANNEL_ID,
            hold_out=["TxUpdate"],
            capture_in=["TxUpdate", "TxCompleteV2", "TxAbort"],
        )
        attacker.get_client().open_channel(
            {
                "pubkey": victim.get_pubkey(),
                "funding_amount": hex(300 * CKB),
                "public": True,
            }
        )
        held_msg = peer.wait_held("TxUpdate", timeout=30)[0]
        final_channel_id = held_msg["channel_id"]
        baseline_tx = held_msg["tx"]
        assert baseline_tx is not None

        self._wait_channel_entry(
            victim,
            final_channel_id,
            expected_state="NegotiatingFunding",
            timeout=30.0,
        )
        self._wait_channel_entry(
            attacker,
            final_channel_id,
            expected_state="CollaboratingFundingTx",
            timeout=30.0,
        )

        dep_group_entry = next(
            (dep for dep in baseline_tx["cell_deps"] if dep["dep_type"] == "dep_group"),
            None,
        )
        assert (
            dep_group_entry is not None
        ), f"expected a dep_group entry in baseline cell_deps: {baseline_tx['cell_deps']}"
        shared_dep_outpoint = copy.deepcopy(dep_group_entry["out_point"])

        modified_tx = copy.deepcopy(baseline_tx)
        modified_tx["cell_deps"].append(
            {"out_point": shared_dep_outpoint, "dep_type": "code"}
        )
        assert len(modified_tx["cell_deps"]) <= 8
        _adjust_change_for_added_bytes(modified_tx, baseline_tx)
        round1_output0_cap = int(modified_tx["outputs"][0]["capacity"], 16)
        target_outpoint = modified_tx["inputs"][0]["previous_output"]

        proxy_cursor = self.victim_proxy.request_cursor()
        peer.send_tx_update(final_channel_id, modified_tx)

        # 3. 断言 victim 通过判重并查链、推进至下一轮 TxUpdate，且未发 TxAbort。
        round2_msg = peer.wait("TxUpdate", timeout=30)
        assert round2_msg.get("channel_id") == final_channel_id
        round2_tx = round2_msg.get("tx")
        assert round2_tx is not None
        assert (
            peer.take("TxAbort") == []
        ), "victim unexpectedly sent TxAbort for FDUP-06"

        round2_deps = {
            (
                dep["out_point"]["tx_hash"],
                int(dep["out_point"]["index"], 16),
                dep["dep_type"],
            )
            for dep in round2_tx["cell_deps"]
        }
        shared_key = (
            shared_dep_outpoint["tx_hash"],
            int(shared_dep_outpoint["index"], 16),
        )
        assert (*shared_key, "dep_group") in round2_deps
        assert (*shared_key, "code") in round2_deps
        round2_output0_cap = int(round2_tx["outputs"][0]["capacity"], 16)
        assert round2_output0_cap > round1_output0_cap, (
            f"expected Round-2 funding output capacity > {round1_output0_cap}, "
            f"got {round2_output0_cap}"
        )

        window_requests = self.victim_proxy.recorded_requests(since=proxy_cursor)
        live_cell_hits = self._matching_get_live_cell_calls(
            window_requests, [target_outpoint]
        )
        assert len(live_cell_hits) >= 1, (
            f"expected victim to query get_live_cell(with_data=true) for {target_outpoint}; "
            f"window={window_requests}"
        )

        victim_channel = self._wait_channel_entry(
            victim,
            final_channel_id,
            include_closed=True,
            timeout=15.0,
        )
        assert (
            victim_channel["state"]["state_name"] != "Closed"
        ), f"victim unexpectedly closed channel on valid FDUP-06 boundary: {victim_channel}"

        # 4. 按序收尾：先发 TxAbort 让 victim 退出，再由 attacker 调公开 abandon_channel 清理。
        peer.send_tx_abort(final_channel_id, message="fdup-06-cleanup")
        victim_aborted = self._wait_settled_failed_opening(
            victim,
            final_channel_id,
            timeout=30.0,
        )
        assert victim_aborted.get("channel_outpoint") is None

        peer.clear_intercept(WILDCARD_CHANNEL_ID)
        attacker.get_client().abandon_channel({"channel_id": final_channel_id})

        attacker_abandoned = self._wait_settled_failed_opening(
            attacker,
            final_channel_id,
            timeout=30.0,
        )
        assert attacker_abandoned.get("channel_outpoint") is None
        active_ids = {
            ch["channel_id"]
            for ch in self._single_try_client(attacker).list_channels({})["channels"]
        }
        assert final_channel_id not in active_ids
        assert "Channel was abandoned" in (
            attacker_abandoned.get("failure_detail") or ""
        ), f"unexpected attacker abandon detail: {attacker_abandoned}"

        self._assert_live_cells_unspent(
            [attacker_in, victim_in], [400 * CKB, 400 * CKB]
        )
