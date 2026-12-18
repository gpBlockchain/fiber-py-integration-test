"""Local force-close confirmation after the initiator restarts.

Covers nervosnetwork/fiber#1846 (fixes #1845):
- LFCR-01: Restarting from ShuttingDown / WAITING_COMMITMENT_CONFIRMATION restores
  the confirmation tracer without rebroadcasting, enforces the 3 vs 4 confirmation
  threshold (tip == commit_block + 3 vs + 4), transitions the initiator to Closed
  (UNCOOPERATIVE_LOCAL | WAITING_ONCHAIN_SETTLEMENT) promptly via Path 1, persists
  Closed across another restart, and independently confirms the peer reaches Closed
  (UNCOOPERATIVE_REMOTE | WAITING_ONCHAIN_SETTLEMENT) via CheckChannelsShutdown.
- LFCR-02: Restarting while the commitment is still in mempool or after it is
  evicted (clear_tx_pool) does not actively rebroadcast (send_transaction == 0);
  in-mempool confirms once mined to +4, and evicted recovers after re-calling
  shutdown_channel(force=True).
- LFCR-03: Pure cooperative close in WAITING_COMMITMENT_CONFIRMATION is not
  mis-traced as a local force-close after restart, whereas a cooperative close
  superseded by shutdown_channel(force=True) (after remote_response is persisted)
  resumes local force-close confirmation tracking after restart.
- LFCR-04: Issue #1845 revocation path — rolled-back backup K broadcasts revoked
  tx_K, peer's watchtower sweeps tx_K with rev_tx while the initiator is offline,
  restarting from K's pending-close dir closes with shutdown_transaction_hash ==
  tx_K (!= rev_tx), peer reaches Closed / UNCOOPERATIVE_REMOTE, and exact penalty
  balances match minus both transaction fees.
- LFCR-05: Path 2 + channel.rs fallback — restoring a ChannelReady backup while
  its own local commitment is already confirmed stays ChannelReady initially and
  reconciles to Closed / UNCOOPERATIVE_LOCAL via the ~300s CheckChannelsShutdown.
"""

import os
from pathlib import Path
import shutil
import socket
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest, XUDT_TX_HASH
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.fiber_rpc import FiberRPCClient, FiberRPCTransportError
from framework.helper.channel_settlement import (
    commitment_hash_without_deps,
    unpack_channel_outpoint,
)
from framework.helper.channel_upgrade import pool_spend, state_flags, tx_status
from framework.helper.fiber_ops import clear_bootnodes, wait_for_result
from framework.helper.miner import miner_with_version
from framework.helper.settlement_witness import CKB
from framework.helper.udt_contract import UdtContract
from framework.test_fiber import Fiber, wait_for_port

EXPECTED_LOCAL_CLOSE_FLAGS = {
    "UNCOOPERATIVE_LOCAL",
    "WAITING_ONCHAIN_SETTLEMENT",
}
EXPECTED_REMOTE_CLOSE_FLAGS = {
    "UNCOOPERATIVE_REMOTE",
    "WAITING_ONCHAIN_SETTLEMENT",
}
WAITING_CONFIRM_FLAGS = {"WAITING_COMMITMENT_CONFIRMATION"}


