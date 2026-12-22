"""MPP 付款重启后失败分片恢复的黑盒回归用例。

覆盖 nervosnetwork/fiber#1900（Fixes #1856，对应 acceptance-internal#1864）已确认的
A 类纯黑盒场景（MPPR-01 ~ MPPR-05）：
- MPPR-01：真 2 分片（1 片经 hold 中继在途 + 1 片经 4 条无出向余额中继通道耗尽失败）
  重启后重连备选通道，精确补发剩余金额并完成双端资金守恒结算。
- MPPR-02：无关通道先上线并在 10s 全局防抖窗口内多次断连重连抖动不误判付款失败，
  随后可用备选通道上线经尾部防抖扫描恢复并结算。
- MPPR-03：重启后通过 open_channel 新建直连通道就绪触发恢复与双端资金守恒结算。
- MPPR-04：替换分片已在途（剩余待补金额归零）且越过 10s 防抖窗口后再次收到无关通道上线，
  不重复发片、不报错失败，最终精确结算。
- MPPR-05：两笔并发 MPP 付款在重启后各自独立恢复与独立结算，互不串扰且资金守恒。

注：MPPR-06 ~ MPPR-10 涉及待确认的上游缺陷与契约边界，暂保留在评审文档中未自动化。
"""

import socket
import time

from framework.basic_fiber import FiberTest, XUDT_TX_HASH
from framework.fiber_rpc import FiberRPCClient, FiberRPCTransportError
from framework.helper.fiber_ops import (
    calculate_payment_hash,
    clear_bootnodes,
    get_channel,
    wait_for_result,
)
from framework.helper.udt_contract import UdtContract
from framework.test_fiber import Fiber

CKB = 100_000_000
MPP_DEBOUNCE_SECONDS = 10
DEBOUNCE_WAIT_BUFFER_SECONDS = 2


