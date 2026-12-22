"""
协商关闭交易在 CKB 交易池未确认期间，一侧触发本地强关遭 PoolRejectedRBF (-1111)
拒绝且强关 tracer 达到终态 Rejected 后，原协商关闭交易随后上链确认的长期回归测试。

来源：nervosnetwork/fiber#1902（v0.11.0-rc2 在该顺序下永久卡死在
ShuttingDown / WAITING_COMMITMENT_CONFIRMATION），对照 Fiber develop
（PR #1832 + PR #1846）验证双端在有界时间内收敛为 Closed / COOPERATIVE、
shutdown_transaction_hash 指向协商关闭交易且双端链上余额与手续费严格守恒。
"""

from pathlib import Path
import re
import socket
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH, FiberTest, XUDT_TX_HASH
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.helper.channel_settlement import unpack_channel_outpoint
from framework.helper.fiber_ops import get_channel
from framework.helper.miner import block_template_transfer_to_submit_block
from framework.helper.udt_contract import UdtContract, issue_udt_tx
from framework.test_fiber import Fiber

CKB = 100000000
SECP256K1_CODE_HASH = (
    "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8"
)
# Fiber 中 CHECK_CHANNELS_SHUTDOWN_INTERVAL 编译期写死为 300s（network.rs），
# 且启动时与 ClosingTransactionFailed 后均不立即触发 CheckChannelsShutdown；
# 无活跃协商 tracer 的一侧只能依赖下一次 300s 周期巡检对账，故收敛窗口取 360s。
RECONCILE_TIMEOUT_SECONDS = 360
LOW_COMMITMENT_FEE_RATE = 1000
HIGH_COOP_CLOSE_FEE_RATE = 3000
EMPTY_BLOCKS_FOR_REJECTION = 5

_CLOSING_FAILED_RE = re.compile(
    r"Closing transaction failed for channel [^,]+, tx hash: Byte32\((0x[0-9a-fA-F]{64})\)"
)