class TestLocalForceCloseRestart(FiberTest):
    """Black-box regressions for local force-close confirmation across restarts."""

    # Dedicated ports isolated from the default devnet suite.
    ckb_rpc_port = 19114
    ckb_p2p_port = 19125
    fiber1_rpc_port = 19228
    fiber1_p2p_port = 19227
    fiber2_rpc_port = 19229
    fiber2_p2p_port = 19230
    extra_fiber_rpc_port = 19251
    extra_fiber_p2p_port = 19402
    fnn_log_level = "debug"

    # Monotonic across test methods so no node reuses a P2P port still in Linux TIME_WAIT
    # (tentacle 0.7.8 disables SO_REUSEADDR by default on listening sockets).
    _next_port_offset = 0

    ckb_proxy: CkbRpcProxy | None = None

    def setup_method(self, method):
        self.did_pass = None
        self.beginNum = hex(self.node.getClient().get_tip_block_number())
        self.fibers = []
        self.new_fibers = []
        self.ckb_proxy = None

        self.udtContract = UdtContract(XUDT_TX_HASH, 0)
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        self._base_udt_config = {
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }

        self._stop_miner()
        self.node.getClient().clear_tx_pool()
        self._mine_blocks(5)
        self.logger.debug("Setting up method: %s", method.__name__)

    def teardown_method(self, method):
        try:
            super().teardown_method(method)
        finally:
            try:
                if self.ckb_proxy is not None:
                    proxy = self.ckb_proxy
                    self.ckb_proxy = None
                    proxy.stop()
            finally:
                self._stop_miner()

    def _start_proxy(self) -> CkbRpcProxy:
        assert self.ckb_proxy is None
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        self.ckb_proxy = proxy
        return proxy

    def _start_node(
        self,
        role: str,
        private_key: str,
        *,
        ckb_rpc_url: str | None = None,
        extra_config: dict | None = None,
        timeout: int = 90,
    ) -> Fiber:
        idx = type(self)._next_port_offset
        type(self)._next_port_offset += 1
        rpc_port = str(self.extra_fiber_rpc_port + idx)
        p2p_port = str(self.extra_fiber_p2p_port + idx)
        fiber = Fiber.init_by_port(
            self.fiber_version,
            private_key,
            f"fiber/{role}_{idx}",
            rpc_port,
            p2p_port,
        )
        # 在 prepare()/start() 前登记，与 FiberTest.start_new_fiber 一致，
        # 确保任意初始化、启动或 RPC 就绪步骤抛错时 teardown_method 仍会 stop 并 clean。
        self.fibers.append(fiber)
        config = {
            "ckb_rpc_url": ckb_rpc_url or self.node.rpcUrl,
            **self._base_udt_config,
            **(extra_config or {}),
        }
        fiber.prepare(update_config=config)
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=timeout)
        self._wait_rpc_ready(fiber, timeout=timeout)
        # Bound retries on the default client used by framework open_channel/send_payment
        # so an unexpected hang cannot multiply into hours of waiting.
        fiber.get_client().try_count = 20
        fiber.get_client().timeout = 10
        return fiber

    @staticmethod
    def _p2p_port(fiber: Fiber) -> int:
        return int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])

    @staticmethod
    def _poll_client(fiber: Fiber, timeout: float = 10.0) -> FiberRPCClient:
        return FiberRPCClient(
            f"http://127.0.0.1:{fiber.rpc_port}",
            try_count=1,
            timeout=timeout,
        )

    def _wait_rpc_ready(self, fiber: Fiber, timeout: float = 90.0):
        client = self._poll_client(fiber, timeout=10.0)

        def read():
            try:
                return client.node_info()
            except FiberRPCTransportError:
                return None

        return wait_for_result(f"node {fiber.tmp_path} RPC 就绪", read, timeout=timeout)

    @staticmethod
    def _wait_local_port_bindable(port: int, timeout: float = 120.0):
        """Wait until a fresh bind on 127.0.0.1:port succeeds without SO_REUSEADDR.

        Supplements outbound-only dialing and monotonic port offsets so Linux
        TIME_WAIT cannot cause tentacle 0.7.8 to panic with AddrInUse on restart.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", int(port)))
                return
            except OSError:
                time.sleep(0.5)
            finally:
                sock.close()
        raise TimeoutError(f"port {port} not bindable within {timeout}s")

    def _stop_fiber(self, fiber: Fiber):
        fiber.stop()
        wait_for_port(self._p2p_port(fiber), timeout=60, open=False)

    def _start_existing_fiber(
        self, fiber: Fiber, *, peers=(), timeout: int = 90
    ) -> float:
        clear_bootnodes(Path(fiber.tmp_path) / "config.yml")
        self._wait_local_port_bindable(self._p2p_port(fiber), timeout=120.0)
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=timeout)
        started_at = time.monotonic()
        self._wait_rpc_ready(fiber, timeout=timeout)
        for peer in peers:
            fiber.connect_peer(peer)
        return started_at

    def _stop_miner(self):
        pid = self.node.ckb_miner_pid
        if pid == -1:
            return
        self.node.stop_miner()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                waited_pid, _ = os.waitpid(pid, os.WNOHANG)
                if waited_pid == pid:
                    return
            except ChildProcessError:
                return
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        try:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
        except OSError:
            pass

    def _get_channel(
        self, fiber: Fiber, channel_id: str, *, include_closed: bool = True
    ) -> dict | None:
        channels = self._poll_client(fiber).list_channels(
            {"include_closed": include_closed}
        )["channels"]
        for channel in channels:
            if channel["channel_id"] == channel_id:
                return channel
        return None

    def _wait_channel_state(
        self,
        fiber: Fiber,
        channel_id: str,
        state_name: str,
        *,
        exact_flags: set[str] | None = None,
        timeout: float = 60.0,
    ) -> dict:
        last = {}

        def read():
            row = self._get_channel(fiber, channel_id, include_closed=True)
            last["row"] = row
            if row is None or row["state"]["state_name"] != state_name:
                return None
            if exact_flags is not None and state_flags(row) != exact_flags:
                return None
            return row

        try:
            return wait_for_result(
                f"{fiber.tmp_path} 通道 {channel_id} 等待 {state_name} / {exact_flags}",
                read,
                timeout=timeout,
            )
        except AssertionError as exc:
            raise AssertionError(f"{exc}; last={last.get('row')}") from None

    def _wait_pool_spend(
        self, outpoint: dict, label: str, timeout: float = 60.0
    ) -> str:
        ckb = self.node.getClient()
        return wait_for_result(
            f"等待交易池消费 {label} ({outpoint})",
            lambda: pool_spend(ckb, outpoint),
            timeout=timeout,
        )

    def _mine_blocks(self, count: int):
        ckb = self.node.getClient()
        for _ in range(count):
            before = ckb.get_tip_block_number()
            miner_with_version(self.node, "0x0")
            after = ckb.get_tip_block_number()
            assert after == before + 1, f"出块未推进: before={before} after={after}"

    def _mine_to_height(self, target: int):
        current = self.node.getClient().get_tip_block_number()
        assert current <= target, f"当前高度 {current} 已超过目标 {target}"
        self._mine_blocks(target - current)
        assert self.node.getClient().get_tip_block_number() == target

    def _mine_until_committed(self, tx_hashes: list[str], max_blocks: int = 40):
        ckb = self.node.getClient()
        for _ in range(max_blocks):
            statuses = {h: tx_status(ckb, h) for h in tx_hashes}
            if all(status == "committed" for status in statuses.values()):
                return
            for h, status in statuses.items():
                assert status in (
                    "pending",
                    "proposed",
                    "committed",
                ), f"交易 {h} 状态异常: {status}"
            self._mine_blocks(1)
        raise AssertionError(f"挖掘 {max_blocks} 块后仍未全部上链: {tx_hashes}")

    def _commit_block(self, tx_hash: str) -> int:
        ckb = self.node.getClient()
        result = ckb.get_transaction(tx_hash)
        assert result is not None
        status = result["tx_status"]
        assert status["status"] == "committed", f"{tx_hash} 未上链: {status}"
        if status.get("block_number") is not None:
            return int(status["block_number"], 16)
        header = ckb.call("get_header", [status["block_hash"]])
        return int(header["number"], 16)

    def _packed_commitment_hash(self, tx_hash: str) -> str:
        packed = self.node.getClient().get_transaction(tx_hash, "0x0")["transaction"]
        assert isinstance(packed, str), f"期望打包交易 hex，实际 {type(packed)}"
        return commitment_hash_without_deps(packed)

    def _tx_has_commitment_lock(self, tx_hash: str) -> bool:
        tx = self.node.getClient().get_transaction(tx_hash)["transaction"]
        return any(
            output["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            for output in tx["outputs"]
        )

    def _tx_fee(self, tx_hash: str) -> int:
        ckb = self.node.getClient()
        tx = ckb.get_transaction(tx_hash)["transaction"]
        input_sum = 0
        for inp in tx["inputs"]:
            prev = inp["previous_output"]
            prev_tx = ckb.get_transaction(prev["tx_hash"])["transaction"]
            input_sum += int(prev_tx["outputs"][int(prev["index"], 16)]["capacity"], 16)
        output_sum = sum(int(out["capacity"], 16) for out in tx["outputs"])
        return input_sum - output_sum

    def _lock_capacity(self, lock_script: dict) -> int:
        return int(
            self.node.getClient().get_cells_capacity(
                {
                    "script": lock_script,
                    "script_type": "lock",
                    "script_search_mode": "exact",
                }
            )["capacity"],
            16,
        )

    def _assert_stays_waiting_confirmation(
        self, fiber: Fiber, channel_id: str, duration_s: float
    ):
        deadline = time.monotonic() + duration_s
        while True:
            row = self._get_channel(fiber, channel_id, include_closed=True)
            assert row is not None, f"通道 {channel_id} 意外消失"
            assert (
                row["state"]["state_name"] == "ShuttingDown"
                and state_flags(row) == WAITING_CONFIRM_FLAGS
            ), f"通道 {channel_id} 提前改变状态: {row['state']}"
            assert row["shutdown_transaction_hash"] is None, row
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(1.0, remaining))

    # TEST-MAP: LFCR-01
    # TEST-MAP: LFCR-03
    def test_local_force_close_reconciles_and_distinguishes_coop_close(self):
        """
        LFCR-01 与 LFCR-03 共享同一轮 ~300s 周期性关闭检查窗口，同时以独立节点对隔离状态。

        1. 启动两组独立节点对并开通公开 CKB 通道：main 对（1000/1000 CKB，LFCR-01）与
           coop 对（两条 1000/0 CKB 通道 ch_coop 与 ch_sup，LFCR-03），随后立即停矿。
        2. LFCR-01 主路径：initiator_main 强关 ch_main，校验交易池消费原 funding、去 deps
           哈希与已签名承诺一致、停机前后交易未确认且 shutdown_transaction_hash 严格为 None。
        3. LFCR-01 确认门限：离线挖至 commit_block + 3 后重启 initiator_main，持续 >= 10s
           保持 ShuttingDown / WAITING_COMMITMENT_CONFIRMATION；再挖 1 块至 commit_block + 4，
           在单调 60s 内转为 Closed / {UNCOOPERATIVE_LOCAL, WAITING_ONCHAIN_SETTLEMENT}，
           再重启一次验证 Closed 状态与 shutdown_transaction_hash 持久化。
        4. LFCR-03 负例（纯协作关闭）：双方协作关闭 ch_coop 至 WAITING_COMMITMENT_CONFIRMATION，
           确认 coop_tx 不含 commitment lock；停双端后经 CkbRpcProxy 重启 initiator_coop，
           初始 10s 内保持 ShuttingDown，并断言若期间已有任何 send_transaction / get_transaction
           均严格属于 coop_tx（立即拦截误追踪本端 commitment）；随后在单调 90s 内（覆盖 release
           下 CHECK_CHANNELS_INTERVAL=60s，debug 下为 3s）等待 progress_close_v2 重播 coop_tx，
           确认全部 send_transaction 严格等于 coop_tx（零 commitment 交易）且 get_transaction
           集合等于 {coop_tx}；挖 coop_tx 至 +4 后，initiator_coop 与随后重启的 peer_coop 均在
           单调 120s 内（< 300s CheckChannelsShutdown）转为 Closed / {COOPERATIVE}。
        5. LFCR-03 正例（先协作关闭再强关）：协作关闭 ch_sup 至双方均达
           WAITING_COMMITMENT_CONFIRMATION（remote_response 已落盘），停 peer_coop 并清池后，
           由 initiator_coop 调用 force=True 覆盖，确认 sup_commit_tx 入池且含 commitment lock，
           停机并离线挖至 +4 后先重启 initiator_coop；initiator_coop 在单调 60s 内将 ch_sup
           转为 Closed / {UNCOOPERATIVE_LOCAL, WAITING_ONCHAIN_SETTLEMENT}（证实覆盖标记
           已持久化并被 Path 1 识别），并确认该窗口内 send_transaction == []（仅确认无意外广播，
           不单独证明 Path 1 不重播或抑制 progress_close_v2 重播 sup_coop_tx，前者由 LFCR-02
           证明，后者属既有逻辑且通道早于 release 60s 周期关闭）；上述校验完成后再重启 peer_coop。
        6. 共享周期性关闭检查（单调 420s）：独立验证 peer_main 对 ch_main 转为 Closed /
           {UNCOOPERATIVE_REMOTE, WAITING_ONCHAIN_SETTLEMENT}，peer_coop 对 ch_sup 转为 Closed /
           {UNCOOPERATIVE_REMOTE, WAITING_ONCHAIN_SETTLEMENT}，双方 hash 精确匹配且
           include_closed=False 均不再返回。
        """
        # 1. 拓扑：initiator_main -> peer_main（LFCR-01）；initiator_coop(经 CkbRpcProxy) ->
        # peer_coop（LFCR-03）。连接均由 initiator* 主动外连，LFCR-03a 先停 initiator_coop 再停
        # peer_coop 避免监听端口进入 TIME_WAIT；LFCR-03b 须保留 initiator_coop 在线，故仍先停
        # peer_coop 并依赖 _wait_local_port_bindable 消化其 TIME_WAIT。
        ckb = self.node.getClient()
        proxy = self._start_proxy()

        peer_main = self._start_node("peer_main", self.generate_account(1000))
        initiator_main = self._start_node("init_main", self.generate_account(3000))
        peer_coop = self._start_node("peer_coop", self.generate_account(1500))
        initiator_coop = self._start_node(
            "init_coop", self.generate_account(3000), ckb_rpc_url=proxy.url
        )

        self.node.start_miner()
        # 公开 CKB 通道：main 对 1000/1000 CKB；coop 对两条 1000/0 CKB 独立通道。
        ch_main = self.open_channel(
            initiator_main,
            peer_main,
            1000 * CKB,
            1000 * CKB,
            other_config={"public": True},
        )
        ch_coop = self.open_channel(
            initiator_coop,
            peer_coop,
            1000 * CKB,
            0,
            other_config={"public": True},
        )
        ch_sup = self.open_channel(
            initiator_coop,
            peer_coop,
            1000 * CKB,
            0,
            other_config={"public": True},
        )
        self._wait_channel_state(peer_main, ch_main, "ChannelReady", timeout=60)
        self._wait_channel_state(peer_coop, ch_coop, "ChannelReady", timeout=60)
        self._wait_channel_state(peer_coop, ch_sup, "ChannelReady", timeout=60)
        self._stop_miner()

        main_ready = self._get_channel(initiator_main, ch_main)
        assert main_ready is not None
        main_funding = unpack_channel_outpoint(main_ready["channel_outpoint"])
        main_recorded_hash = main_ready["latest_commitment_transaction_hash"]

        coop_ready = self._get_channel(initiator_coop, ch_coop)
        sup_ready = self._get_channel(initiator_coop, ch_sup)
        assert coop_ready is not None and sup_ready is not None
        coop_funding = unpack_channel_outpoint(coop_ready["channel_outpoint"])
        sup_funding = unpack_channel_outpoint(sup_ready["channel_outpoint"])
        sup_recorded_hash = sup_ready["latest_commitment_transaction_hash"]
        coop_close_script = self.get_account_script(initiator_coop.account_private)

        # 2. LFCR-01：发起本端强关，核对池内真实承诺并在停机前后确认未上链。
        initiator_main.get_client().shutdown_channel(
            {"channel_id": ch_main, "force": True}
        )
        main_commit_tx = self._wait_pool_spend(main_funding, "ch_main funding")
        assert self._tx_has_commitment_lock(main_commit_tx)
        assert self._packed_commitment_hash(main_commit_tx) == main_recorded_hash

        before_stop = self._wait_channel_state(
            initiator_main,
            ch_main,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        assert before_stop["shutdown_transaction_hash"] is None, before_stop
        assert tx_status(ckb, main_commit_tx) in ("pending", "proposed")

        self._stop_fiber(initiator_main)
        assert tx_status(ckb, main_commit_tx) in ("pending", "proposed")

        # 3. LFCR-01：验证 commit_block + 3 门限与 commit_block + 4 立即恢复及二次重启持久化。
        self._mine_until_committed([main_commit_tx])
        main_commit_block = self._commit_block(main_commit_tx)
        self._mine_to_height(main_commit_block + 3)

        self._start_existing_fiber(initiator_main, peers=(), timeout=90)
        self._assert_stays_waiting_confirmation(
            initiator_main, ch_main, duration_s=10.0
        )
        assert ckb.get_tip_block_number() == main_commit_block + 3

        self._mine_blocks(1)
        assert ckb.get_tip_block_number() == main_commit_block + 4

        main_closed = self._wait_channel_state(
            initiator_main,
            ch_main,
            "Closed",
            exact_flags=EXPECTED_LOCAL_CLOSE_FLAGS,
            timeout=60,
        )
        assert main_closed["shutdown_transaction_hash"] == main_commit_tx, main_closed
        assert self._get_channel(initiator_main, ch_main, include_closed=False) is None

        self._stop_fiber(initiator_main)
        self._start_existing_fiber(initiator_main, peers=(), timeout=90)
        main_persisted = self._get_channel(initiator_main, ch_main, include_closed=True)
        assert main_persisted is not None
        assert main_persisted["state"]["state_name"] == "Closed"
        assert state_flags(main_persisted) == EXPECTED_LOCAL_CLOSE_FLAGS
        assert main_persisted["shutdown_transaction_hash"] == main_commit_tx
        assert self._get_channel(initiator_main, ch_main, include_closed=False) is None

        # 4. LFCR-03 负例：纯协作关闭完成签名交换后未确认重启，不重播/不追踪本端 commitment 且不误切 UNCOOPERATIVE_LOCAL。
        initiator_coop.get_client().shutdown_channel(
            {
                "channel_id": ch_coop,
                "close_script": coop_close_script,
                "fee_rate": "0x3fc",
            }
        )
        self._wait_channel_state(
            initiator_coop,
            ch_coop,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        self._wait_channel_state(
            peer_coop,
            ch_coop,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        coop_tx = self._wait_pool_spend(coop_funding, "ch_coop funding")
        assert not self._tx_has_commitment_lock(coop_tx)
        coop_tx_obj = ckb.get_transaction(coop_tx)["transaction"]
        assert tx_status(ckb, coop_tx) in ("pending", "proposed")

        self._stop_fiber(initiator_coop)
        self._stop_fiber(peer_coop)
        assert tx_status(ckb, coop_tx) in ("pending", "proposed")

        # 纯协作关闭重启后：restore_persisted_offline_channels 不得追踪或广播本端 commitment；
        # 既有 MaintainChannelTlcs -> progress_close_v2（CHECK_CHANNELS_INTERVAL 在 network.rs:279-283
        # 中 debug_assertions 下为 3s、release 下为 60s）仅允许恢复广播并追踪 coop_tx 本身。
        def assert_only_coop_tx(since_cursor: int) -> list[dict]:
            sent = proxy.recorded_requests(
                since=since_cursor, method="send_transaction"
            )
            for req in sent:
                tx = req["params"][0]
                assert all(
                    out["lock"]["code_hash"] != COMMIT_LOCK_CODE_HASH
                    for out in tx["outputs"]
                ), f"纯协作关闭重启不得广播 commitment 交易: {tx}"
                assert tx["inputs"] == coop_tx_obj["inputs"], tx
                assert tx["outputs"] == coop_tx_obj["outputs"], tx
                assert tx["outputs_data"] == coop_tx_obj["outputs_data"], tx
            get_txs = {
                req["params"][0]
                for req in proxy.recorded_requests(
                    since=since_cursor, method="get_transaction"
                )
                if req["params"]
            }
            assert get_txs <= {
                coop_tx
            }, f"纯协作关闭重启仅应追踪 coop_tx={coop_tx}，实际查询 {get_txs}"
            return sent

        cursor = proxy.request_cursor()
        self._start_existing_fiber(initiator_coop, peers=(), timeout=90)
        # 初始 10s 内立即拦截 restore_persisted_offline_channels 误调 trace_tx(local_commitment)。
        self._assert_stays_waiting_confirmation(
            initiator_coop, ch_coop, duration_s=10.0
        )
        assert_only_coop_tx(cursor)

        # 等待 progress_close_v2 触发重播 coop_tx（覆盖 release 60s CHECK_CHANNELS_INTERVAL + 余量）。
        def wait_coop_rebroadcast():
            row = self._get_channel(initiator_coop, ch_coop, include_closed=True)
            assert row is not None, f"通道 {ch_coop} 意外消失"
            assert (
                row["state"]["state_name"] == "ShuttingDown"
                and state_flags(row) == WAITING_CONFIRM_FLAGS
                and row["shutdown_transaction_hash"] is None
            ), row
            return assert_only_coop_tx(cursor)

        coop_sent = wait_for_result(
            "等待既有协作关闭恢复逻辑重播 coop_tx",
            wait_coop_rebroadcast,
            timeout=90,
        )
        assert coop_sent
        assert_only_coop_tx(cursor)
        coop_get_txs = {
            req["params"][0]
            for req in proxy.recorded_requests(since=cursor, method="get_transaction")
            if req["params"]
        }
        assert coop_get_txs == {
            coop_tx
        }, f"期望已查询 coop_tx={coop_tx}，实际查询 {coop_get_txs}"

        self._mine_until_committed([coop_tx])
        coop_commit_block = self._commit_block(coop_tx)
        self._mine_to_height(coop_commit_block + 4)

        coop_init_closed = self._wait_channel_state(
            initiator_coop,
            ch_coop,
            "Closed",
            exact_flags={"COOPERATIVE"},
            timeout=120,
        )
        assert coop_init_closed["shutdown_transaction_hash"] == coop_tx
        assert self._get_channel(initiator_coop, ch_coop, include_closed=False) is None
        assert_only_coop_tx(cursor)
        coop_get_txs_after = {
            req["params"][0]
            for req in proxy.recorded_requests(since=cursor, method="get_transaction")
            if req["params"]
        }
        assert coop_get_txs_after == {coop_tx}, coop_get_txs_after

        # 5. LFCR-03 正例：先完成协作关闭签名交换（remote_response 已落盘），清池后 force=True 覆盖并重启。
        self._start_existing_fiber(peer_coop, peers=(), timeout=90)
        # release 下 peer_coop 同样需等待 CHECK_CHANNELS_INTERVAL=60s + 4s 追踪轮询；120s 仍严格 < 300s。
        coop_peer_closed = self._wait_channel_state(
            peer_coop,
            ch_coop,
            "Closed",
            exact_flags={"COOPERATIVE"},
            timeout=120,
        )
        assert coop_peer_closed["shutdown_transaction_hash"] == coop_tx
        assert self._get_channel(peer_coop, ch_coop, include_closed=False) is None

        initiator_coop.connect_peer(peer_coop)
        initiator_coop.get_client().shutdown_channel(
            {
                "channel_id": ch_sup,
                "close_script": coop_close_script,
                "fee_rate": "0x3fc",
            }
        )
        self._wait_channel_state(
            initiator_coop,
            ch_sup,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        self._wait_channel_state(
            peer_coop,
            ch_sup,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        sup_coop_tx = self._wait_pool_spend(sup_funding, "ch_sup coop funding")
        assert not self._tx_has_commitment_lock(sup_coop_tx)
        assert tx_status(ckb, sup_coop_tx) in ("pending", "proposed")

        # 停 peer_coop 防止对端重播 sup_coop_tx；initiator_coop 已有 InFlightCkbTxActor 的重播
        # 间隔为 64s（confirmations * 2 * 8，无 cfg(debug_assertions) 差异，debug/release 一致），
        # 立即清池并调用 force=True 可持久化 superseded_by_force_close 并将 sup_commit_tx 放入空池，
        # 随后立刻停机避免旧定时器触发。
        self._stop_fiber(peer_coop)
        ckb.clear_tx_pool()
        # 双端同时提交同一协作关闭交易时，CKB 0.202.0 会将后到的 RBF 冲突记入 recent_reject，
        # clear_tx_pool 不清空该缓存，因此清池后 get_transaction 可能返回 "rejected"。
        assert pool_spend(ckb, sup_funding) is None
        assert tx_status(ckb, sup_coop_tx) in (None, "unknown", "rejected")
        assert (
            ckb.get_live_cell(sup_funding["index"], sup_funding["tx_hash"], False)[
                "status"
            ]
            == "live"
        )

        sup_before_force = self._get_channel(initiator_coop, ch_sup)
        assert sup_before_force is not None
        assert sup_before_force["state"]["state_name"] == "ShuttingDown"
        assert state_flags(sup_before_force) == WAITING_CONFIRM_FLAGS
        assert sup_before_force["shutdown_transaction_hash"] is None

        initiator_coop.get_client().shutdown_channel(
            {"channel_id": ch_sup, "force": True}
        )
        sup_commit_tx = self._wait_pool_spend(sup_funding, "ch_sup force funding")
        assert sup_commit_tx != sup_coop_tx
        assert self._tx_has_commitment_lock(sup_commit_tx)
        assert self._packed_commitment_hash(sup_commit_tx) == sup_recorded_hash
        assert tx_status(ckb, sup_commit_tx) in ("pending", "proposed")

        self._stop_fiber(initiator_coop)
        assert tx_status(ckb, sup_commit_tx) in ("pending", "proposed")

        self._mine_until_committed([sup_commit_tx])
        sup_commit_block = self._commit_block(sup_commit_tx)
        self._mine_to_height(sup_commit_block + 4)

        sup_cursor = proxy.request_cursor()
        sup_started_at = self._start_existing_fiber(
            initiator_coop, peers=(), timeout=90
        )
        # _start_existing_fiber 在 _wait_local_port_bindable 与 fiber.start()（RPC 端口
        # 监听，不含前置端口等待与 debug scrypt/RocksDB 启动）之后、_wait_rpc_ready(timeout=90)
        # 之前记录 sup_started_at。扣除 _wait_rpc_ready 已耗时间并保底 1.0s（避免
        # wait_for_result 在 timeout <= 0 时跳过首次轮询），常态下严格限定 Path 1 在重启后
        # 单调 60s 内，且即使 _wait_rpc_ready 耗满 90s 也远低于 300s CheckChannelsShutdown。
        sup_remaining = max(1.0, 60.0 - (time.monotonic() - sup_started_at))
        sup_closed = self._wait_channel_state(
            initiator_coop,
            ch_sup,
            "Closed",
            exact_flags=EXPECTED_LOCAL_CLOSE_FLAGS,
            timeout=sup_remaining,
        )
        sup_elapsed = time.monotonic() - sup_started_at
        self.logger.info(
            "LFCR-03b sup_closed elapsed=%.2fs (remaining_budget=%.2fs)",
            sup_elapsed,
            sup_remaining,
        )
        assert sup_closed["shutdown_transaction_hash"] == sup_commit_tx, sup_closed
        assert self._get_channel(initiator_coop, ch_sup, include_closed=False) is None
        # 仅确认重启至关闭窗口内无意外广播：不单独证明 Path 1 不主动重播（sup_commit_tx
        # 重启前已 Committed，该性质由 LFCR-02 在 pending/unknown 态下证明），也不单独证明
        # superseded_by_force_close 抑制了 progress_close_v2 重播 sup_coop_tx（ch_sup 在
        # ~0-1s 即转 Closed，早于 release 60s 周期，且 sup_coop_tx 可能处于 recent_reject；
        # channel.rs:12264 属既有逻辑）。superseded_by_force_close 已持久化并被 Path 1 识别
        # 由上方 sup_closed 在单调 60s 内收口证明。
        assert (
            proxy.recorded_requests(since=sup_cursor, method="send_transaction") == []
        )
        # 待 initiator_coop Path 1 收口与代理校验全部完成后再重启 peer_coop，
        # 避免 peer_coop 的 TIME_WAIT 等待拉宽上方 60s Path 1 窗口。
        self._start_existing_fiber(peer_coop, peers=(), timeout=90)

        # 6. 等待共享的 ~300s 周期性关闭检查，独立核对双端终态、交易哈希与 include_closed=False。
        peer_main_closed = self._wait_channel_state(
            peer_main,
            ch_main,
            "Closed",
            exact_flags=EXPECTED_REMOTE_CLOSE_FLAGS,
            timeout=420,
        )
        assert peer_main_closed["shutdown_transaction_hash"] == main_commit_tx
        assert self._get_channel(peer_main, ch_main, include_closed=False) is None

        sup_peer_closed = self._wait_channel_state(
            peer_coop,
            ch_sup,
            "Closed",
            exact_flags=EXPECTED_REMOTE_CLOSE_FLAGS,
            timeout=420,
        )
        assert sup_peer_closed["shutdown_transaction_hash"] == sup_commit_tx
        assert self._get_channel(peer_coop, ch_sup, include_closed=False) is None

    # TEST-MAP: LFCR-02
    def test_local_force_close_mempool_and_eviction_no_rebroadcast(self):
        """
        1. 启动 initiator（经独占 CkbRpcProxy 连 CKB）与 peer，开通两条 1000/0 CKB 公开通道
           ch_mempool 与 ch_evict，随后立即停矿。
        2. 子场景 A（仍在 mempool）：强关 ch_mempool 入池并停机 initiator，停机前后确认交易处于
           pending/proposed；记录代理游标后重启 initiator，>= 10s 内确认 send_transaction == 0、
           持续轮询该 commitment 且保持 ShuttingDown / WAITING_COMMITMENT_CONFIRMATION。
        3. 挖 ch_mempool 的 commitment 至 commit_block + 4，断言 initiator 在单调 60s 内转为
           Closed / {UNCOOPERATIVE_LOCAL, WAITING_ONCHAIN_SETTLEMENT}，hash 匹配且
           include_closed=False 省略；核对 peer 未误报 COOPERATIVE/UNCOOPERATIVE_LOCAL。
        4. 子场景 B（从 mempool 掉出）：强关 ch_evict 入池并停机 initiator，调用 clear_tx_pool
           使 tx_status 变为 None/unknown；记录代理游标后重启 initiator，>= 10s 内确认
           send_transaction == 0、持续轮询该 commitment、保持 ShuttingDown、原 funding 仍 live
           且 peer 仍 ChannelReady。
        5. 再次调用 shutdown_channel(force=True)，确认 send_transaction >= 1 且同一 commitment
           重新入池；挖至 commit_block + 4，断言 initiator 在单调 60s 内转为 Closed /
           {UNCOOPERATIVE_LOCAL, WAITING_ONCHAIN_SETTLEMENT} 且 peer 未误报本端/协作关闭。
        """
        # 1. 拓扑：initiator(经 CkbRpcProxy) -> peer，两条独立 1000/0 CKB 公开通道。
        ckb = self.node.getClient()
        proxy = self._start_proxy()

        peer = self._start_node("peer_mp", self.generate_account(1500))
        initiator = self._start_node(
            "init_mp", self.generate_account(3000), ckb_rpc_url=proxy.url
        )

        self.node.start_miner()
        ch_mempool = self.open_channel(
            initiator, peer, 1000 * CKB, 0, other_config={"public": True}
        )
        ch_evict = self.open_channel(
            initiator, peer, 1000 * CKB, 0, other_config={"public": True}
        )
        self._wait_channel_state(peer, ch_mempool, "ChannelReady", timeout=60)
        self._wait_channel_state(peer, ch_evict, "ChannelReady", timeout=60)
        self._stop_miner()

        mempool_ready = self._get_channel(initiator, ch_mempool)
        evict_ready = self._get_channel(initiator, ch_evict)
        assert mempool_ready is not None and evict_ready is not None
        mempool_funding = unpack_channel_outpoint(mempool_ready["channel_outpoint"])
        evict_funding = unpack_channel_outpoint(evict_ready["channel_outpoint"])
        mempool_recorded_hash = mempool_ready["latest_commitment_transaction_hash"]
        evict_recorded_hash = evict_ready["latest_commitment_transaction_hash"]

        # 2. 子场景 A：仍在 mempool 时重启，不主动重播但持续追踪。
        initiator.get_client().shutdown_channel(
            {"channel_id": ch_mempool, "force": True}
        )
        commit_tx_a = self._wait_pool_spend(mempool_funding, "ch_mempool funding")
        assert self._tx_has_commitment_lock(commit_tx_a)
        assert self._packed_commitment_hash(commit_tx_a) == mempool_recorded_hash

        before_a = self._wait_channel_state(
            initiator,
            ch_mempool,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        assert before_a["shutdown_transaction_hash"] is None
        assert tx_status(ckb, commit_tx_a) in ("pending", "proposed")

        self._stop_fiber(initiator)
        assert tx_status(ckb, commit_tx_a) in ("pending", "proposed")

        cursor_a = proxy.request_cursor()
        self._start_existing_fiber(initiator, peers=(), timeout=90)
        self._assert_stays_waiting_confirmation(initiator, ch_mempool, duration_s=10.0)
        assert proxy.recorded_requests(since=cursor_a, method="send_transaction") == []
        traced_a = [
            req
            for req in proxy.recorded_requests(since=cursor_a, method="get_transaction")
            if req["params"] and req["params"][0] == commit_tx_a
        ]
        assert len(traced_a) >= 2, f"期望至少 2 次 tracer 轮询，实际 {len(traced_a)}"
        assert tx_status(ckb, commit_tx_a) in ("pending", "proposed")

        # 3. 挖块至 commit_block + 4，确认 Path 1 关闭并核对对端视图。
        self._mine_until_committed([commit_tx_a])
        commit_block_a = self._commit_block(commit_tx_a)
        self._mine_to_height(commit_block_a + 4)

        closed_a = self._wait_channel_state(
            initiator,
            ch_mempool,
            "Closed",
            exact_flags=EXPECTED_LOCAL_CLOSE_FLAGS,
            timeout=60,
        )
        assert closed_a["shutdown_transaction_hash"] == commit_tx_a
        assert self._get_channel(initiator, ch_mempool, include_closed=False) is None
        peer_row_a = self._get_channel(peer, ch_mempool, include_closed=True)
        assert peer_row_a is not None
        if peer_row_a["state"]["state_name"] == "Closed":
            assert state_flags(peer_row_a) == EXPECTED_REMOTE_CLOSE_FLAGS, peer_row_a
            assert peer_row_a["shutdown_transaction_hash"] == commit_tx_a, peer_row_a
        else:
            assert peer_row_a["state"]["state_name"] == "ChannelReady", peer_row_a

        # 4. 子场景 B：停机后清池使 commitment 掉出，重启不主动重播且保持 ShuttingDown。
        initiator.get_client().shutdown_channel({"channel_id": ch_evict, "force": True})
        commit_tx_b = self._wait_pool_spend(evict_funding, "ch_evict funding")
        assert self._tx_has_commitment_lock(commit_tx_b)
        assert self._packed_commitment_hash(commit_tx_b) == evict_recorded_hash

        before_b = self._wait_channel_state(
            initiator,
            ch_evict,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        assert before_b["shutdown_transaction_hash"] is None
        assert tx_status(ckb, commit_tx_b) in ("pending", "proposed")

        self._stop_fiber(initiator)
        assert tx_status(ckb, commit_tx_b) in ("pending", "proposed")

        ckb.clear_tx_pool()
        assert tx_status(ckb, commit_tx_b) in (None, "unknown")

        cursor_b = proxy.request_cursor()
        self._start_existing_fiber(initiator, peers=(), timeout=90)
        self._assert_stays_waiting_confirmation(initiator, ch_evict, duration_s=10.0)
        assert proxy.recorded_requests(since=cursor_b, method="send_transaction") == []
        traced_b = [
            req
            for req in proxy.recorded_requests(since=cursor_b, method="get_transaction")
            if req["params"] and req["params"][0] == commit_tx_b
        ]
        assert (
            len(traced_b) >= 2
        ), f"期望掉池后至少 2 次 tracer 轮询，实际 {len(traced_b)}"
        assert tx_status(ckb, commit_tx_b) in (None, "unknown")
        live_funding_b = ckb.get_live_cell(
            evict_funding["index"], evict_funding["tx_hash"], False
        )
        assert live_funding_b["status"] == "live", live_funding_b
        peer_row_b_evicted = self._get_channel(peer, ch_evict, include_closed=True)
        assert peer_row_b_evicted is not None
        assert peer_row_b_evicted["state"]["state_name"] == "ChannelReady"

        # 5. 重新调用 force=True 升级 tracer 并广播同一 commitment，挖至 +4 后转 Closed。
        rebroadcast_cursor = proxy.request_cursor()
        initiator.get_client().shutdown_channel({"channel_id": ch_evict, "force": True})
        rebroadcast_tx = self._wait_pool_spend(
            evict_funding, "ch_evict rebroadcast funding"
        )
        assert (
            rebroadcast_tx == commit_tx_b
        ), f"期望重播同一 commitment: expected={commit_tx_b} got={rebroadcast_tx}"
        assert (
            len(
                proxy.recorded_requests(
                    since=rebroadcast_cursor, method="send_transaction"
                )
            )
            >= 1
        )

        self._mine_until_committed([commit_tx_b])
        commit_block_b = self._commit_block(commit_tx_b)
        self._mine_to_height(commit_block_b + 4)

        closed_b = self._wait_channel_state(
            initiator,
            ch_evict,
            "Closed",
            exact_flags=EXPECTED_LOCAL_CLOSE_FLAGS,
            timeout=60,
        )
        assert closed_b["shutdown_transaction_hash"] == commit_tx_b
        assert self._get_channel(initiator, ch_evict, include_closed=False) is None
        peer_row_b_final = self._get_channel(peer, ch_evict, include_closed=True)
        assert peer_row_b_final is not None
        if peer_row_b_final["state"]["state_name"] == "Closed":
            assert (
                state_flags(peer_row_b_final) == EXPECTED_REMOTE_CLOSE_FLAGS
            ), peer_row_b_final
            assert (
                peer_row_b_final["shutdown_transaction_hash"] == commit_tx_b
            ), peer_row_b_final
        else:
            assert (
                peer_row_b_final["state"]["state_name"] == "ChannelReady"
            ), peer_row_b_final

    # TEST-MAP: LFCR-04
    # TEST-MAP: LFCR-05
    def test_revoked_and_channel_ready_force_close_reconcile(self):
        """
        LFCR-04 与 LFCR-05 共享同一轮 ~300s 周期性关闭检查窗口，使用各自独立的新账户与节点对。

        1. 启动 rev 对（peer_rev 单独设 fiber_watchtower_check_interval_seconds=5，仅加速
           WatchtowerActor 扫描撤销交易）与 p2 对（默认配置），各开通 1000/1000 CKB 公开通道。
        2. LFCR-04 状态备份与推进：停机备份 initiator_rev 的 fiber 目录为状态 K；重启重连后向
           peer_rev 发送 200 CKB keysend 推进至状态 N > K（撤销 K），记录双方链上 CKB 余额后停矿。
        3. LFCR-04 广播旧承诺：停双端，将 initiator_rev 恢复至 K 备份并孤立启动；调用 force=True
           广播旧承诺 tx_K，核对 tx_K 消费原 funding 且去 deps 哈希匹配 K 记录，停机前后确认
           tx_K 未上链（此时目录为 K 的 pending-close 状态）。
        4. LFCR-05 备份 ChannelReady 并广播：停双端备份 initiator_p2 为 ChannelReady 快照；孤立
           启动调用 force=True 广播 tx_local，核对去 deps 哈希并停机前后确认未上链，随后恢复为
           ChannelReady 快照（重启时本地不含 ShuttingDown）。
        5. 离线挖块使 tx_K 与 tx_local 均上链，并推进至 max(commit_block) + 4。
        6. 孤立启动 initiator_p2（保持 peer_p2 离线避免重连干扰）与 peer_rev；等待 peer_rev
           的 watchtower 广播惩罚交易 rev_tx 消费 tx_K:0，验证 rev_tx 全部输出归属 peer_rev，
           挖块确认 rev_tx 并按精确公式核对双端链上余额（peer_rev 净增 funding - fee_k -
           fee_rev，initiator_rev 净增 0）。
        7. 在 rev_tx 已上链后孤立重启 initiator_rev（K 的 pending-close 目录），断言在单调
           60s 内转为 Closed，shutdown_transaction_hash == tx_K 且 != rev_tx。
        8. 核对 initiator_p2 在重启后 >= 15s 仍保持 ChannelReady（Path 1 未触发）。
        9. 等待共享的 ~300s 周期性关闭检查（单调 420s）：initiator_p2 经 Path 2 转为 Closed /
           {UNCOOPERATIVE_LOCAL, WAITING_ONCHAIN_SETTLEMENT} 且 hash == tx_local；peer_rev
           转为 Closed / {UNCOOPERATIVE_REMOTE, WAITING_ONCHAIN_SETTLEMENT} 且 hash == tx_K
           (!= rev_tx)；双方 include_closed=False 均省略对应通道。
        """
        # 1. 拓扑：initiator_rev -> peer_rev（LFCR-04）；initiator_p2 -> peer_p2（LFCR-05）。
        # 使用全新非矿工账户，确保 LFCR-04 链上余额核对不受出块奖励干扰。
        ckb = self.node.getClient()
        peer_rev = self._start_node(
            "peer_rev",
            self.generate_account(1500),
            # 仅加速 WatchtowerActor 扫描撤销交易；不影响硬编码 300s 的 CheckChannelsShutdown。
            extra_config={"fiber_watchtower_check_interval_seconds": 5},
        )
        initiator_rev = self._start_node("init_rev", self.generate_account(3000))
        peer_p2 = self._start_node("peer_p2", self.generate_account(1000))
        initiator_p2 = self._start_node("init_p2", self.generate_account(3000))

        peer_rev_lock = self.get_account_script(peer_rev.account_private)
        initiator_rev_lock = self.get_account_script(initiator_rev.account_private)

        self.node.start_miner()
        ch_rev = self.open_channel(
            initiator_rev,
            peer_rev,
            1000 * CKB,
            1000 * CKB,
            other_config={"public": True},
        )
        ch_p2 = self.open_channel(
            initiator_p2,
            peer_p2,
            1000 * CKB,
            1000 * CKB,
            other_config={"public": True},
        )
        self._wait_channel_state(peer_rev, ch_rev, "ChannelReady", timeout=60)
        self._wait_channel_state(peer_p2, ch_p2, "ChannelReady", timeout=60)

        rev_ready = self._get_channel(initiator_rev, ch_rev)
        p2_ready = self._get_channel(initiator_p2, ch_p2)
        assert rev_ready is not None and p2_ready is not None
        rev_funding = unpack_channel_outpoint(rev_ready["channel_outpoint"])
        p2_funding = unpack_channel_outpoint(p2_ready["channel_outpoint"])
        rev_funding_tx = ckb.get_transaction(rev_funding["tx_hash"])["transaction"]
        rev_funding_cap = int(
            rev_funding_tx["outputs"][int(rev_funding["index"], 16)]["capacity"], 16
        )

        # 2. LFCR-04：备份状态 K，再通过 200 CKB keysend 推进至 N > K。
        self._stop_fiber(initiator_rev)
        rev_fiber_dir = Path(initiator_rev.tmp_path) / "fiber"
        rev_backup_k = Path(initiator_rev.tmp_path) / "fiber.bak_k"
        shutil.copytree(rev_fiber_dir, rev_backup_k)
        self._start_existing_fiber(initiator_rev, peers=(peer_rev,), timeout=90)
        self._wait_channel_state(initiator_rev, ch_rev, "ChannelReady", timeout=60)
        self._wait_channel_state(peer_rev, ch_rev, "ChannelReady", timeout=60)

        self.send_payment(initiator_rev, peer_rev, 200 * CKB, True, None, 10)
        self.wait_channel_tlcs_settled(initiator_rev, ch_rev)
        self.wait_channel_tlcs_settled(peer_rev, ch_rev)
        self._stop_miner()

        # 等待索引器追平后再记录双方强关前链上余额。
        self._mine_blocks(1)
        peer_rev_chain_before = self._lock_capacity(peer_rev_lock)
        initiator_rev_chain_before = self._lock_capacity(initiator_rev_lock)

        # 3. LFCR-04：停双端避免重连触发 ChannelReestablish，恢复 K 并广播旧承诺 tx_K。
        self._stop_fiber(initiator_rev)
        self._stop_fiber(peer_rev)
        shutil.rmtree(rev_fiber_dir)
        shutil.copytree(rev_backup_k, rev_fiber_dir)

        self._start_existing_fiber(initiator_rev, peers=(), timeout=90)
        rev_k_row = self._get_channel(initiator_rev, ch_rev)
        assert rev_k_row is not None
        k_recorded_hash = rev_k_row["latest_commitment_transaction_hash"]

        initiator_rev.get_client().shutdown_channel(
            {"channel_id": ch_rev, "force": True}
        )
        tx_k = self._wait_pool_spend(rev_funding, "ch_rev funding")
        assert self._tx_has_commitment_lock(tx_k)
        assert self._packed_commitment_hash(tx_k) == k_recorded_hash

        rev_before_stop = self._wait_channel_state(
            initiator_rev,
            ch_rev,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        assert rev_before_stop["shutdown_transaction_hash"] is None
        assert tx_status(ckb, tx_k) in ("pending", "proposed")

        self._stop_fiber(initiator_rev)
        assert tx_status(ckb, tx_k) in ("pending", "proposed")

        # 4. LFCR-05：备份 ChannelReady，广播 tx_local 后停机并恢复为 ChannelReady 快照。
        p2_recorded_hash = p2_ready["latest_commitment_transaction_hash"]
        self._stop_fiber(peer_p2)
        self._stop_fiber(initiator_p2)
        p2_fiber_dir = Path(initiator_p2.tmp_path) / "fiber"
        p2_backup_ready = Path(initiator_p2.tmp_path) / "fiber.bak_ready"
        shutil.copytree(p2_fiber_dir, p2_backup_ready)

        self._start_existing_fiber(initiator_p2, peers=(), timeout=90)
        initiator_p2.get_client().shutdown_channel({"channel_id": ch_p2, "force": True})
        tx_local = self._wait_pool_spend(p2_funding, "ch_p2 funding")
        assert self._tx_has_commitment_lock(tx_local)
        assert self._packed_commitment_hash(tx_local) == p2_recorded_hash

        self._wait_channel_state(
            initiator_p2,
            ch_p2,
            "ShuttingDown",
            exact_flags=WAITING_CONFIRM_FLAGS,
            timeout=60,
        )
        assert tx_status(ckb, tx_local) in ("pending", "proposed")

        self._stop_fiber(initiator_p2)
        assert tx_status(ckb, tx_local) in ("pending", "proposed")

        shutil.rmtree(p2_fiber_dir)
        shutil.copytree(p2_backup_ready, p2_fiber_dir)

        # 5. 离线挖块使两笔 commitment 均上链，并推进至 max(commit_block) + 4。
        self._mine_until_committed([tx_k, tx_local])
        tx_k_block = self._commit_block(tx_k)
        tx_local_block = self._commit_block(tx_local)
        self._mine_to_height(max(tx_k_block, tx_local_block) + 4)

        # 6. 启动 initiator_p2（保持 peer_p2 离线）与 peer_rev，等待 rev_tx 上链并精确对账。
        p2_started_at = self._start_existing_fiber(initiator_p2, peers=(), timeout=90)
        assert self._poll_client(initiator_p2).list_peers()["peers"] == []

        self._start_existing_fiber(peer_rev, peers=(), timeout=90)
        tx_k_obj = ckb.get_transaction(tx_k)["transaction"]
        assert len(tx_k_obj["inputs"]) == 1 and len(tx_k_obj["outputs"]) == 1, tx_k_obj
        assert (
            tx_k_obj["outputs"][0]["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
        ), tx_k_obj["outputs"]
        tx_k_outpoint = {"tx_hash": tx_k, "index": "0x0"}
        rev_tx = self._wait_pool_spend(tx_k_outpoint, "tx_K commitment output")
        assert rev_tx != tx_k
        rev_tx_obj = ckb.get_transaction(rev_tx)["transaction"]
        assert rev_tx_obj["outputs"]
        assert all(
            out["lock"] == peer_rev_lock for out in rev_tx_obj["outputs"]
        ), rev_tx_obj["outputs"]

        self._mine_until_committed([rev_tx])
        assert tx_status(ckb, tx_k) == "committed"
        assert tx_status(ckb, rev_tx) == "committed"
        assert ckb.get_tip_block_number() >= tx_k_block + 4

        fee_k = self._tx_fee(tx_k)
        fee_rev = self._tx_fee(rev_tx)
        assert fee_k > 0 and fee_rev > 0, (fee_k, fee_rev)
        self.logger.info(
            "LFCR-04 balances: funding=%d fee_k=%d fee_rev=%d net=%d",
            rev_funding_cap,
            fee_k,
            fee_rev,
            rev_funding_cap - fee_k - fee_rev,
        )
        peer_rev_chain_after = self._lock_capacity(peer_rev_lock)
        initiator_rev_chain_after = self._lock_capacity(initiator_rev_lock)
        assert (
            peer_rev_chain_after - peer_rev_chain_before
            == rev_funding_cap - fee_k - fee_rev
        ), (
            f"peer_rev 惩罚余额不守恒: before={peer_rev_chain_before} "
            f"after={peer_rev_chain_after} funding={rev_funding_cap} "
            f"fee_k={fee_k} fee_rev={fee_rev}"
        )
        assert initiator_rev_chain_after == initiator_rev_chain_before, (
            f"initiator_rev 链上余额不应增加: before={initiator_rev_chain_before} "
            f"after={initiator_rev_chain_after}"
        )

        # 7. LFCR-04：在 rev_tx 已上链后重启 initiator_rev（K 的 pending-close 目录）。
        self._start_existing_fiber(initiator_rev, peers=(), timeout=90)
        rev_init_closed = self._wait_channel_state(
            initiator_rev,
            ch_rev,
            "Closed",
            exact_flags=EXPECTED_LOCAL_CLOSE_FLAGS,
            timeout=60,
        )
        assert rev_init_closed["shutdown_transaction_hash"] == tx_k, rev_init_closed
        assert rev_init_closed["shutdown_transaction_hash"] != rev_tx
        assert self._get_channel(initiator_rev, ch_rev, include_closed=False) is None

        # 8. LFCR-05：重启初期（>= 15s）应仍为 ChannelReady，证实 Path 1 未触发。
        remaining = 15.0 - (time.monotonic() - p2_started_at)
        if remaining > 0:
            time.sleep(remaining)
        assert self._poll_client(initiator_p2).list_peers()["peers"] == []
        p2_early = self._get_channel(initiator_p2, ch_p2, include_closed=True)
        assert p2_early is not None
        assert p2_early["state"]["state_name"] == "ChannelReady", p2_early

        # 9. 等待共享的 ~300s 周期性关闭检查（单调 420s），核对 LFCR-05 与 LFCR-04 终态。
        p2_closed = self._wait_channel_state(
            initiator_p2,
            ch_p2,
            "Closed",
            exact_flags=EXPECTED_LOCAL_CLOSE_FLAGS,
            timeout=420,
        )
        assert p2_closed["shutdown_transaction_hash"] == tx_local, p2_closed
        assert self._get_channel(initiator_p2, ch_p2, include_closed=False) is None
        assert (
            ckb.get_live_cell(p2_funding["index"], p2_funding["tx_hash"], False)[
                "status"
            ]
            == "unknown"
        )

        peer_rev_closed = self._wait_channel_state(
            peer_rev,
            ch_rev,
            "Closed",
            exact_flags=EXPECTED_REMOTE_CLOSE_FLAGS,
            timeout=420,
        )
        assert peer_rev_closed["shutdown_transaction_hash"] == tx_k, peer_rev_closed
        assert peer_rev_closed["shutdown_transaction_hash"] != rev_tx
        assert self._get_channel(peer_rev, ch_rev, include_closed=False) is None