class TestMppRestartRecovery(FiberTest):
    """MPP 付款重启后失败分片恢复的真实节点黑盒回归。"""

    # 独立端口段，与仓库既有 devnet 套件互不重叠。
    tmp_path_name = "tmp-mpp-restart-recovery"
    ckb_rpc_port = 40114
    ckb_p2p_port = 40125
    fiber1_rpc_port = 40228
    fiber1_p2p_port = 40227
    fiber2_rpc_port = 40229
    fiber2_p2p_port = 40230
    extra_fiber_rpc_port = 40251
    extra_fiber_p2p_port = 40402
    fnn_log_level = "info"

    # 跨方法单调递增端口偏移，避免 tentacle 0.7.8（关闭 SO_REUSEADDR）在 Linux TIME_WAIT 触发 AddrInUse。
    _next_port_offset = 0

    def setup_method(self, method):
        self.did_pass = None
        self.beginNum = hex(self.node.getClient().get_tip_block_number())
        self.fibers = []
        self.new_fibers = []
        self.udtContract = UdtContract(XUDT_TX_HASH, 0)
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        self._base_udt_config = {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }
        self.node.getClient().clear_tx_pool()
        for _ in range(5):
            self.Miner.miner_with_version(self.node, "0x0")
        self.node.start_miner()
        self.logger.info("Setting up %s", method.__name__)

    def teardown_method(self, method):
        try:
            super().teardown_method(method)
        finally:
            self.node.stop_miner()

    @staticmethod
    def _poll_client(fiber: Fiber, timeout: float = 10.0) -> FiberRPCClient:
        return FiberRPCClient(
            f"http://127.0.0.1:{fiber.rpc_port}",
            try_count=1,
            timeout=timeout,
        )

    @staticmethod
    def _p2p_port(fiber: Fiber) -> int:
        return int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])

    @staticmethod
    def _wait_local_port_bindable(port: int, timeout: float = 120.0):
        """等待端口在无 SO_REUSEADDR 下可重新绑定，防止重启触发 AddrInUse。"""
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
        raise TimeoutError(f"Port 127.0.0.1:{port} remained unbindable for {timeout}s")

    def _start_role_node(
        self, role: str, ckb_balance: int = 20000, timeout: int = 90
    ) -> Fiber:
        idx = type(self)._next_port_offset
        type(self)._next_port_offset += 1
        rpc_port = str(self.extra_fiber_rpc_port + idx)
        p2p_port = str(self.extra_fiber_p2p_port + idx)
        private_key = self.generate_account(ckb_balance)
        fiber = Fiber.init_by_port(
            self.fiber_version,
            private_key,
            f"fiber/{role}_{idx}",
            rpc_port,
            p2p_port,
        )
        self.fibers.append(fiber)
        fiber.prepare(update_config=dict(self._base_udt_config))
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=timeout)
        self._wait_rpc_ready(fiber, timeout=timeout)
        fiber.get_client().try_count = 20
        fiber.get_client().timeout = 10
        return fiber

    def _wait_rpc_ready(self, fiber: Fiber, timeout: float = 90.0):
        client = self._poll_client(fiber, timeout=10.0)

        def read():
            try:
                return client.node_info()
            except FiberRPCTransportError:
                return None

        return wait_for_result(f"节点 {fiber.tmp_path} RPC 就绪", read, timeout=timeout)

    def _stop_node(self, fiber: Fiber):
        fiber.stop()
        self._wait_local_port_bindable(self._p2p_port(fiber), timeout=120.0)

    def _start_stopped_node(
        self, fiber: Fiber, *, dial_peers: tuple[Fiber, ...] = (), timeout: int = 90
    ):
        """保留数据目录启动节点，清空 bootnodes 并仅主动出站连接指定对端。"""
        clear_bootnodes(f"{fiber.tmp_path}/config.yml")
        self._wait_local_port_bindable(self._p2p_port(fiber), timeout=120.0)
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=timeout)
        self._wait_rpc_ready(fiber, timeout=timeout)
        for peer in dial_peers:
            fiber.connect_peer(peer)

    def _wait_peer_connected(self, left: Fiber, right: Fiber, timeout: float = 60.0):
        left_client = self._poll_client(left)
        right_client = self._poll_client(right)
        left_pubkey = left.get_pubkey()
        right_pubkey = right.get_pubkey()

        def read():
            left_peers = {p["pubkey"] for p in left_client.list_peers()["peers"]}
            right_peers = {p["pubkey"] for p in right_client.list_peers()["peers"]}
            return right_pubkey in left_peers and left_pubkey in right_peers

        wait_for_result("双端对等节点连接就绪", read, timeout=timeout)

    def _wait_channel_ready_both_ends(
        self, left: Fiber, right: Fiber, channel_id: str, timeout: float = 120.0
    ):
        left_client = self._poll_client(left)
        right_client = self._poll_client(right)

        def read():
            left_ch = next(
                (
                    c
                    for c in left_client.list_channels({"include_closed": True})[
                        "channels"
                    ]
                    if c["channel_id"] == channel_id
                ),
                None,
            )
            right_ch = next(
                (
                    c
                    for c in right_client.list_channels({"include_closed": True})[
                        "channels"
                    ]
                    if c["channel_id"] == channel_id
                ),
                None,
            )
            if not left_ch or not right_ch:
                return None
            if (
                left_ch["state"]["state_name"] == "ChannelReady"
                and right_ch["state"]["state_name"] == "ChannelReady"
            ):
                return left_ch, right_ch
            return None

        return wait_for_result(
            f"通道 {channel_id} 双端 ChannelReady", read, timeout=timeout
        )

    def _open_channel_checked(
        self,
        left: Fiber,
        right: Fiber,
        left_balance: int,
        right_balance: int = 0,
        left_fee: int = 0,
        right_fee: int = 0,
    ) -> str:
        """先确保双端完成连接握手再开通道，避免 Init 未到达导致 open_channel 重试耗尽。"""
        left.connect_peer(right)
        self._wait_peer_connected(left, right, timeout=60.0)
        return self.open_channel(
            left, right, left_balance, right_balance, left_fee, right_fee
        )

    def _wait_route_ready(
        self,
        sender: Fiber,
        hops: list[tuple[Fiber, str | None]],
        amount: int = CKB,
        timeout: float = 120.0,
    ):
        """使用 build_router 验证内存路由图已同步指定路径，不轮询 graph_channels。"""
        client = self._poll_client(sender)
        hops_info = []
        for hop_node, outpoint in hops:
            entry = {"pubkey": hop_node.get_pubkey()}
            if outpoint is not None:
                entry["channel_outpoint"] = outpoint
            hops_info.append(entry)
        last_error: list[str] = []

        def read():
            try:
                res = client.build_router(
                    {"amount": hex(amount), "hops_info": hops_info}
                )
                return res if res and res.get("router_hops") else None
            except Exception as exc:
                last_error[:] = [str(exc)]
                return None

        try:
            return wait_for_result("路由路径 build_router 可达", read, timeout=timeout)
        except AssertionError as exc:
            detail = last_error[0] if last_error else "unknown"
            raise AssertionError(
                f"{exc}; hops_info={hops_info}; last_error={detail}"
            ) from exc

    def _wait_route_unavailable(
        self,
        sender: Fiber,
        hop_pubkeys: list[str],
        amount: int = CKB,
        timeout: float = 60.0,
    ):
        """使用 build_router 验证内存路由图已将下线路径移除，不轮询 graph_channels。"""
        client = self._poll_client(sender)
        hops_info = [{"pubkey": pubkey} for pubkey in hop_pubkeys]

        def read():
            try:
                client.build_router({"amount": hex(amount), "hops_info": hops_info})
                return False
            except Exception:
                return True

        wait_for_result("下线路径 build_router 不可达", read, timeout=timeout)

    def _wait_mpp_one_inflight_one_exhausted(
        self,
        sender: Fiber,
        hold_relay: Fiber,
        blocked_relay: Fiber,
        receiver: Fiber,
        sender_hold_channels: list[str],
        hold_recv_ch: str,
        sender_blocked_ch: str,
        payment_hash: str,
        total_amount: int,
        min_failed_tlc_id: int,
        timeout: float = 90.0,
    ) -> int:
        """观察并确认 MPP 已进入「1 片经 hold_relay 在途 + 1 片经 blocked_relay 4 次重试耗尽失败」。"""
        sender_client = self._poll_client(sender)
        recv_client = self._poll_client(receiver)

        def read():
            payment = sender_client.get_payment({"payment_hash": payment_hash})
            if payment["status"] != "Inflight":
                return None
            invoice = recv_client.get_invoice({"payment_hash": payment_hash})
            if invoice["status"] != "Open":
                return None

            s_hold_list = [get_channel(sender, ch_id) for ch_id in sender_hold_channels]
            h_recv = get_channel(hold_relay, hold_recv_ch)
            r_hold = get_channel(receiver, hold_recv_ch)
            s_blk = get_channel(sender, sender_blocked_ch)
            b_send = get_channel(blocked_relay, sender_blocked_ch)

            # 确认 hold_relay 链路已双端提交该 payment_hash 的在途分片（严格小于总额）。
            matching_s_hold = [
                tlc
                for ch in s_hold_list
                for tlc in ch.get("pending_tlcs", [])
                if tlc["payment_hash"] == payment_hash
                and tlc["status"] == {"Outbound": "Committed"}
            ]
            matching_r_hold = [
                tlc
                for tlc in r_hold.get("pending_tlcs", [])
                if tlc["payment_hash"] == payment_hash
                and tlc["status"] == {"Inbound": "Committed"}
            ]
            if not matching_s_hold or not matching_r_hold:
                return None
            inflight_part = sum(int(t["amount"], 16) for t in matching_r_hold)
            if not (0 < inflight_part < total_amount):
                return None
            if (
                sum(int(t["amount"], 16) for t in matching_s_hold) < inflight_part
                or int(h_recv["offered_tlc_balance"], 16) < inflight_part
            ):
                return None

            # 确认 blocked_relay 链路已归零在途余额，且至少完成 4 次尝试（0-indexed id >= min_failed_tlc_id）。
            if (
                int(s_blk["offered_tlc_balance"], 16) != 0
                or int(b_send["received_tlc_balance"], 16) != 0
            ):
                return None
            failed_ids = [
                int(tlc["id"], 16)
                for tlc in s_blk.get("pending_tlcs", [])
                if tlc["payment_hash"] == payment_hash
                and tlc["status"] == {"Outbound": "RemoveAckConfirmed"}
            ]
            if not failed_ids or max(failed_ids) < min_failed_tlc_id:
                return None
            return inflight_part

        inflight_part = wait_for_result(
            f"MPP 付款 {payment_hash} 进入 1 在途 + 1 耗尽失败状态",
            read,
            timeout=timeout,
        )
        # 复核短暂静默后仍保持 Inflight 且无额外分片重发。
        time.sleep(2)
        assert (
            sender_client.get_payment({"payment_hash": payment_hash})["status"]
            == "Inflight"
        )
        assert (
            recv_client.get_invoice({"payment_hash": payment_hash})["status"] == "Open"
        )
        assert (
            int(get_channel(sender, sender_blocked_ch)["offered_tlc_balance"], 16) == 0
        )
        assert (
            int(
                get_channel(blocked_relay, sender_blocked_ch)["received_tlc_balance"],
                16,
            )
            == 0
        )
        assert (
            int(get_channel(hold_relay, hold_recv_ch)["offered_tlc_balance"], 16)
            >= inflight_part
        )
        return inflight_part

    def _wait_invoice_status(
        self, receiver: Fiber, payment_hash: str, expected: str, timeout: float = 90.0
    ):
        client = self._poll_client(receiver)

        def read():
            res = client.get_invoice({"payment_hash": payment_hash})
            return res if res["status"] == expected else None

        return wait_for_result(
            f"收款方发票 {payment_hash} 变为 {expected}", read, timeout=timeout
        )

    def _wait_payment_success(
        self,
        sender: Fiber,
        payment_hash: str,
        expected_preimage: str,
        timeout: float = 90.0,
    ):
        client = self._poll_client(sender)

        def read():
            res = client.get_payment({"payment_hash": payment_hash})
            if res["status"] == "Failed":
                raise AssertionError(f"付款意外失败: {res}")
            return res if res["status"] == "Success" else None

        res = wait_for_result(
            f"发款方付款 {payment_hash} 变为 Success", read, timeout=timeout
        )
        assert res.get("payment_preimage") == expected_preimage, res
        assert not res.get("failed_error"), res
        return res

    @staticmethod
    def _snapshot_channels(
        edges: list[tuple[Fiber, Fiber, str]],
    ) -> dict[str, tuple[int, int, int, int]]:
        """记录每条通道两端的 (left_local, left_remote, right_local, right_remote)。"""
        snap = {}
        for left, right, ch_id in edges:
            l_ch = get_channel(left, ch_id)
            r_ch = get_channel(right, ch_id)
            assert l_ch["state"]["state_name"] == "ChannelReady", l_ch
            assert r_ch["state"]["state_name"] == "ChannelReady", r_ch
            snap[ch_id] = (
                int(l_ch["local_balance"], 16),
                int(l_ch["remote_balance"], 16),
                int(r_ch["local_balance"], 16),
                int(r_ch["remote_balance"], 16),
            )
        return snap

    def _assert_all_channels_settled_and_conserved(
        self,
        sender: Fiber,
        receiver: Fiber,
        edges: list[tuple[Fiber, Fiber, str]],
        before: dict[str, tuple[int, int, int, int]],
        expected_amount: int,
        expected_fee: int = 0,
        timeout: float = 60.0,
    ):
        """等待全部通道 TLC 归零并从双端独立核对总扣款、总实收与零费率守恒。"""

        def all_tlcs_zero():
            for left, right, ch_id in edges:
                for node in (left, right):
                    ch = get_channel(node, ch_id)
                    if (
                        int(ch["offered_tlc_balance"], 16) != 0
                        or int(ch["received_tlc_balance"], 16) != 0
                    ):
                        return False
            return True

        wait_for_result("全部通道在途 TLC 余额归零", all_tlcs_zero, timeout=timeout)

        sender_debit = 0
        receiver_credit = 0
        for left, right, ch_id in edges:
            l_ch = get_channel(left, ch_id)
            r_ch = get_channel(right, ch_id)
            assert l_ch["state"]["state_name"] == "ChannelReady", l_ch
            assert r_ch["state"]["state_name"] == "ChannelReady", r_ch
            assert int(l_ch["offered_tlc_balance"], 16) == 0, l_ch
            assert int(l_ch["received_tlc_balance"], 16) == 0, l_ch
            assert int(r_ch["offered_tlc_balance"], 16) == 0, r_ch
            assert int(r_ch["received_tlc_balance"], 16) == 0, r_ch

            l_before, lr_before, r_before, rl_before = before[ch_id]
            l_after = int(l_ch["local_balance"], 16)
            lr_after = int(l_ch["remote_balance"], 16)
            r_after = int(r_ch["local_balance"], 16)
            rl_after = int(r_ch["remote_balance"], 16)

            # 每条通道双端账本完全镜像一致且总容量守恒。
            assert l_after == rl_after, (ch_id, l_after, rl_after)
            assert r_after == lr_after, (ch_id, r_after, lr_after)
            assert l_after + r_after == l_before + r_before, (
                ch_id,
                l_after + r_after,
                l_before + r_before,
            )

            if left is sender:
                sender_debit += l_before - l_after
            elif right is sender:
                sender_debit += r_before - r_after

            if left is receiver:
                receiver_credit += l_after - l_before
            elif right is receiver:
                receiver_credit += r_after - r_before

        assert (
            receiver_credit == expected_amount
        ), f"收款方累计实收 {receiver_credit} != 预期金额 {expected_amount}"
        assert (
            sender_debit == expected_amount + expected_fee
        ), f"发款方累计扣款 {sender_debit} != 预期金额+费用 {expected_amount + expected_fee}"

    # TEST-MAP: MPPR-01
    def test_restart_recovers_failed_mpp_part_via_backup_relay_with_exact_conservation(
        self,
    ):
        """
        1. 建立 A-D-C、A-B==4条0出向余额通道==C 与发款前下线的 A-E-C 拓扑，C 创建 1000 CKB hold MPP 发票。
        2. A 发起 MPP 付款至进入「1 片经 D 在途 + 1 片经 B 连续 4 次失败耗尽」，随后停止 B 并重启 A。
        3. 启动并重连备选通道 E，等待替换分片补齐使 C 发票达 Received 后结算，核对双端精确守恒与无残留 TLC。
        """
        # 1. 建立拓扑：
        #    sender --(600 CKB)--> hold_relay --(2000 CKB)--> receiver
        #    sender --(600 CKB)--> blocked_relay <==(4 × 2000 CKB, receiver 单边出资)== receiver
        #    sender --(2000 CKB)--> backup_relay --(2000 CKB)--> receiver（发款前停机下线）
        sender = self._start_role_node("sender", 20000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        blocked_relay = self._start_role_node("blocked_relay", 20000)
        backup_relay = self._start_role_node("backup_relay", 20000)
        receiver = self._start_role_node("receiver", 30000)

        ch_s_hold = self._open_channel_checked(sender, hold_relay, 600 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_blk = self._open_channel_checked(sender, blocked_relay, 600 * CKB, 0, 0, 0)
        blk_r_channels = [
            self._open_channel_checked(receiver, blocked_relay, 2000 * CKB, 0, 0, 1000)
            for _ in range(4)
        ]
        ch_s_bak = self._open_channel_checked(sender, backup_relay, 2000 * CKB, 0, 0, 0)
        ch_bak_r = self._open_channel_checked(
            backup_relay, receiver, 2000 * CKB, 0, 0, 0
        )

        all_edges = [
            (sender, hold_relay, ch_s_hold),
            (hold_relay, receiver, ch_hold_r),
            (sender, blocked_relay, ch_s_blk),
            *((receiver, blocked_relay, ch_id) for ch_id in blk_r_channels),
            (sender, backup_relay, ch_s_bak),
            (backup_relay, receiver, ch_bak_r),
        ]
        for left, right, ch_id in all_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        # 用 build_router 确认 sender 已同步全部中继路径与 4 条无出向余额通道。
        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(backup_relay, None), (receiver, None)])
        for ch_id in blk_r_channels:
            outpoint = get_channel(receiver, ch_id)["channel_outpoint"]
            self._wait_route_ready(
                sender, [(blocked_relay, None), (receiver, outpoint)]
            )

        before = self._snapshot_channels(all_edges)

        # 发款前下线 backup_relay，并等待内存路由图移除 A -> E -> C。
        backup_pubkey = backup_relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()
        self._stop_node(backup_relay)
        self._wait_route_unavailable(sender, [backup_pubkey, receiver_pubkey])

        amount = 1000 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        # 2. 发起 MPP 付款并等待进入 1 在途 + 1 耗尽失败，再停 blocked_relay 并重启 sender。
        resp = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp["payment_hash"] == payment_hash

        inflight_part = self._wait_mpp_one_inflight_one_exhausted(
            sender,
            hold_relay,
            blocked_relay,
            receiver,
            [ch_s_hold],
            ch_hold_r,
            ch_s_blk,
            payment_hash,
            amount,
            min_failed_tlc_id=3,
        )
        assert 0 < inflight_part < amount, inflight_part

        # 停止 blocked_relay 与 hold_relay 后重启 sender（先由 backup_relay 补齐替换分片再重连满额在途通道
        # hold_relay，以将 SPEC-01 核心恢复路径与 MPPR-10 满额在途通道先重连缺陷隔离）。
        self._stop_node(blocked_relay)
        self._stop_node(hold_relay)
        self._stop_node(sender)
        self._start_stopped_node(sender)

        assert (
            self._poll_client(sender).get_payment({"payment_hash": payment_hash})[
                "status"
            ]
            == "Inflight"
        )
        assert (
            self._poll_client(receiver).get_invoice({"payment_hash": payment_hash})[
                "status"
            ]
            == "Open"
        )

        # 3. 启动并重连 backup_relay，等待替换分片补齐至 Received 后恢复 hold_relay 并结算，核对双端精确守恒。
        self._start_stopped_node(backup_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(backup_relay, receiver, ch_bak_r)
        sender.connect_peer(backup_relay)
        self._wait_channel_ready_both_ends(sender, backup_relay, ch_s_bak)

        self._wait_invoice_status(receiver, payment_hash, "Received", timeout=90)

        self._start_stopped_node(hold_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(hold_relay, receiver, ch_hold_r)
        sender.connect_peer(hold_relay)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold)

        # 独立确认双路合计在途金额精确等于总额且备选通道确实承担了补发（零超付）。
        s_hold_inflight = int(get_channel(sender, ch_s_hold)["offered_tlc_balance"], 16)
        s_bak_inflight = int(get_channel(sender, ch_s_bak)["offered_tlc_balance"], 16)
        r_hold_inflight = int(
            get_channel(receiver, ch_hold_r)["received_tlc_balance"], 16
        )
        r_bak_inflight = int(
            get_channel(receiver, ch_bak_r)["received_tlc_balance"], 16
        )
        assert s_bak_inflight > 0 and r_bak_inflight > 0, (
            s_bak_inflight,
            r_bak_inflight,
        )
        assert s_hold_inflight + s_bak_inflight == amount, (
            s_hold_inflight,
            s_bak_inflight,
            amount,
        )
        assert r_hold_inflight + r_bak_inflight == amount, (
            r_hold_inflight,
            r_bak_inflight,
            amount,
        )

        receiver.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self._wait_invoice_status(receiver, payment_hash, "Paid", timeout=90)
        payment_done = self._wait_payment_success(
            sender, payment_hash, preimage, timeout=90
        )
        assert int(payment_done["fee"], 16) == 0, payment_done

        # 重启 blocked_relay 以便双端核对所有通道（含历史失败路径）余额与 TLC 均未发生异常变化。
        self._start_stopped_node(blocked_relay, dial_peers=(receiver,))
        sender.connect_peer(blocked_relay)
        self._wait_channel_ready_both_ends(sender, blocked_relay, ch_s_blk)
        for ch_id in blk_r_channels:
            self._wait_channel_ready_both_ends(receiver, blocked_relay, ch_id)

        self._assert_all_channels_settled_and_conserved(
            sender, receiver, all_edges, before, expected_amount=amount, expected_fee=0
        )

    # TEST-MAP: MPPR-02
    def test_unrelated_channel_up_burst_defers_and_trailing_scan_recovers_via_backup(
        self,
    ):
        """
        1. 在 2 分片拓扑上增加无法到达 C 的无关节点 U（A-U 2000 CKB），形成 1 在途 + 1 耗尽失败后停 B/E/U/D 并重启 A。
        2. 先启动重连 U 触发首次扫描，并在 10s 防抖窗口内对 U 连续断连重连 2 次，确认付款保持 Inflight 不误失败。
        3. 在防抖窗口内上线备选通道 E 与在途通道 D，等待尾部防抖扫描自动补发分片并结算，核对双端资金守恒。
        """
        # 1. 建立拓扑：
        #    sender --(600 CKB)--> hold_relay --(2000 CKB)--> receiver
        #    sender --(600 CKB)--> blocked_relay <==(4 × 2000 CKB, receiver 单边出资)== receiver
        #    sender --(2000 CKB)--> backup_relay --(2000 CKB)--> receiver（发款前下线）
        #    sender --(2000 CKB)--> unrelated（无法到达 receiver）
        sender = self._start_role_node("sender", 25000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        blocked_relay = self._start_role_node("blocked_relay", 20000)
        backup_relay = self._start_role_node("backup_relay", 20000)
        unrelated = self._start_role_node("unrelated", 10000)
        receiver = self._start_role_node("receiver", 30000)

        ch_s_hold = self._open_channel_checked(sender, hold_relay, 600 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_blk = self._open_channel_checked(sender, blocked_relay, 600 * CKB, 0, 0, 0)
        blk_r_channels = [
            self._open_channel_checked(receiver, blocked_relay, 2000 * CKB, 0, 0, 1000)
            for _ in range(4)
        ]
        ch_s_bak = self._open_channel_checked(sender, backup_relay, 2000 * CKB, 0, 0, 0)
        ch_bak_r = self._open_channel_checked(
            backup_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_unrel = self._open_channel_checked(sender, unrelated, 2000 * CKB, 0, 0, 0)

        all_edges = [
            (sender, hold_relay, ch_s_hold),
            (hold_relay, receiver, ch_hold_r),
            (sender, blocked_relay, ch_s_blk),
            *((receiver, blocked_relay, ch_id) for ch_id in blk_r_channels),
            (sender, backup_relay, ch_s_bak),
            (backup_relay, receiver, ch_bak_r),
            (sender, unrelated, ch_s_unrel),
        ]
        for left, right, ch_id in all_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(backup_relay, None), (receiver, None)])
        for ch_id in blk_r_channels:
            outpoint = get_channel(receiver, ch_id)["channel_outpoint"]
            self._wait_route_ready(
                sender, [(blocked_relay, None), (receiver, outpoint)]
            )

        before = self._snapshot_channels(all_edges)

        backup_pubkey = backup_relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()
        self._stop_node(backup_relay)
        self._wait_route_unavailable(sender, [backup_pubkey, receiver_pubkey])

        amount = 1000 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        resp = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp["payment_hash"] == payment_hash

        self._wait_mpp_one_inflight_one_exhausted(
            sender,
            hold_relay,
            blocked_relay,
            receiver,
            [ch_s_hold],
            ch_hold_r,
            ch_s_blk,
            payment_hash,
            amount,
            min_failed_tlc_id=3,
        )

        # 停止 blocked_relay、unrelated 与 hold_relay，再重启 sender，确保首个 Up 严格来自 unrelated。
        self._stop_node(blocked_relay)
        self._stop_node(unrelated)
        self._stop_node(hold_relay)
        self._stop_node(sender)

        self._start_stopped_node(sender)
        self._start_stopped_node(unrelated)

        # 2. 先重连无关通道 U，并在 10s 防抖窗内连续抖动重连 2 次，验证付款保持 Inflight 且不提前失败。
        first_up_at = time.monotonic()
        sender.connect_peer(unrelated)
        self._wait_channel_ready_both_ends(sender, unrelated, ch_s_unrel)
        assert (
            self._poll_client(sender).get_payment({"payment_hash": payment_hash})[
                "status"
            ]
            == "Inflight"
        )
        assert (
            self._poll_client(receiver).get_invoice({"payment_hash": payment_hash})[
                "status"
            ]
            == "Open"
        )

        for _ in range(2):
            sender.get_client().disconnect_peer({"pubkey": unrelated.get_pubkey()})
            wait_for_result(
                "等待无关对端断开",
                lambda: unrelated.get_pubkey()
                not in {
                    p["pubkey"] for p in self._poll_client(sender).list_peers()["peers"]
                },
                timeout=30,
            )
            sender.connect_peer(unrelated)
            self._wait_channel_ready_both_ends(sender, unrelated, ch_s_unrel)

        assert (
            self._poll_client(sender).get_payment({"payment_hash": payment_hash})[
                "status"
            ]
            == "Inflight"
        )

        # 3. 紧接着上线 backup_relay（尽量落在 10s 防抖窗口内，触发尾部防抖扫描）并恢复 hold_relay。
        self._start_stopped_node(backup_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(backup_relay, receiver, ch_bak_r)
        sender.connect_peer(backup_relay)
        self._wait_channel_ready_both_ends(sender, backup_relay, ch_s_bak)
        elapsed_to_backup_up = time.monotonic() - first_up_at
        self.logger.info(
            "MPPR-02 backup_relay Up elapsed %.2fs since first unrelated Up",
            elapsed_to_backup_up,
        )

        # 等待尾部扫描（含 10s 防抖周期）自动补齐剩余分片并使 C 发票进入 Received。
        self._wait_invoice_status(receiver, payment_hash, "Received", timeout=60)

        # 恢复 hold_relay 以便结算后双端同步更新余额。
        self._start_stopped_node(hold_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(hold_relay, receiver, ch_hold_r)
        sender.connect_peer(hold_relay)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold)

        receiver.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self._wait_invoice_status(receiver, payment_hash, "Paid", timeout=90)
        payment_done = self._wait_payment_success(
            sender, payment_hash, preimage, timeout=90
        )
        assert int(payment_done["fee"], 16) == 0, payment_done

        self._start_stopped_node(blocked_relay, dial_peers=(receiver,))
        sender.connect_peer(blocked_relay)
        self._wait_channel_ready_both_ends(sender, blocked_relay, ch_s_blk)
        for ch_id in blk_r_channels:
            self._wait_channel_ready_both_ends(receiver, blocked_relay, ch_id)

        self._assert_all_channels_settled_and_conserved(
            sender, receiver, all_edges, before, expected_amount=amount, expected_fee=0
        )

    # TEST-MAP: MPPR-03
    def test_restart_then_open_new_direct_channel_wakes_and_settles_mpp(self):
        """
        1. 建立 A-D-C 与 A-B==4条0出向余额通道==C（无预建备选通道），C 建 1000 CKB hold MPP 发票。
        2. A 发起 MPP 付款至 1 片经 D 在途 + 1 片经 B 耗尽失败，停止 B 并重启 A。
        3. 重启后 A 与 C 通过公开 open_channel 新建 2000 CKB 直连通道，验证新通道就绪唤醒恢复并精确守恒。
        """
        # 1. 建立拓扑：
        #    sender --(600 CKB)--> hold_relay --(2000 CKB)--> receiver
        #    sender --(600 CKB)--> blocked_relay <==(4 × 2000 CKB, receiver 单边出资)== receiver
        sender = self._start_role_node("sender", 25000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        blocked_relay = self._start_role_node("blocked_relay", 20000)
        receiver = self._start_role_node("receiver", 30000)

        ch_s_hold = self._open_channel_checked(sender, hold_relay, 600 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_blk = self._open_channel_checked(sender, blocked_relay, 600 * CKB, 0, 0, 0)
        blk_r_channels = [
            self._open_channel_checked(receiver, blocked_relay, 2000 * CKB, 0, 0, 1000)
            for _ in range(4)
        ]

        initial_edges = [
            (sender, hold_relay, ch_s_hold),
            (hold_relay, receiver, ch_hold_r),
            (sender, blocked_relay, ch_s_blk),
            *((receiver, blocked_relay, ch_id) for ch_id in blk_r_channels),
        ]
        for left, right, ch_id in initial_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        for ch_id in blk_r_channels:
            outpoint = get_channel(receiver, ch_id)["channel_outpoint"]
            self._wait_route_ready(
                sender, [(blocked_relay, None), (receiver, outpoint)]
            )

        before = self._snapshot_channels(initial_edges)

        amount = 1000 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        # 2. 发起 MPP 付款至 1 在途 + 1 耗尽失败，停止 blocked_relay 并重启 sender。
        resp = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp["payment_hash"] == payment_hash

        inflight_part = self._wait_mpp_one_inflight_one_exhausted(
            sender,
            hold_relay,
            blocked_relay,
            receiver,
            [ch_s_hold],
            ch_hold_r,
            ch_s_blk,
            payment_hash,
            amount,
            min_failed_tlc_id=3,
        )
        assert 0 < inflight_part < amount, inflight_part

        self._stop_node(blocked_relay)
        self._stop_node(hold_relay)
        self._stop_node(sender)
        self._start_stopped_node(sender)

        # 3. 重启后通过公开 open_channel 新建 sender -> receiver 2000 CKB 直连通道触发恢复，
        #    待收款方达到 Received 后再恢复 hold_relay 进行双端结算。
        ch_s_r = self._open_channel_checked(sender, receiver, 2000 * CKB, 0, 0, 0)
        self._wait_channel_ready_both_ends(sender, receiver, ch_s_r)
        # 新通道建好时可能已立刻下发替换分片；RPC 中 local_balance/remote_balance 未扣除在途 TLC，
        # 因此两者之和即通道可用总容量。
        l_new = get_channel(sender, ch_s_r)
        r_new = get_channel(receiver, ch_s_r)
        new_capacity = int(l_new["local_balance"], 16) + int(
            l_new["remote_balance"], 16
        )
        assert new_capacity == 2000 * CKB, (new_capacity, l_new, r_new)
        assert int(r_new["local_balance"], 16) + int(r_new["remote_balance"], 16) == (
            2000 * CKB
        ), (l_new, r_new)
        before[ch_s_r] = (new_capacity, 0, 0, new_capacity)

        self._wait_invoice_status(receiver, payment_hash, "Received", timeout=90)

        self._start_stopped_node(hold_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(hold_relay, receiver, ch_hold_r)
        sender.connect_peer(hold_relay)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold)

        assert int(get_channel(receiver, ch_s_r)["received_tlc_balance"], 16) > 0
        assert (
            int(get_channel(receiver, ch_hold_r)["received_tlc_balance"], 16)
            + int(get_channel(receiver, ch_s_r)["received_tlc_balance"], 16)
            == amount
        )

        receiver.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self._wait_invoice_status(receiver, payment_hash, "Paid", timeout=90)
        payment_done = self._wait_payment_success(
            sender, payment_hash, preimage, timeout=90
        )
        assert int(payment_done["fee"], 16) == 0, payment_done

        self._start_stopped_node(blocked_relay, dial_peers=(receiver,))
        sender.connect_peer(blocked_relay)
        self._wait_channel_ready_both_ends(sender, blocked_relay, ch_s_blk)
        for ch_id in blk_r_channels:
            self._wait_channel_ready_both_ends(receiver, blocked_relay, ch_id)

        all_edges = [*initial_edges, (sender, receiver, ch_s_r)]
        self._assert_all_channels_settled_and_conserved(
            sender, receiver, all_edges, before, expected_amount=amount, expected_fee=0
        )

    # TEST-MAP: MPPR-04
    def test_second_channel_up_while_replacement_inflight_is_idempotent_and_no_overpay(
        self,
    ):
        """
        1. 建立含备选通道 E 与无关通道 U 的 2 分片拓扑，形成 1 在途 + 1 耗尽失败后停 B/E/U 并重启 A。
        2. 先重连 E 补发替换分片使 C 发票达 Received（保持 hold 不结算、剩余待补金额归零）。
        3. 等待超过 10s 防抖窗口后再上线无关通道 U 并持续观察 15s，确认无重复分片、不误失败，最终结算精确守恒。
        """
        # 1. 建立拓扑：
        #    sender --(600 CKB)--> hold_relay --(2000 CKB)--> receiver
        #    sender --(600 CKB)--> blocked_relay <==(4 × 2000 CKB, receiver 单边出资)== receiver
        #    sender --(2000 CKB)--> backup_relay --(2000 CKB)--> receiver（发款前下线）
        #    sender --(2000 CKB)--> unrelated
        sender = self._start_role_node("sender", 25000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        blocked_relay = self._start_role_node("blocked_relay", 20000)
        backup_relay = self._start_role_node("backup_relay", 20000)
        unrelated = self._start_role_node("unrelated", 10000)
        receiver = self._start_role_node("receiver", 30000)

        ch_s_hold = self._open_channel_checked(sender, hold_relay, 600 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_blk = self._open_channel_checked(sender, blocked_relay, 600 * CKB, 0, 0, 0)
        blk_r_channels = [
            self._open_channel_checked(receiver, blocked_relay, 2000 * CKB, 0, 0, 1000)
            for _ in range(4)
        ]
        ch_s_bak = self._open_channel_checked(sender, backup_relay, 2000 * CKB, 0, 0, 0)
        ch_bak_r = self._open_channel_checked(
            backup_relay, receiver, 2000 * CKB, 0, 0, 0
        )
        ch_s_unrel = self._open_channel_checked(sender, unrelated, 2000 * CKB, 0, 0, 0)

        all_edges = [
            (sender, hold_relay, ch_s_hold),
            (hold_relay, receiver, ch_hold_r),
            (sender, blocked_relay, ch_s_blk),
            *((receiver, blocked_relay, ch_id) for ch_id in blk_r_channels),
            (sender, backup_relay, ch_s_bak),
            (backup_relay, receiver, ch_bak_r),
            (sender, unrelated, ch_s_unrel),
        ]
        for left, right, ch_id in all_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(backup_relay, None), (receiver, None)])
        for ch_id in blk_r_channels:
            outpoint = get_channel(receiver, ch_id)["channel_outpoint"]
            self._wait_route_ready(
                sender, [(blocked_relay, None), (receiver, outpoint)]
            )

        before = self._snapshot_channels(all_edges)

        backup_pubkey = backup_relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()
        self._stop_node(backup_relay)
        self._wait_route_unavailable(sender, [backup_pubkey, receiver_pubkey])

        amount = 1000 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = calculate_payment_hash(preimage, "ckb_hash")
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        resp = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp["payment_hash"] == payment_hash

        inflight_part = self._wait_mpp_one_inflight_one_exhausted(
            sender,
            hold_relay,
            blocked_relay,
            receiver,
            [ch_s_hold],
            ch_hold_r,
            ch_s_blk,
            payment_hash,
            amount,
            min_failed_tlc_id=3,
        )
        assert 0 < inflight_part < amount, inflight_part

        self._stop_node(blocked_relay)
        self._stop_node(hold_relay)
        self._stop_node(unrelated)
        self._stop_node(sender)
        self._start_stopped_node(sender)

        # 2. 先重连 backup_relay 补齐替换分片，使 C 发票达 Received 且 remain_amount == 0，再恢复 hold_relay。
        self._start_stopped_node(backup_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(backup_relay, receiver, ch_bak_r)
        sender.connect_peer(backup_relay)
        self._wait_channel_ready_both_ends(sender, backup_relay, ch_s_bak)

        self._wait_invoice_status(receiver, payment_hash, "Received", timeout=90)

        self._start_stopped_node(hold_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(hold_relay, receiver, ch_hold_r)
        sender.connect_peer(hold_relay)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold)

        assert int(get_channel(sender, ch_s_bak)["offered_tlc_balance"], 16) > 0
        assert (
            int(get_channel(sender, ch_s_hold)["offered_tlc_balance"], 16)
            + int(get_channel(sender, ch_s_bak)["offered_tlc_balance"], 16)
            == amount
        )

        # 3. 越过 10s 防抖窗口后再重连无关节点 U，持续观察 15s 确认幂等无重复发片，再结算核对守恒。
        time.sleep(MPP_DEBOUNCE_SECONDS + DEBOUNCE_WAIT_BUFFER_SECONDS)
        self._start_stopped_node(unrelated)
        sender.connect_peer(unrelated)
        self._wait_channel_ready_both_ends(sender, unrelated, ch_s_unrel)

        observe_deadline = time.monotonic() + 15
        while time.monotonic() < observe_deadline:
            assert (
                self._poll_client(sender).get_payment({"payment_hash": payment_hash})[
                    "status"
                ]
                == "Inflight"
            )
            assert (
                self._poll_client(receiver).get_invoice({"payment_hash": payment_hash})[
                    "status"
                ]
                == "Received"
            )
            assert int(get_channel(sender, ch_s_unrel)["offered_tlc_balance"], 16) == 0
            assert (
                int(get_channel(sender, ch_s_hold)["offered_tlc_balance"], 16)
                + int(get_channel(sender, ch_s_bak)["offered_tlc_balance"], 16)
                == amount
            )
            time.sleep(2)

        receiver.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self._wait_invoice_status(receiver, payment_hash, "Paid", timeout=90)
        payment_done = self._wait_payment_success(
            sender, payment_hash, preimage, timeout=90
        )
        assert int(payment_done["fee"], 16) == 0, payment_done

        self._start_stopped_node(blocked_relay, dial_peers=(receiver,))
        sender.connect_peer(blocked_relay)
        self._wait_channel_ready_both_ends(sender, blocked_relay, ch_s_blk)
        for ch_id in blk_r_channels:
            self._wait_channel_ready_both_ends(receiver, blocked_relay, ch_id)

        self._assert_all_channels_settled_and_conserved(
            sender, receiver, all_edges, before, expected_amount=amount, expected_fee=0
        )

    # TEST-MAP: MPPR-05
    def test_concurrent_pending_mpp_payments_recover_and_settle_independently(self):
        """
        1. 建立 A-D(600 CKB)-C、A-B(600 CKB)==8条0出向余额通道==C 与发款前下线的 A-E(4000 CKB)-C 拓扑，C 建两张独立 1000 CKB hold MPP 发票。
        2. 先使付款 1 进入 1 在途 + 1 耗尽失败（消耗其中 4 条 B-C 通道），再加开第二条 A-D(600 CKB) 通道使付款 2 经剩余 4 条 B-C 通道也进入 1 在途 + 1 耗尽失败，停 B/D 并重启 A 后先重连 E。
        3. 确认两张发票均达 Received 后恢复 D，先仅结算发票 1 并观察 10s 确认付款 2 不受影响，再结算发票 2 并核对总金额精确守恒。
        """
        # 1. 建立拓扑：
        #    sender --(600 CKB, ch_1)--> hold_relay --(4000 CKB)--> receiver
        #    sender --(600 CKB)--> blocked_relay <==(8 × 2000 CKB, receiver 单边出资；供两笔付款各独立耗尽 4 次尝试)== receiver
        #    sender --(4000 CKB)--> backup_relay --(4000 CKB)--> receiver（发款前下线）
        sender = self._start_role_node("sender", 30000)
        hold_relay = self._start_role_node("hold_relay", 20000)
        blocked_relay = self._start_role_node("blocked_relay", 20000)
        backup_relay = self._start_role_node("backup_relay", 20000)
        receiver = self._start_role_node("receiver", 40000)

        ch_s_hold_1 = self._open_channel_checked(sender, hold_relay, 600 * CKB, 0, 0, 0)
        ch_hold_r = self._open_channel_checked(
            hold_relay, receiver, 4000 * CKB, 0, 0, 0
        )
        ch_s_blk = self._open_channel_checked(sender, blocked_relay, 600 * CKB, 0, 0, 0)
        blk_r_channels = [
            self._open_channel_checked(receiver, blocked_relay, 2000 * CKB, 0, 0, 1000)
            for _ in range(8)
        ]
        ch_s_bak = self._open_channel_checked(sender, backup_relay, 4000 * CKB, 0, 0, 0)
        ch_bak_r = self._open_channel_checked(
            backup_relay, receiver, 4000 * CKB, 0, 0, 0
        )

        initial_edges = [
            (sender, hold_relay, ch_s_hold_1),
            (hold_relay, receiver, ch_hold_r),
            (sender, blocked_relay, ch_s_blk),
            *((receiver, blocked_relay, ch_id) for ch_id in blk_r_channels),
            (sender, backup_relay, ch_s_bak),
            (backup_relay, receiver, ch_bak_r),
        ]
        for left, right, ch_id in initial_edges:
            self._wait_channel_ready_both_ends(left, right, ch_id)

        self._wait_route_ready(sender, [(hold_relay, None), (receiver, None)])
        self._wait_route_ready(sender, [(backup_relay, None), (receiver, None)])
        for ch_id in blk_r_channels:
            outpoint = get_channel(receiver, ch_id)["channel_outpoint"]
            self._wait_route_ready(
                sender, [(blocked_relay, None), (receiver, outpoint)]
            )

        before = self._snapshot_channels(initial_edges)

        backup_pubkey = backup_relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()
        self._stop_node(backup_relay)
        self._wait_route_unavailable(sender, [backup_pubkey, receiver_pubkey])

        amount = 1000 * CKB
        preimage_1 = self.generate_random_preimage()
        hash_1 = calculate_payment_hash(preimage_1, "ckb_hash")
        invoice_1 = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": hash_1,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        preimage_2 = self.generate_random_preimage()
        hash_2 = calculate_payment_hash(preimage_2, "ckb_hash")
        invoice_2 = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": hash_2,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )

        # 2. 先使付款 1 在 ch_s_hold_1 上锁定 >=400 CKB 并耗尽 A-B 4 次；
        #    再开第二条 ch_s_hold_2(600 CKB)，此时 A->D 剩余可用总容量 <=800 CKB < 1000 CKB，
        #    因此付款 2 也必定拆为「经 D 在途 + 经 B 4 次耗尽失败」。
        resp_1 = sender.get_client().send_payment(
            {
                "invoice": invoice_1["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp_1["payment_hash"] == hash_1

        inflight_1 = self._wait_mpp_one_inflight_one_exhausted(
            sender,
            hold_relay,
            blocked_relay,
            receiver,
            [ch_s_hold_1],
            ch_hold_r,
            ch_s_blk,
            hash_1,
            amount,
            min_failed_tlc_id=3,
        )
        assert inflight_1 >= 400 * CKB, inflight_1

        # 加开第二条 sender --(600 CKB)--> hold_relay 通道承载付款 2 的在途分片。
        ch_s_hold_2 = self._open_channel_checked(sender, hold_relay, 600 * CKB, 0, 0, 0)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold_2)
        before.update(self._snapshot_channels([(sender, hold_relay, ch_s_hold_2)]))
        all_edges = [*initial_edges, (sender, hold_relay, ch_s_hold_2)]

        resp_2 = sender.get_client().send_payment(
            {
                "invoice": invoice_2["invoice_address"],
                "max_parts": hex(4),
                "max_fee_amount": hex(10 * CKB),
            }
        )
        assert resp_2["payment_hash"] == hash_2

        # 验证付款 2 也进入 1 在途 + 1 耗尽失败（A-B 上累计已有 8 次失败，0-indexed id >= 7）。
        inflight_2 = self._wait_mpp_one_inflight_one_exhausted(
            sender,
            hold_relay,
            blocked_relay,
            receiver,
            [ch_s_hold_1, ch_s_hold_2],
            ch_hold_r,
            ch_s_blk,
            hash_2,
            amount,
            min_failed_tlc_id=7,
        )
        assert 0 < inflight_2 < amount, inflight_2

        # 停止 blocked_relay 与 hold_relay 并重启 sender，先通过 backup_relay 并发恢复两笔付款。
        self._stop_node(blocked_relay)
        self._stop_node(hold_relay)
        self._stop_node(sender)
        self._start_stopped_node(sender)

        # 3. 启动并重连 backup_relay 并发恢复两笔付款，再恢复 hold_relay；先单独结算发票 1 并观察 10s，再结算发票 2。
        self._start_stopped_node(backup_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(backup_relay, receiver, ch_bak_r)
        sender.connect_peer(backup_relay)
        self._wait_channel_ready_both_ends(sender, backup_relay, ch_s_bak)

        self._wait_invoice_status(receiver, hash_1, "Received", timeout=90)
        self._wait_invoice_status(receiver, hash_2, "Received", timeout=90)

        self._start_stopped_node(hold_relay, dial_peers=(receiver,))
        self._wait_channel_ready_both_ends(hold_relay, receiver, ch_hold_r)
        sender.connect_peer(hold_relay)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold_1)
        self._wait_channel_ready_both_ends(sender, hold_relay, ch_s_hold_2)

        assert int(get_channel(sender, ch_s_bak)["offered_tlc_balance"], 16) > 0
        assert (
            int(get_channel(sender, ch_s_hold_1)["offered_tlc_balance"], 16)
            + int(get_channel(sender, ch_s_hold_2)["offered_tlc_balance"], 16)
            + int(get_channel(sender, ch_s_bak)["offered_tlc_balance"], 16)
            == 2 * amount
        )

        receiver.get_client().settle_invoice(
            {"payment_hash": hash_1, "payment_preimage": preimage_1}
        )
        self._wait_invoice_status(receiver, hash_1, "Paid", timeout=90)
        payment_1 = self._wait_payment_success(sender, hash_1, preimage_1, timeout=90)
        assert int(payment_1["fee"], 16) == 0, payment_1

        # 发票 1 结算后持续观察 10s：付款 2 必须仍保持 Inflight 且发票 2 保持 Received，互不干扰。
        observe_deadline = time.monotonic() + 10
        while time.monotonic() < observe_deadline:
            assert (
                self._poll_client(sender).get_payment({"payment_hash": hash_2})[
                    "status"
                ]
                == "Inflight"
            )
            assert (
                self._poll_client(receiver).get_invoice({"payment_hash": hash_2})[
                    "status"
                ]
                == "Received"
            )
            time.sleep(2)

        receiver.get_client().settle_invoice(
            {"payment_hash": hash_2, "payment_preimage": preimage_2}
        )
        self._wait_invoice_status(receiver, hash_2, "Paid", timeout=90)
        payment_2 = self._wait_payment_success(sender, hash_2, preimage_2, timeout=90)
        assert int(payment_2["fee"], 16) == 0, payment_2

        self._start_stopped_node(blocked_relay, dial_peers=(receiver,))
        sender.connect_peer(blocked_relay)
        self._wait_channel_ready_both_ends(sender, blocked_relay, ch_s_blk)
        for ch_id in blk_r_channels:
            self._wait_channel_ready_both_ends(receiver, blocked_relay, ch_id)

        self._assert_all_channels_settled_and_conserved(
            sender,
            receiver,
            all_edges,
            before,
            expected_amount=2 * amount,
            expected_fee=0,
        )