class TestCooperativeCloseAfterRejectedForceClose(FiberTest):
    # 使用独立端口段并按测试方法单调递增 P2P 端口，避免 tentacle 0.7.8（默认关闭
    # SO_REUSEADDR）在 Linux 下跨用例或重启复用端口时撞上 TIME_WAIT。
    ckb_rpc_port = 8144
    ckb_p2p_port = 8155
    _port_offset = 0

    proxy1: CkbRpcProxy
    proxy2: CkbRpcProxy

    def setup_method(self, method):
        type(self)._port_offset += 10
        offset = type(self)._port_offset
        self.fiber1_rpc_port = 8600 + offset
        self.fiber1_p2p_port = 8601 + offset
        self.fiber2_rpc_port = 8602 + offset
        self.fiber2_p2p_port = 8603 + offset

        self.did_pass = None
        self.beginNum = hex(self.node.getClient().get_tip_block_number())
        self.fibers = []
        self.new_fibers = []

        # 双节点分别经只读 CkbRpcProxy 连接 CKB，不做任何错误注入，仅观测真实 RPC 交互。
        self.proxy1 = CkbRpcProxy(self.node.rpcUrl)
        self.proxy1.start()
        self.proxy2 = CkbRpcProxy(self.node.rpcUrl)
        self.proxy2.start()

        self.fiber1 = Fiber.init_by_port(
            self.fiber_version,
            self.account1_private_key,
            "fiber/node1",
            str(self.fiber1_rpc_port),
            str(self.fiber1_p2p_port),
        )
        self.fiber2 = Fiber.init_by_port(
            self.fiber_version,
            self.account2_private_key,
            "fiber/node2",
            str(self.fiber2_rpc_port),
            str(self.fiber2_p2p_port),
        )
        self.fibers.append(self.fiber1)
        self.fibers.append(self.fiber2)

        self.udtContract = UdtContract(XUDT_TX_HASH, 0)
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()

        self.node.getClient().clear_tx_pool()
        for _ in range(5):
            self.Miner.miner_with_version(self.node, "0x0")
        tx_hash = issue_udt_tx(
            self.udtContract,
            self.node.rpcUrl,
            self.fiber1.account_private,
            self.fiber1.account_private,
            1000 * CKB,
        )
        self.Miner.miner_until_tx_committed(self.node, tx_hash)
        self.node.start_miner()

        base_config = {
            "ckb_udt_whitelist": True,
            "ckb_tx_tracing_polling_interval_ms": 1000,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }
        base_config.update(self.start_fiber_config)

        config1 = {**base_config, "ckb_rpc_url": self.proxy1.url}
        config2 = {**base_config, "ckb_rpc_url": self.proxy2.url}

        self.fiber1.prepare(update_config=config1)
        self.fiber1.start(fnn_log_level=self.fnn_log_level)
        self.fiber2.prepare(update_config=config2)
        self.fiber2.start(fnn_log_level=self.fnn_log_level)
        self.logger.debug(f"\nSetting up method: {method.__name__}")

    def teardown_method(self, method):
        try:
            self.node.start_miner()
        except Exception:
            pass
        for attr in ("proxy1", "proxy2"):
            proxy = getattr(self, attr, None)
            if proxy is not None:
                proxy.stop()
        super().teardown_method(method)

    @staticmethod
    def _secp_lock(account):
        return {
            "code_hash": SECP256K1_CODE_HASH,
            "hash_type": "type",
            "args": account["lock_arg"],
        }

    def _wallet_capacity_shannons(self, lock_script):
        return int(
            self.node.getClient().get_cells_capacity(
                {"script": lock_script, "script_type": "lock"}
            )["capacity"],
            16,
        )

    @staticmethod
    def _wait_tcp_port_bindable(port, timeout=90):
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", int(port)))
                return
            except OSError as err:
                last_err = err
                time.sleep(0.5)
            finally:
                sock.close()
        raise TimeoutError(
            f"Port {port} did not become bindable within {timeout}s: {last_err}"
        )

    @staticmethod
    def _disconnect_peer_if_connected(initiator_of_close, target):
        """由对端先断开 P2P 连接，避免待重启节点监听端口进入 TIME_WAIT。"""
        try:
            target_pubkey = target.get_pubkey()
            peers = initiator_of_close.get_client().list_peers().get("peers") or []
            for peer in peers:
                if peer.get("pubkey") == target_pubkey:
                    peer_id = peer.get("peer_id")
                    if peer_id:
                        initiator_of_close.get_client().disconnect_peer(
                            {"peer_id": peer_id}
                        )
                    else:
                        initiator_of_close.get_client().disconnect_peer(
                            {"pubkey": target_pubkey}
                        )
                    time.sleep(0.5)
                    break
        except Exception:
            pass

    def _wait_node_rpc_ready(self, fiber, timeout=60):
        deadline = time.monotonic() + timeout
        last_err = None
        while time.monotonic() < deadline:
            try:
                return fiber.get_client().node_info()
            except Exception as err:
                last_err = err
                time.sleep(0.5)
        raise TimeoutError(
            f"Fiber RPC {fiber.rpc_port} not ready within {timeout}s: {last_err}"
        )

    def _wait_pending_coop_close_tx(self, funding_outpoint, timeout=60):
        """等待消费 funding_outpoint 的协商关闭交易进入 CKB 交易池 pending。"""
        ckb = self.node.getClient()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pool = ckb.get_raw_tx_pool()
            for tx_hash in pool.get("pending", []) + pool.get("proposed", []):
                tx_resp = ckb.get_transaction(tx_hash)
                if not tx_resp or not tx_resp.get("transaction"):
                    continue
                tx = tx_resp["transaction"]
                spends_funding = any(
                    inp["previous_output"] == funding_outpoint for inp in tx["inputs"]
                )
                if spends_funding:
                    assert tx_resp["tx_status"]["status"] == "pending", (
                        "预期协商关闭交易停留在 pending，实际状态："
                        f"{tx_resp['tx_status']}"
                    )
                    assert (
                        len(tx["outputs"]) == 2
                    ), f"预期协商关闭交易含双边 2 个输出，实际为 {len(tx['outputs'])}"
                    return tx_hash
            time.sleep(0.5)
        raise TimeoutError(
            f"未在 {timeout}s 内于 CKB 交易池观测到消费 {funding_outpoint} 的协商关闭交易"
        )

    def _mine_empty_blocks(self, count, coop_tx_hash):
        """在不打包任何提案与交易的前提下出 count 个空块，保持协商关闭交易为 pending。"""
        ckb = self.node.getClient()
        for idx in range(count):
            template = ckb.get_block_template()
            template["proposals"] = []
            template["transactions"] = []
            block = block_template_transfer_to_submit_block(
                template, "0x0", getattr(self.node, "virtual_clock", None)
            )
            ckb.submit_block(template["work_id"], block)

            target_tip = int(template["number"], 16)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                pool_tip = int(ckb.tx_pool_info()["tip_number"], 16)
                indexer_tip = int(ckb.get_indexer_tip()["block_number"], 16)
                if pool_tip >= target_tip and indexer_tip >= target_tip:
                    break
                time.sleep(0.1)
            else:
                raise TimeoutError(
                    f"第 {idx + 1} 个空块后 CKB 组件未同步到高度 {target_tip}"
                )

            coop_status = ckb.get_transaction(coop_tx_hash)["tx_status"]["status"]
            assert coop_status == "pending", (
                f"第 {idx + 1} 个空块后协商关闭交易 {coop_tx_hash} 不再是 pending，"
                f"当前为 {coop_status}"
            )

    def _wait_rbf_rejection_on_proxy(
        self, proxy, since_cursor, funding_outpoint, timeout=30
    ):
        """等待只读代理观测到针对同一 funding_outpoint 的承诺交易收到真实 -1111 PoolRejectedRBF。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            exchanges = proxy.recorded_exchanges(
                since=since_cursor, method="send_transaction"
            )
            for item in exchanges:
                err = item.get("error")
                if not isinstance(err, dict):
                    continue
                if err.get("code") != -1111:
                    continue
                if "PoolRejectedRBF" not in str(err.get("message", "")):
                    continue
                tx = (item.get("params") or [None])[0]
                if not isinstance(tx, dict):
                    continue
                spends_funding = any(
                    inp.get("previous_output") == funding_outpoint
                    for inp in tx.get("inputs", [])
                )
                outputs = tx.get("outputs", [])
                is_commitment_output = (
                    len(outputs) == 1
                    and outputs[0].get("lock", {}).get("code_hash")
                    == COMMIT_LOCK_CODE_HASH
                )
                if spends_funding and is_commitment_output:
                    return item
            time.sleep(0.5)
        raise TimeoutError(
            f"未在 {timeout}s 内于只读 CkbRpcProxy 观测到承诺交易的 -1111 PoolRejectedRBF 响应；"
            f"记录={proxy.recorded_exchanges(since=since_cursor, method='send_transaction')}"
        )

    def _wait_rejected_poll_on_proxy(self, proxy, since_cursor, timeout=15):
        """等待节点的 CkbTxTracingActor 至少完成一次返回 rejected 的 get_transaction 轮询，
        确保 tracer 在当前块高 H0 锁存 last_block 后再推进空块确认。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            exchanges = proxy.recorded_exchanges(
                since=since_cursor, method="get_transaction"
            )
            for item in exchanges:
                result = item.get("result")
                if not isinstance(result, dict):
                    continue
                tx_status = result.get("tx_status")
                if (
                    isinstance(tx_status, dict)
                    and tx_status.get("status") == "rejected"
                ):
                    # 留出 actor 处理本次轮询结果的极短窗口，避免空块先于 last_block 写入。
                    time.sleep(0.3)
                    return item
            time.sleep(0.2)
        raise TimeoutError(
            f"未在 {timeout}s 内于只读 CkbRpcProxy 观测到状态为 rejected 的 get_transaction 轮询"
        )

    @staticmethod
    def _wait_closing_tx_failed_log(fiber, log_offset, timeout=30):
        """等待节点日志记录 InFlightCkbTxActor 终态 Rejected / ClosingTransactionFailed。"""
        log_path = Path(fiber.tmp_path) / "node.log"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            content = log_path.read_text(errors="replace")[log_offset:]
            match = _CLOSING_FAILED_RE.search(content)
            if match and "final status Rejected" in content:
                return match.group(1)
            time.sleep(0.5)
        tail = log_path.read_text(errors="replace")[log_offset:][-2000:]
        raise TimeoutError(
            f"未在 {timeout}s 内于 {log_path} 观测到终态 Rejected / ClosingTransactionFailed；"
            f"日志末尾：\n{tail}"
        )

    def _wait_channel_shutting_down_waiting_confirmation(
        self, fiber, channel_id, timeout=30
    ):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = get_channel(fiber, channel_id)
            if (
                last["state"]["state_name"] == "ShuttingDown"
                and last["state"]["state_flags"] == "WAITING_COMMITMENT_CONFIRMATION"
            ):
                return last
            time.sleep(0.5)
        raise TimeoutError(
            f"通道 {channel_id} 未在 {timeout}s 内进入 ShuttingDown/WAITING_COMMITMENT_CONFIRMATION，"
            f"最后状态：{last}"
        )

    def _wait_tx_confirmed_with_depth(self, tx_hash, confirmations=6, timeout=60):
        ckb = self.node.getClient()
        deadline = time.monotonic() + timeout
        last_status = None
        while time.monotonic() < deadline:
            resp = ckb.get_transaction(tx_hash)
            last_status = resp["tx_status"] if resp else None
            if last_status and last_status.get("status") == "committed":
                block_num_hex = last_status.get("block_number")
                if block_num_hex is not None:
                    block_num = int(block_num_hex, 16)
                else:
                    block_num = int(
                        ckb.call("get_header", [last_status["block_hash"]])["number"],
                        16,
                    )
                tip_num = ckb.get_tip_block_number()
                if tip_num - block_num >= confirmations:
                    return resp["transaction"]
            time.sleep(0.5)
        raise TimeoutError(
            f"交易 {tx_hash} 未在 {timeout}s 内达到 {confirmations} 块确认，最后状态：{last_status}"
        )

    def _wait_cooperative_closed(self, fiber, channel_id, expected_tx_hash, timeout):
        started = time.monotonic()
        deadline = started + timeout
        last = None
        while time.monotonic() < deadline:
            last = get_channel(fiber, channel_id)
            if (
                last["state"]["state_name"] == "Closed"
                and last["state"]["state_flags"] == "COOPERATIVE"
                and last["shutdown_transaction_hash"] == expected_tx_hash
            ):
                elapsed = time.monotonic() - started
                self.logger.info(
                    "Node RPC %s reconciled channel %s to Closed/COOPERATIVE in %.1fs",
                    fiber.rpc_port,
                    channel_id,
                    elapsed,
                )
                return last
            time.sleep(1)
        raise AssertionError(
            f"节点 RPC {fiber.rpc_port} 的通道 {channel_id} 未在 {timeout}s 内收敛为协商 Closed；"
            f"预期 shutdown_transaction_hash={expected_tx_hash}，最后观测状态：{last}"
        )

    def _assert_cooperative_close_fields_and_balances(
        self,
        initiator_ch,
        acceptor_ch,
        coop_tx_hash,
        coop_tx,
        funding_outpoint,
        funding_capacity,
        initiator_lock,
        acceptor_lock,
        before_initiator_wallet,
        before_acceptor_wallet,
        expected_acceptor_total,
    ):
        for role_name, ch in (("initiator", initiator_ch), ("acceptor", acceptor_ch)):
            assert ch["state"]["state_name"] == "Closed", (role_name, ch["state"])
            assert ch["state"]["state_flags"] == "COOPERATIVE", (role_name, ch["state"])
            assert ch["shutdown_transaction_hash"] == coop_tx_hash, (
                role_name,
                ch["shutdown_transaction_hash"],
                coop_tx_hash,
            )
            assert ch["pending_tlcs"] == [], (role_name, ch["pending_tlcs"])
            assert ch["offered_tlc_balance"] == "0x0", (
                role_name,
                ch["offered_tlc_balance"],
            )
            assert ch["received_tlc_balance"] == "0x0", (
                role_name,
                ch["received_tlc_balance"],
            )

        assert any(
            inp["previous_output"] == funding_outpoint for inp in coop_tx["inputs"]
        ), f"协商关闭交易 {coop_tx_hash} 未消费原 funding outpoint {funding_outpoint}"
        assert len(coop_tx["outputs"]) == 2, coop_tx["outputs"]

        outputs_by_args = {
            out["lock"]["args"]: int(out["capacity"], 16) for out in coop_tx["outputs"]
        }
        assert initiator_lock["args"] in outputs_by_args, outputs_by_args
        assert acceptor_lock["args"] in outputs_by_args, outputs_by_args

        initiator_out = outputs_by_args[initiator_lock["args"]]
        acceptor_out = outputs_by_args[acceptor_lock["args"]]
        coop_fee = funding_capacity - initiator_out - acceptor_out
        assert coop_fee > 0, (
            f"协商关闭手续费应大于 0：funding={funding_capacity}, "
            f"initiator_out={initiator_out}, acceptor_out={acceptor_out}"
        )
        assert (
            acceptor_out == expected_acceptor_total
        ), f"acceptor 链上实收不符：实收 {acceptor_out}，预期 {expected_acceptor_total}"
        assert initiator_out + acceptor_out + coop_fee == funding_capacity

        # 等待索引器追平最新块后核对双端钱包链上增量。
        ckb = self.node.getClient()
        tip = ckb.get_tip_block_number()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if int(ckb.get_indexer_tip()["block_number"], 16) >= tip:
                break
            time.sleep(0.1)

        after_initiator_wallet = self._wallet_capacity_shannons(initiator_lock)
        after_acceptor_wallet = self._wallet_capacity_shannons(acceptor_lock)
        assert after_initiator_wallet - before_initiator_wallet == initiator_out, (
            f"initiator 钱包增量不符：before={before_initiator_wallet}, "
            f"after={after_initiator_wallet}, expected_delta={initiator_out}"
        )
        assert after_acceptor_wallet - before_acceptor_wallet == acceptor_out, (
            f"acceptor 钱包增量不符：before={before_acceptor_wallet}, "
            f"after={after_acceptor_wallet}, expected_delta={acceptor_out}"
        )
        self.logger.info(
            "Verified cooperative close reconciliation: coop_tx=%s funding=%d "
            "initiator_out=%d acceptor_out=%d fee=%d",
            coop_tx_hash,
            funding_capacity,
            initiator_out,
            acceptor_out,
            coop_fee,
        )

    # TEST-MAP: COOP-CLOSE-RACE-01
    def test_acceptor_reconciles_cooperative_close_after_rejected_force_close(self):
        """
        拓扑：initiator (fiber1) <--- V2 CKB 通道 (1000 CKB + min_deposit, public) ---> acceptor (fiber2)
        （acceptor 作为出站建连方，避免其重启时监听端口进入 TIME_WAIT）
        """
        initiator = self.fiber1
        acceptor = self.fiber2
        initiator_lock = self._secp_lock(self.account1)
        acceptor_lock = self._secp_lock(self.account2)

        # 1. acceptor 主动连入 initiator，由 initiator 开立低 commitment 费率（1000）的 V2 CKB 公开通道。
        acceptor.connect_peer(initiator)
        time.sleep(1)
        funding_amount = 1000 * CKB + DEFAULT_MIN_DEPOSIT_CKB
        self.open_channel(
            initiator,
            acceptor,
            funding_amount,
            0,
            other_config={
                "public": True,
                "commitment_fee_rate": hex(LOW_COMMITMENT_FEE_RATE),
            },
        )
        channel_id = initiator.get_client().list_channels(
            {"pubkey": acceptor.get_pubkey()}
        )["channels"][0]["channel_id"]

        # 2. 完成一笔 200 CKB 付款，构造双边非零余额拆分与 commitment_number > 0。
        payment_amount = 200 * CKB
        invoice = acceptor.get_client().new_invoice(
            {
                "amount": hex(payment_amount),
                "currency": "Fibd",
                "description": "coop-close-race-01",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        payment = initiator.get_client().send_payment(
            {"invoice": invoice["invoice_address"]}
        )
        self.wait_payment_state(initiator, payment["payment_hash"], "Success")

        pre_init_ch = get_channel(initiator, channel_id)
        pre_acc_ch = get_channel(acceptor, channel_id)
        funding_outpoint = unpack_channel_outpoint(pre_init_ch["channel_outpoint"])
        funding_tx = self.node.getClient().get_transaction(funding_outpoint["tx_hash"])[
            "transaction"
        ]
        funding_capacity = int(
            funding_tx["outputs"][int(funding_outpoint["index"], 16)]["capacity"], 16
        )
        expected_acceptor_total = (
            int(pre_acc_ch["local_balance"], 16) + DEFAULT_MIN_DEPOSIT_CKB
        )
        before_initiator_wallet = self._wallet_capacity_shannons(initiator_lock)
        before_acceptor_wallet = self._wallet_capacity_shannons(acceptor_lock)

        # 3. 暂停出块，initiator 以更高费率（3000）发起协商关闭，等待协商交易进入交易池 pending。
        self.node.stop_miner()
        initiator.get_client().shutdown_channel(
            {
                "channel_id": channel_id,
                "close_script": initiator_lock,
                "fee_rate": hex(HIGH_COOP_CLOSE_FEE_RATE),
            }
        )
        coop_tx_hash = self._wait_pending_coop_close_tx(funding_outpoint)
        self._wait_channel_shutting_down_waiting_confirmation(initiator, channel_id)
        self._wait_channel_shutting_down_waiting_confirmation(acceptor, channel_id)

        # 4. 停 initiator 并重启 acceptor：清掉 acceptor 内存中的协商关闭 tracer，同时阻止
        #    重连触发 progress_close_v2 重建协商 tracer，精确落入无活跃协商 tracer 状态。
        initiator.stop()
        acceptor.stop()
        self._wait_tcp_port_bindable(self.fiber2_p2p_port)
        acceptor.start(fnn_log_level=self.fnn_log_level)
        self._wait_node_rpc_ready(acceptor)
        assert (
            self.node.getClient().get_transaction(coop_tx_hash)["tx_status"]["status"]
            == "pending"
        )

        # 5. acceptor 触发本地强关：本地承诺交易费率（1000）低于池中协商关闭交易（3000），
        #    经只读代理验证收到真实 CKB -1111 PoolRejectedRBF；连续出 5 个空块使强关 tracer
        #    到达终态 Rejected 且协商交易仍为 pending，同时验证 Rejected 本身不误判 Closed。
        proxy_cursor = self.proxy2.exchange_cursor()
        log_offset = (Path(acceptor.tmp_path) / "node.log").stat().st_size
        acceptor.get_client().shutdown_channel(
            {"channel_id": channel_id, "force": True}
        )
        self._wait_rbf_rejection_on_proxy(self.proxy2, proxy_cursor, funding_outpoint)
        self._wait_rejected_poll_on_proxy(self.proxy2, proxy_cursor)
        self._mine_empty_blocks(EMPTY_BLOCKS_FOR_REJECTION, coop_tx_hash)
        rejected_tx_hash = self._wait_closing_tx_failed_log(acceptor, log_offset)
        assert rejected_tx_hash != coop_tx_hash

        rejected_tx_status = self.node.getClient().get_transaction(rejected_tx_hash)[
            "tx_status"
        ]
        assert rejected_tx_status["status"] == "rejected", rejected_tx_status
        assert "RBFRejected" in str(
            rejected_tx_status.get("reason", "")
        ), rejected_tx_status

        acc_before_confirm = get_channel(acceptor, channel_id)
        assert acc_before_confirm["state"]["state_name"] == "ShuttingDown"
        assert (
            acc_before_confirm["state"]["state_flags"]
            == "WAITING_COMMITMENT_CONFIRMATION"
        )
        assert acc_before_confirm["shutdown_transaction_hash"] is None

        # 6. 重启 initiator 并恢复出块使原协商关闭交易确认；360s 内（覆盖 300s CheckChannelsShutdown 周期）双端均须收敛为协商 Closed。
        self._wait_tcp_port_bindable(self.fiber1_p2p_port)
        initiator.start(fnn_log_level=self.fnn_log_level)
        self._wait_node_rpc_ready(initiator)
        self.node.start_miner()
        coop_tx = self._wait_tx_confirmed_with_depth(coop_tx_hash, confirmations=6)

        init_closed = self._wait_cooperative_closed(
            initiator, channel_id, coop_tx_hash, RECONCILE_TIMEOUT_SECONDS
        )
        acc_closed = self._wait_cooperative_closed(
            acceptor, channel_id, coop_tx_hash, RECONCILE_TIMEOUT_SECONDS
        )
        self._assert_cooperative_close_fields_and_balances(
            init_closed,
            acc_closed,
            coop_tx_hash,
            coop_tx,
            funding_outpoint,
            funding_capacity,
            initiator_lock,
            acceptor_lock,
            before_initiator_wallet,
            before_acceptor_wallet,
            expected_acceptor_total,
        )

        # 7. 确认后再重启 acceptor 复查，确保收口状态持久化不回退。
        self._disconnect_peer_if_connected(initiator, acceptor)
        acceptor.stop()
        self._wait_tcp_port_bindable(self.fiber2_p2p_port)
        acceptor.start(fnn_log_level=self.fnn_log_level)
        self._wait_node_rpc_ready(acceptor)
        for ch in (
            get_channel(initiator, channel_id),
            get_channel(acceptor, channel_id),
        ):
            assert ch["state"]["state_name"] == "Closed", ch
            assert ch["state"]["state_flags"] == "COOPERATIVE", ch
            assert ch["shutdown_transaction_hash"] == coop_tx_hash, ch

    # TEST-MAP: COOP-CLOSE-RACE-02
    def test_initiator_reconciles_cooperative_close_after_rejected_force_close(self):
        """
        拓扑：initiator (fiber1) <--- V2 CKB 通道 (1000 CKB + min_deposit, public) ---> acceptor (fiber2)
        （initiator 作为出站建连方，避免其重启时监听端口进入 TIME_WAIT）
        """
        initiator = self.fiber1
        acceptor = self.fiber2
        initiator_lock = self._secp_lock(self.account1)
        acceptor_lock = self._secp_lock(self.account2)

        # 1. initiator 主动连入 acceptor，开立低 commitment 费率（1000）的 V2 CKB 公开通道。
        initiator.connect_peer(acceptor)
        time.sleep(1)
        funding_amount = 1000 * CKB + DEFAULT_MIN_DEPOSIT_CKB
        self.open_channel(
            initiator,
            acceptor,
            funding_amount,
            0,
            other_config={
                "public": True,
                "commitment_fee_rate": hex(LOW_COMMITMENT_FEE_RATE),
            },
        )
        channel_id = initiator.get_client().list_channels(
            {"pubkey": acceptor.get_pubkey()}
        )["channels"][0]["channel_id"]

        # 2. 完成一笔 200 CKB 付款，构造双边非零余额拆分与 commitment_number > 0。
        payment_amount = 200 * CKB
        invoice = acceptor.get_client().new_invoice(
            {
                "amount": hex(payment_amount),
                "currency": "Fibd",
                "description": "coop-close-race-02",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        payment = initiator.get_client().send_payment(
            {"invoice": invoice["invoice_address"]}
        )
        self.wait_payment_state(initiator, payment["payment_hash"], "Success")

        pre_init_ch = get_channel(initiator, channel_id)
        pre_acc_ch = get_channel(acceptor, channel_id)
        funding_outpoint = unpack_channel_outpoint(pre_init_ch["channel_outpoint"])
        funding_tx = self.node.getClient().get_transaction(funding_outpoint["tx_hash"])[
            "transaction"
        ]
        funding_capacity = int(
            funding_tx["outputs"][int(funding_outpoint["index"], 16)]["capacity"], 16
        )
        expected_acceptor_total = (
            int(pre_acc_ch["local_balance"], 16) + DEFAULT_MIN_DEPOSIT_CKB
        )
        before_initiator_wallet = self._wallet_capacity_shannons(initiator_lock)
        before_acceptor_wallet = self._wallet_capacity_shannons(acceptor_lock)

        # 3. 暂停出块，initiator 以更高费率（3000）发起协商关闭，等待协商交易进入交易池 pending。
        self.node.stop_miner()
        initiator.get_client().shutdown_channel(
            {
                "channel_id": channel_id,
                "close_script": initiator_lock,
                "fee_rate": hex(HIGH_COOP_CLOSE_FEE_RATE),
            }
        )
        coop_tx_hash = self._wait_pending_coop_close_tx(funding_outpoint)
        self._wait_channel_shutting_down_waiting_confirmation(initiator, channel_id)
        self._wait_channel_shutting_down_waiting_confirmation(acceptor, channel_id)

        # 4. 停 acceptor 并重启 initiator：清除 initiator 内存中的协商关闭 tracer。
        acceptor.stop()
        initiator.stop()
        self._wait_tcp_port_bindable(self.fiber1_p2p_port)
        initiator.start(fnn_log_level=self.fnn_log_level)
        self._wait_node_rpc_ready(initiator)
        assert (
            self.node.getClient().get_transaction(coop_tx_hash)["tx_status"]["status"]
            == "pending"
        )

        # 5. initiator 触发本地强关，观测真实 -1111 PoolRejectedRBF 并出 5 个空块使强关终态 Rejected。
        proxy_cursor = self.proxy1.exchange_cursor()
        log_offset = (Path(initiator.tmp_path) / "node.log").stat().st_size
        initiator.get_client().shutdown_channel(
            {"channel_id": channel_id, "force": True}
        )
        self._wait_rbf_rejection_on_proxy(self.proxy1, proxy_cursor, funding_outpoint)
        self._wait_rejected_poll_on_proxy(self.proxy1, proxy_cursor)
        self._mine_empty_blocks(EMPTY_BLOCKS_FOR_REJECTION, coop_tx_hash)
        rejected_tx_hash = self._wait_closing_tx_failed_log(initiator, log_offset)
        assert rejected_tx_hash != coop_tx_hash

        rejected_tx_status = self.node.getClient().get_transaction(rejected_tx_hash)[
            "tx_status"
        ]
        assert rejected_tx_status["status"] == "rejected", rejected_tx_status
        assert "RBFRejected" in str(
            rejected_tx_status.get("reason", "")
        ), rejected_tx_status

        init_before_confirm = get_channel(initiator, channel_id)
        assert init_before_confirm["state"]["state_name"] == "ShuttingDown"
        assert (
            init_before_confirm["state"]["state_flags"]
            == "WAITING_COMMITMENT_CONFIRMATION"
        )
        assert init_before_confirm["shutdown_transaction_hash"] is None

        # 6. 重启 acceptor 并恢复出块确认协商关闭交易；360s 内（覆盖 300s CheckChannelsShutdown 周期）双端均须收敛为协商 Closed。
        self._wait_tcp_port_bindable(self.fiber2_p2p_port)
        acceptor.start(fnn_log_level=self.fnn_log_level)
        self._wait_node_rpc_ready(acceptor)
        self.node.start_miner()
        coop_tx = self._wait_tx_confirmed_with_depth(coop_tx_hash, confirmations=6)

        init_closed = self._wait_cooperative_closed(
            initiator, channel_id, coop_tx_hash, RECONCILE_TIMEOUT_SECONDS
        )
        acc_closed = self._wait_cooperative_closed(
            acceptor, channel_id, coop_tx_hash, RECONCILE_TIMEOUT_SECONDS
        )
        self._assert_cooperative_close_fields_and_balances(
            init_closed,
            acc_closed,
            coop_tx_hash,
            coop_tx,
            funding_outpoint,
            funding_capacity,
            initiator_lock,
            acceptor_lock,
            before_initiator_wallet,
            before_acceptor_wallet,
            expected_acceptor_total,
        )

        # 7. 确认后再重启 initiator 复查，确保收口状态持久化不回退。
        self._disconnect_peer_if_connected(acceptor, initiator)
        initiator.stop()
        self._wait_tcp_port_bindable(self.fiber1_p2p_port)
        initiator.start(fnn_log_level=self.fnn_log_level)
        self._wait_node_rpc_ready(initiator)
        for ch in (
            get_channel(initiator, channel_id),
            get_channel(acceptor, channel_id),
        ):
            assert ch["state"]["state_name"] == "Closed", ch
            assert ch["state"]["state_flags"] == "COOPERATIVE", ch
            assert ch["shutdown_transaction_hash"] == coop_tx_hash, ch

    # TEST-MAP: COOP-CLOSE-RACE-03
    def test_in_place_rejected_force_close_does_not_block_cooperative_close(self):
        """
        拓扑：initiator (fiber1) <--- V2 CKB 通道 (1000 CKB + min_deposit, public) ---> acceptor (fiber2)
        （全程不重启节点，验证活跃协商 tracer 与被拒强关并存时的双端收口）
        """
        initiator = self.fiber1
        acceptor = self.fiber2
        initiator_lock = self._secp_lock(self.account1)
        acceptor_lock = self._secp_lock(self.account2)

        # 1. 建立低 commitment 费率（1000）的 V2 CKB 公开通道并完成一笔 200 CKB 付款。
        initiator.connect_peer(acceptor)
        time.sleep(1)
        funding_amount = 1000 * CKB + DEFAULT_MIN_DEPOSIT_CKB
        self.open_channel(
            initiator,
            acceptor,
            funding_amount,
            0,
            other_config={
                "public": True,
                "commitment_fee_rate": hex(LOW_COMMITMENT_FEE_RATE),
            },
        )
        channel_id = initiator.get_client().list_channels(
            {"pubkey": acceptor.get_pubkey()}
        )["channels"][0]["channel_id"]

        payment_amount = 200 * CKB
        invoice = acceptor.get_client().new_invoice(
            {
                "amount": hex(payment_amount),
                "currency": "Fibd",
                "description": "coop-close-race-03",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        payment = initiator.get_client().send_payment(
            {"invoice": invoice["invoice_address"]}
        )
        self.wait_payment_state(initiator, payment["payment_hash"], "Success")

        pre_init_ch = get_channel(initiator, channel_id)
        pre_acc_ch = get_channel(acceptor, channel_id)
        funding_outpoint = unpack_channel_outpoint(pre_init_ch["channel_outpoint"])
        funding_tx = self.node.getClient().get_transaction(funding_outpoint["tx_hash"])[
            "transaction"
        ]
        funding_capacity = int(
            funding_tx["outputs"][int(funding_outpoint["index"], 16)]["capacity"], 16
        )
        expected_acceptor_total = (
            int(pre_acc_ch["local_balance"], 16) + DEFAULT_MIN_DEPOSIT_CKB
        )
        before_initiator_wallet = self._wallet_capacity_shannons(initiator_lock)
        before_acceptor_wallet = self._wallet_capacity_shannons(acceptor_lock)

        # 2. 暂停出块，initiator 以更高费率（3000）发起协商关闭，等待协商交易停留在池中 pending。
        self.node.stop_miner()
        initiator.get_client().shutdown_channel(
            {
                "channel_id": channel_id,
                "close_script": initiator_lock,
                "fee_rate": hex(HIGH_COOP_CLOSE_FEE_RATE),
            }
        )
        coop_tx_hash = self._wait_pending_coop_close_tx(funding_outpoint)
        self._wait_channel_shutting_down_waiting_confirmation(initiator, channel_id)
        self._wait_channel_shutting_down_waiting_confirmation(acceptor, channel_id)

        # 3. 不重启节点，acceptor 原地触发强关并观测真实 -1111 PoolRejectedRBF；
        #    出 5 个空块使强关 tracer 到达终态 Rejected 且协商交易仍为 pending。
        proxy_cursor = self.proxy2.exchange_cursor()
        log_offset = (Path(acceptor.tmp_path) / "node.log").stat().st_size
        acceptor.get_client().shutdown_channel(
            {"channel_id": channel_id, "force": True}
        )
        self._wait_rbf_rejection_on_proxy(self.proxy2, proxy_cursor, funding_outpoint)
        self._wait_rejected_poll_on_proxy(self.proxy2, proxy_cursor)
        self._mine_empty_blocks(EMPTY_BLOCKS_FOR_REJECTION, coop_tx_hash)
        rejected_tx_hash = self._wait_closing_tx_failed_log(acceptor, log_offset)
        assert rejected_tx_hash != coop_tx_hash

        rejected_tx_status = self.node.getClient().get_transaction(rejected_tx_hash)[
            "tx_status"
        ]
        assert rejected_tx_status["status"] == "rejected", rejected_tx_status
        assert "RBFRejected" in str(
            rejected_tx_status.get("reason", "")
        ), rejected_tx_status

        acc_before_confirm = get_channel(acceptor, channel_id)
        assert acc_before_confirm["state"]["state_name"] == "ShuttingDown"
        assert (
            acc_before_confirm["state"]["state_flags"]
            == "WAITING_COMMITMENT_CONFIRMATION"
        )
        assert acc_before_confirm["shutdown_transaction_hash"] is None

        # 4. 恢复出块确认协商关闭交易，验证双端收敛为协商 Closed 且余额与手续费严格守恒。
        self.node.start_miner()
        coop_tx = self._wait_tx_confirmed_with_depth(coop_tx_hash, confirmations=6)

        init_closed = self._wait_cooperative_closed(
            initiator, channel_id, coop_tx_hash, RECONCILE_TIMEOUT_SECONDS
        )
        acc_closed = self._wait_cooperative_closed(
            acceptor, channel_id, coop_tx_hash, RECONCILE_TIMEOUT_SECONDS
        )
        self._assert_cooperative_close_fields_and_balances(
            init_closed,
            acc_closed,
            coop_tx_hash,
            coop_tx,
            funding_outpoint,
            funding_capacity,
            initiator_lock,
            acceptor_lock,
            before_initiator_wallet,
            before_acceptor_wallet,
            expected_acceptor_total,
        )
