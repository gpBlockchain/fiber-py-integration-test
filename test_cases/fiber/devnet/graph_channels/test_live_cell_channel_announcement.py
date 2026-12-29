"""Gossip 公开通道公告复用 CKB get_live_cell 区块哈希校验的长期黑盒回归。

来源：nervosnetwork/fiber#1842（依赖 nervosnetwork/ckb#5269），验证存活公开
CKB/xUDT 通道公告的被动广播与单对端主动同步直接通过 get_live_cell + get_header
完成校验（零 get_transaction 调用）、已关闭通道回退 get_transaction 推进游标不
误封对端，以及短时瞬态 get_live_cell 错误后的延后与自动收敛。
"""

import time

from framework.basic_fiber import FiberTest
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient
from framework.helper.fiber_ops import wait_for_result
from framework.util import generate_account_privakey

CKB = 100000000
RELAY_FEE_RATE = 1000


def _decode_channel_outpoint(outpoint_hex: str) -> tuple[str, int]:
    """解析 36 字节 Molecule 编码的 channel_outpoint 为 (tx_hash, output_index)。"""
    raw = bytes.fromhex(outpoint_hex.removeprefix("0x"))
    assert len(raw) == 36, f"意外的 channel_outpoint 长度: {len(raw)} ({outpoint_hex})"
    tx_hash = "0x" + raw[:32].hex()
    index = int.from_bytes(raw[32:36], "little")
    return tx_hash, index


def _find_graph_channel(client, channel_outpoint: str):
    """在 graph_channels 中按 channel_outpoint 查找条目，未收录返回 None。"""
    channels = client.graph_channels({"limit": "0x1f4"})["channels"]
    for ch in channels:
        if ch["channel_outpoint"] == channel_outpoint:
            return ch
    return None


def _graph_channel_outpoints(client) -> set[str]:
    """返回节点当前 graph_channels 中全部 channel_outpoint 集合。"""
    return {
        ch["channel_outpoint"]
        for ch in client.graph_channels({"limit": "0x1f4"})["channels"]
    }


def _peer_pubkeys(client) -> set[str]:
    """返回节点当前已连接对端公钥集合。"""
    return {peer["pubkey"] for peer in client.list_peers()["peers"]}


def _get_channel_by_id(client, peer_pubkey: str, channel_id: str) -> dict:
    """查询指定对端下的单个通道记录。"""
    channels = client.list_channels({"pubkey": peer_pubkey})["channels"]
    matched = [ch for ch in channels if ch["channel_id"] == channel_id]
    assert len(matched) == 1, f"期望找到唯一通道 {channel_id}，实际={channels}"
    return matched[0]


def _requests_for_tx_hash(requests: list[dict], tx_hash: str) -> list[dict]:
    """筛选 CkbRpcProxy 记录中参数匹配指定 tx_hash 的 JSON-RPC 请求。"""
    target = tx_hash.lower()
    matched = []
    for entry in requests:
        params = entry.get("params") or []
        if not params:
            continue
        first = params[0]
        if isinstance(first, str) and first.lower() == target:
            matched.append(entry)
        elif (
            isinstance(first, dict) and str(first.get("tx_hash", "")).lower() == target
        ):
            matched.append(entry)
    return matched


def _live_cell_with_data_requests(
    proxy: CkbRpcProxy, tx_hash: str, *, since: int = 0
) -> list[dict]:
    """返回代理记录中对指定 tx_hash 发起的 get_live_cell(with_data=True) 请求。"""
    calls = _requests_for_tx_hash(
        proxy.recorded_requests(since=since, method="get_live_cell"), tx_hash
    )
    return [
        c for c in calls if len(c.get("params", [])) >= 2 and c["params"][1] is True
    ]


def _calculate_forward_fee(amount: int, fee_rate: int) -> int:
    """按 Fiber 向上取整转发费规则计算单跳手续费。"""
    return (amount * fee_rate + 999_999) // 1_000_000


class TestLiveCellChannelAnnouncement(FiberTest):
    """验证 Gossip 公开通道公告的 get_live_cell 区块哈希快速路径与回退恢复。"""

    # 逐方法单调递增端口段，规避 tentacle 0.7.8 在 Linux 下的 TIME_WAIT 端口复用冲突。
    _port_slot = 0

    def setup_method(self, method):
        slot = self.__class__._port_slot
        self.__class__._port_slot += 1
        base = 8600 + slot * 20
        self.fiber1_rpc_port = base
        self.fiber1_p2p_port = base + 1
        self.fiber2_rpc_port = base + 2
        self.fiber2_p2p_port = base + 3
        self.extra_fiber_rpc_port = base + 4
        self.extra_fiber_p2p_port = base + 12
        self._proxies = []
        super().setup_method(method)

    def teardown_method(self, method):
        try:
            super().teardown_method(method)
        finally:
            for proxy in getattr(self, "_proxies", []):
                proxy.stop()
            self._proxies = []

    def _start_proxy(self) -> CkbRpcProxy:
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        self._proxies.append(proxy)
        return proxy

    def _proxy_fiber_config(self, proxy: CkbRpcProxy) -> dict:
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        return {
            "ckb_rpc_url": proxy.url,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }

    def _onchain_live_cell_and_timestamp(
        self, tx_hash: str, index: int
    ) -> tuple[dict, str]:
        """独立从 CKB RPC 查询存活资金 cell 与所在区块头时间戳。"""
        live_cell = self.node.getClient().get_live_cell(hex(index), tx_hash, True)
        assert (
            live_cell["status"] == "live"
        ), f"资金 cell 应处于 live 状态，实际={live_cell}"
        block_hash = live_cell.get("block_hash")
        assert (
            block_hash
        ), f"CKB >= v0.209.0 get_live_cell 应返回 block_hash: {live_cell}"
        header = self.node.getClient().call("get_header", [block_hash])
        assert header and header.get("timestamp"), f"未查到区块头 {block_hash}"
        return live_cell, header["timestamp"]

    # TEST-MAP: GCA-01
    def test_ckb_live_channel_announcement_uses_get_live_cell_without_get_transaction(
        self,
    ):
        """
        1. 启动 C（经 CkbRpcProxy）并连入 B，在 A-B 与 B-C 开通公开 CKB 通道，确认 C 经被动广播收录 A-B 且对 A-B 资金交易零 get_transaction。
        2. 独立核对 C 图视图中 A-B 的容量、链上区块头时间戳及双端可用余额关系。
        3. 启动仅连接 C 的 D（经独立 CkbRpcProxy），确认 D 完成单对端主动同步、收录 A-B/B-C 且对 A-B 资金交易零 get_transaction。
        4. 由 C 经 B 向 A 发起 10 CKB 多跳付款，核对三端通道余额与转发费精确守恒。
        """
        # 拓扑：A (fiber1) --[public CKB]--> B (fiber2) --[public CKB]--> C (proxy_c) <-- D (proxy_d)
        # 1. 启动被动观测节点 C（经代理）并建立 A-B、B-C 公开 CKB 通道。
        proxy_c = self._start_proxy()
        account_c = self.generate_account(1000)
        fiber_c = self.start_new_fiber(
            account_c, config=self._proxy_fiber_config(proxy_c)
        )
        fiber_c.connect_peer(self.fiber2)
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        client_c = FiberRPCClient(fiber_c.get_client().url, try_count=1, timeout=10)

        wait_for_result(
            "C 完成初始图同步",
            lambda: client_c.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        proxy_c_cursor = proxy_c.request_cursor()

        ch_ab_id = self.open_channel(
            self.fiber1,
            self.fiber2,
            200 * CKB,
            0,
            fiber1_fee=RELAY_FEE_RATE,
            fiber2_fee=RELAY_FEE_RATE,
        )
        ch_bc_id = self.open_channel(
            fiber_c,
            self.fiber2,
            200 * CKB,
            0,
            fiber1_fee=RELAY_FEE_RATE,
            fiber2_fee=RELAY_FEE_RATE,
        )
        ch_ab_a = _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch_ab_id)
        ch_ab_b = _get_channel_by_id(client_b, self.fiber1.get_pubkey(), ch_ab_id)
        ch_bc_c = _get_channel_by_id(client_c, self.fiber2.get_pubkey(), ch_bc_id)
        ab_outpoint = ch_ab_a["channel_outpoint"]
        bc_outpoint = ch_bc_c["channel_outpoint"]
        ab_tx_hash, ab_index = _decode_channel_outpoint(ab_outpoint)

        # 2. 等待 C 经被动广播收录 A-B 与 B-C，核对链上真值与零 get_transaction。
        c_ab_graph = wait_for_result(
            "C 经被动广播收录 A-B",
            lambda: _find_graph_channel(client_c, ab_outpoint),
            timeout=30,
        )
        wait_for_result(
            "C 经被动广播收录 B-C",
            lambda: _find_graph_channel(client_c, bc_outpoint),
            timeout=30,
        )
        live_cell, expected_ts = self._onchain_live_cell_and_timestamp(
            ab_tx_hash, ab_index
        )
        onchain_cap = int(live_cell["cell"]["output"]["capacity"], 16)
        ab_usable_cap = int(ch_ab_a["local_balance"], 16) + int(
            ch_ab_a["remote_balance"], 16
        )
        assert (
            int(ch_ab_b["local_balance"], 16) + int(ch_ab_b["remote_balance"], 16)
            == ab_usable_cap
        )
        assert int(c_ab_graph["capacity"], 16) == ab_usable_cap <= onchain_cap
        assert c_ab_graph["created_timestamp"] == expected_ts
        assert c_ab_graph["udt_type_script"] is None
        assert _live_cell_with_data_requests(
            proxy_c, ab_tx_hash, since=proxy_c_cursor
        ), "C 应通过 get_live_cell(with_data=true) 校验 A-B 公告"
        c_get_tx = _requests_for_tx_hash(
            proxy_c.recorded_requests(since=proxy_c_cursor, method="get_transaction"),
            ab_tx_hash,
        )
        assert c_get_tx == [], f"C 不应对存活 A-B 调用 get_transaction: {c_get_tx}"

        # 3. 启动仅连 C 的 D（经代理），验证单对端主动同步同样零 get_transaction。
        proxy_d = self._start_proxy()
        fiber_d = self.start_new_fiber(
            generate_account_privakey(),
            config=self._proxy_fiber_config(proxy_d),
            env={"FIBER_MIN_OUTBOUND_PEERS": "0"},
        )
        client_d = FiberRPCClient(fiber_d.get_client().url, try_count=1, timeout=10)
        fiber_d.connect_peer(fiber_c)
        wait_for_result(
            "D 仅连接 C",
            lambda: _peer_pubkeys(client_d) == {fiber_c.get_pubkey()},
            timeout=20,
        )
        d_ab_graph = wait_for_result(
            "D 经主动同步收录 A-B",
            lambda: _find_graph_channel(client_d, ab_outpoint),
            timeout=30,
        )
        wait_for_result(
            "D 经主动同步收录 B-C",
            lambda: _find_graph_channel(client_d, bc_outpoint),
            timeout=30,
        )
        wait_for_result(
            "D 完成初始图同步",
            lambda: client_d.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        assert _peer_pubkeys(client_d) == {fiber_c.get_pubkey()}
        assert int(d_ab_graph["capacity"], 16) == ab_usable_cap <= onchain_cap
        assert d_ab_graph["created_timestamp"] == expected_ts
        assert _live_cell_with_data_requests(
            proxy_d, ab_tx_hash
        ), "D 主动同步应通过 get_live_cell(with_data=true) 校验 A-B 公告"
        d_get_tx = _requests_for_tx_hash(
            proxy_d.recorded_requests(method="get_transaction"), ab_tx_hash
        )
        assert d_get_tx == [], f"D 不应对存活 A-B 调用 get_transaction: {d_get_tx}"

        # 4. 在 C -> B -> A 发起 10 CKB 多跳付款并核对各端余额守恒。
        # B 需要向 A 具有出账流动性，先由 A 向 B 分配 50 CKB。
        self.send_payment(self.fiber1, self.fiber2, 50 * CKB)
        for node in (self.fiber1, self.fiber2):
            self.wait_channel_tlcs_settled(node, ch_ab_id)
        wait_for_result(
            "C 收录 A-B 双向通道更新",
            lambda: (
                (ch := _find_graph_channel(client_c, ab_outpoint)) is not None
                and ch.get("update_info_of_node1") is not None
                and ch.get("update_info_of_node2") is not None
            ),
            timeout=30,
        )

        before_c_bc = int(
            _get_channel_by_id(client_c, self.fiber2.get_pubkey(), ch_bc_id)[
                "local_balance"
            ],
            16,
        )
        before_b_ab = int(
            _get_channel_by_id(client_b, self.fiber1.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        before_a_ab = int(
            _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        pay_amount = 10 * CKB
        expected_fee = _calculate_forward_fee(pay_amount, RELAY_FEE_RATE)
        payment_hash = self.send_invoice_payment(fiber_c, self.fiber1, pay_amount)
        for node, cid in (
            (fiber_c, ch_bc_id),
            (self.fiber2, ch_bc_id),
            (self.fiber2, ch_ab_id),
            (self.fiber1, ch_ab_id),
        ):
            self.wait_channel_tlcs_settled(node, cid)

        payment = client_c.get_payment({"payment_hash": payment_hash})
        assert payment["status"] == "Success"
        assert int(payment["fee"], 16) == expected_fee
        after_c_bc = int(
            _get_channel_by_id(client_c, self.fiber2.get_pubkey(), ch_bc_id)[
                "local_balance"
            ],
            16,
        )
        after_b_ab = int(
            _get_channel_by_id(client_b, self.fiber1.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        after_a_ab = int(
            _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        assert before_c_bc - after_c_bc == pay_amount + expected_fee
        assert before_b_ab - after_b_ab == pay_amount
        assert after_a_ab - before_a_ab == pay_amount

    # TEST-MAP: GCA-02
    def test_udt_live_channel_announcement_uses_get_live_cell_without_get_transaction(
        self,
    ):
        """
        1. 为 A、B、C 分配 xUDT 并启动 C（经 CkbRpcProxy），开通公开 xUDT 通道 A-B 与 B-C，确认 C 经被动广播收录且对 A-B 资金交易零 get_transaction。
        2. 独立解包链上资金 cell data 前 16 字节小端整数，核对 C 图视图中 xUDT 容量、脚本与区块头时间戳。
        3. 启动仅连 C 的 D（经独立 CkbRpcProxy），确认单对端主动同步收录 A-B/B-C 且对 A-B 资金交易零 get_transaction。
        4. 由 C 经 B 向 A 发起多跳 xUDT 付款，核对三端 UDT 通道余额与转发费守恒。
        """
        # 拓扑：A (fiber1) --[public xUDT]--> B (fiber2) --[public xUDT]--> C (proxy_c) <-- D (proxy_d)
        # 1. 准备 xUDT 资金并启动被动观测节点 C（经代理），开通公开 xUDT 通道 A-B、B-C。
        udt_script = self.get_account_udt_script(self.fiber1.account_private)
        self.faucet(
            self.fiber2.account_private,
            0,
            self.fiber1.account_private,
            1000 * CKB,
        )
        account_c = self.generate_account(1000, self.fiber1.account_private, 1000 * CKB)
        proxy_c = self._start_proxy()
        fiber_c = self.start_new_fiber(
            account_c, config=self._proxy_fiber_config(proxy_c)
        )
        fiber_c.connect_peer(self.fiber2)
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        client_c = FiberRPCClient(fiber_c.get_client().url, try_count=1, timeout=10)

        wait_for_result(
            "C 完成初始图同步",
            lambda: client_c.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        proxy_c_cursor = proxy_c.request_cursor()

        ch_ab_id = self.open_channel(
            self.fiber1,
            self.fiber2,
            300 * CKB,
            100 * CKB,
            fiber1_fee=RELAY_FEE_RATE,
            fiber2_fee=RELAY_FEE_RATE,
            udt=udt_script,
        )
        ch_bc_id = self.open_channel(
            fiber_c,
            self.fiber2,
            300 * CKB,
            0,
            fiber1_fee=RELAY_FEE_RATE,
            fiber2_fee=RELAY_FEE_RATE,
            udt=udt_script,
        )
        ch_ab_a = _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch_ab_id)
        ch_bc_c = _get_channel_by_id(client_c, self.fiber2.get_pubkey(), ch_bc_id)
        ab_outpoint = ch_ab_a["channel_outpoint"]
        bc_outpoint = ch_bc_c["channel_outpoint"]
        ab_tx_hash, ab_index = _decode_channel_outpoint(ab_outpoint)

        # 2. 核对 C 被动广播收录的 xUDT 容量、脚本、时间戳及零 get_transaction。
        c_ab_graph = wait_for_result(
            "C 经被动广播收录 xUDT 通道 A-B",
            lambda: _find_graph_channel(client_c, ab_outpoint),
            timeout=30,
        )
        wait_for_result(
            "C 经被动广播收录 xUDT 通道 B-C",
            lambda: _find_graph_channel(client_c, bc_outpoint),
            timeout=30,
        )
        live_cell, expected_ts = self._onchain_live_cell_and_timestamp(
            ab_tx_hash, ab_index
        )
        data_hex = live_cell["cell"]["data"]["content"].removeprefix("0x")
        onchain_udt_amount = int.from_bytes(bytes.fromhex(data_hex[:32]), "little")
        assert int(c_ab_graph["capacity"], 16) == onchain_udt_amount
        assert c_ab_graph["udt_type_script"] == udt_script
        assert c_ab_graph["created_timestamp"] == expected_ts
        assert _live_cell_with_data_requests(
            proxy_c, ab_tx_hash, since=proxy_c_cursor
        ), "C 应通过 get_live_cell(with_data=true) 校验 xUDT 通道 A-B"
        c_get_tx = _requests_for_tx_hash(
            proxy_c.recorded_requests(since=proxy_c_cursor, method="get_transaction"),
            ab_tx_hash,
        )
        assert c_get_tx == [], f"C 不应对存活 xUDT A-B 调用 get_transaction: {c_get_tx}"

        # 3. 启动仅连 C 的 D（经代理），验证单对端主动同步同样零 get_transaction。
        proxy_d = self._start_proxy()
        fiber_d = self.start_new_fiber(
            generate_account_privakey(),
            config=self._proxy_fiber_config(proxy_d),
            env={"FIBER_MIN_OUTBOUND_PEERS": "0"},
        )
        client_d = FiberRPCClient(fiber_d.get_client().url, try_count=1, timeout=10)
        fiber_d.connect_peer(fiber_c)
        wait_for_result(
            "D 仅连接 C",
            lambda: _peer_pubkeys(client_d) == {fiber_c.get_pubkey()},
            timeout=20,
        )
        d_ab_graph = wait_for_result(
            "D 经主动同步收录 xUDT 通道 A-B",
            lambda: _find_graph_channel(client_d, ab_outpoint),
            timeout=30,
        )
        wait_for_result(
            "D 经主动同步收录 xUDT 通道 B-C",
            lambda: _find_graph_channel(client_d, bc_outpoint),
            timeout=30,
        )
        wait_for_result(
            "D 完成初始图同步",
            lambda: client_d.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        assert int(d_ab_graph["capacity"], 16) == onchain_udt_amount
        assert d_ab_graph["udt_type_script"] == udt_script
        assert d_ab_graph["created_timestamp"] == expected_ts
        assert _live_cell_with_data_requests(
            proxy_d, ab_tx_hash
        ), "D 主动同步应通过 get_live_cell(with_data=true) 校验 xUDT 通道 A-B"
        d_get_tx = _requests_for_tx_hash(
            proxy_d.recorded_requests(method="get_transaction"), ab_tx_hash
        )
        assert d_get_tx == [], f"D 不应对存活 xUDT A-B 调用 get_transaction: {d_get_tx}"

        # 4. 由 C 经 B 向 A 发起多跳 xUDT 付款并核对三端 UDT 余额与转发费守恒。
        wait_for_result(
            "C 收录 A-B 双向通道更新",
            lambda: (
                (ch := _find_graph_channel(client_c, ab_outpoint)) is not None
                and ch.get("update_info_of_node1") is not None
                and ch.get("update_info_of_node2") is not None
            ),
            timeout=30,
        )
        before_c_bc = int(
            _get_channel_by_id(client_c, self.fiber2.get_pubkey(), ch_bc_id)[
                "local_balance"
            ],
            16,
        )
        before_b_ab = int(
            _get_channel_by_id(client_b, self.fiber1.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        before_a_ab = int(
            _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        pay_amount = 10 * CKB
        expected_fee = _calculate_forward_fee(pay_amount, RELAY_FEE_RATE)
        payment_hash = self.send_invoice_payment(
            fiber_c, self.fiber1, pay_amount, udt=udt_script
        )
        for node, cid in (
            (fiber_c, ch_bc_id),
            (self.fiber2, ch_bc_id),
            (self.fiber2, ch_ab_id),
            (self.fiber1, ch_ab_id),
        ):
            self.wait_channel_tlcs_settled(node, cid)

        payment = client_c.get_payment({"payment_hash": payment_hash})
        assert payment["status"] == "Success"
        assert int(payment["fee"], 16) == expected_fee
        after_c_bc = int(
            _get_channel_by_id(client_c, self.fiber2.get_pubkey(), ch_bc_id)[
                "local_balance"
            ],
            16,
        )
        after_b_ab = int(
            _get_channel_by_id(client_b, self.fiber1.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        after_a_ab = int(
            _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch_ab_id)[
                "local_balance"
            ],
            16,
        )
        assert before_c_bc - after_c_bc == pay_amount + expected_fee
        assert before_b_ab - after_b_ab == pay_amount
        assert after_a_ab - before_a_ab == pay_amount

    # TEST-MAP: GCA-03
    def test_spent_channel_falls_back_to_get_transaction_and_advances_active_sync(
        self,
    ):
        """
        1. A 与 B 开通公开 CKB 通道 Ch1 并在双端入图后协作关闭，出块确认 Ch1 资金 cell 在链上已变为 unknown。
        2. A 与 B 再开通新公开 CKB 通道 Ch2 并确认双端入图。
        3. 启动仅连 B 的 D（经 CkbRpcProxy）发起单对端主动同步，核对 D 回退 get_transaction 丢弃 Ch1、不断开 B、零 get_transaction 收录 Ch2 且 synced_to_graph 为 true。
        """
        # 拓扑：A (fiber1) --[Ch1(closed), Ch2(live)]--> B (fiber2) <-- D (proxy_d)
        # 1. A-B 开通 Ch1 并入图，随后协作关闭并确认链上已花费。
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        ch1_id = self.open_channel(self.fiber1, self.fiber2, 200 * CKB, 0)
        ch1_a = _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch1_id)
        ch1_outpoint = ch1_a["channel_outpoint"]
        ch1_tx_hash, ch1_index = _decode_channel_outpoint(ch1_outpoint)
        wait_for_result(
            "B 收录 Ch1",
            lambda: _find_graph_channel(client_b, ch1_outpoint),
            timeout=30,
        )

        client_a.shutdown_channel(
            {
                "channel_id": ch1_id,
                "close_script": self.get_account_script(self.fiber1.account_private),
                "fee_rate": "0x3fc",
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(),
            self.fiber2.get_pubkey(),
            "Closed",
            timeout=120,
            include_closed=True,
            channel_id=ch1_id,
        )
        self.wait_for_channel_state(
            self.fiber2.get_client(),
            self.fiber1.get_pubkey(),
            "Closed",
            timeout=120,
            include_closed=True,
            channel_id=ch1_id,
        )
        wait_for_result(
            "Ch1 资金 cell 在链上已花费",
            lambda: self.node.getClient().get_live_cell(
                hex(ch1_index), ch1_tx_hash, False
            )["status"]
            == "unknown",
            timeout=30,
        )

        # 2. A-B 开通新的存活公开通道 Ch2 并确认在 A/B 入图。
        ch2_id = self.open_channel(self.fiber1, self.fiber2, 200 * CKB, 0)
        ch2_a = _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch2_id)
        ch2_outpoint = ch2_a["channel_outpoint"]
        ch2_tx_hash, ch2_index = _decode_channel_outpoint(ch2_outpoint)
        wait_for_result(
            "A 与 B 均收录 Ch2",
            lambda: _find_graph_channel(client_a, ch2_outpoint) is not None
            and _find_graph_channel(client_b, ch2_outpoint) is not None,
            timeout=30,
        )
        _, ch2_expected_ts = self._onchain_live_cell_and_timestamp(
            ch2_tx_hash, ch2_index
        )

        # 3. 启动仅连 B 的 D（经代理），验证 Ch1 回退 get_transaction 丢弃且 Ch2 零 get_transaction 收录。
        proxy_d = self._start_proxy()
        fiber_d = self.start_new_fiber(
            generate_account_privakey(),
            config=self._proxy_fiber_config(proxy_d),
            env={"FIBER_MIN_OUTBOUND_PEERS": "0"},
        )
        client_d = FiberRPCClient(fiber_d.get_client().url, try_count=1, timeout=10)
        fiber_d.connect_peer(self.fiber2)
        wait_for_result(
            "D 仅连接 B",
            lambda: _peer_pubkeys(client_d) == {self.fiber2.get_pubkey()},
            timeout=20,
        )
        d_ch2 = wait_for_result(
            "D 经主动同步收录 Ch2",
            lambda: _find_graph_channel(client_d, ch2_outpoint),
            timeout=30,
        )
        wait_for_result(
            "D 完成初始图同步",
            lambda: client_d.node_info()["synced_to_graph"] is True,
            timeout=30,
        )

        assert d_ch2["created_timestamp"] == ch2_expected_ts
        assert _graph_channel_outpoints(client_d) == {ch2_outpoint}
        assert self.fiber2.get_pubkey() in _peer_pubkeys(client_d)
        assert fiber_d.get_pubkey() in _peer_pubkeys(client_b)
        assert _live_cell_with_data_requests(
            proxy_d, ch1_tx_hash
        ), "D 应先通过 get_live_cell 检查已花费 Ch1"
        assert _requests_for_tx_hash(
            proxy_d.recorded_requests(method="get_transaction"), ch1_tx_hash
        ), "D 对已花费 Ch1 应回退调用 get_transaction 以推进主动同步游标"
        assert _live_cell_with_data_requests(
            proxy_d, ch2_tx_hash
        ), "D 应对存活 Ch2 调用 get_live_cell(with_data=true)"
        ch2_get_tx = _requests_for_tx_hash(
            proxy_d.recorded_requests(method="get_transaction"), ch2_tx_hash
        )
        assert ch2_get_tx == [], f"D 不应对存活 Ch2 调用 get_transaction: {ch2_get_tx}"

    # TEST-MAP: GCA-05
    def test_transient_get_live_cell_error_defers_and_recovers_without_ban(self):
        """
        1. 启动被动观测节点 C（经 CkbRpcProxy）并连接 B，待初始同步完成后由代理拦截 get_live_cell 返回 JSON-RPC 错误。
        2. 故障期间 A 与 B 开通公开 CKB 通道 Ch1 并在双端入图，保持拦截约 3 秒，核对 C 延后未收录 Ch1 且不断开 B。
        3. 解除代理拦截，核对 C 自动通过 get_live_cell(with_data=true) 收录 Ch1、时间戳一致、零 get_transaction 且双端保持连接。
        """
        # 拓扑：A (fiber1) --[public CKB Ch1]--> B (fiber2) <-- C (proxy_c)
        # 1. 启动被动观测节点 C（经代理）连入 B，待同步就绪后开启 get_live_cell 错误拦截。
        proxy_c = self._start_proxy()
        fiber_c = self.start_new_fiber(
            generate_account_privakey(), config=self._proxy_fiber_config(proxy_c)
        )
        fiber_c.connect_peer(self.fiber2)
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        client_c = FiberRPCClient(fiber_c.get_client().url, try_count=1, timeout=10)
        wait_for_result(
            "C 完成初始图同步",
            lambda: client_c.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        assert self.fiber2.get_pubkey() in _peer_pubkeys(client_c)

        proxy_c.block_method_with_error(
            "get_live_cell", -32000, "simulated transient CKB get_live_cell failure"
        )
        try:
            # 2. 故障期间 A-B 开通公开通道并入图，维持 ~3 秒确认 C 延后且不误封 B。
            ch1_id = self.open_channel(
                self.fiber1,
                self.fiber2,
                DEFAULT_MIN_DEPOSIT_CKB + 100 * CKB,
                0,
            )
            ch1_a = _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch1_id)
            ch1_outpoint = ch1_a["channel_outpoint"]
            ch1_tx_hash, ch1_index = _decode_channel_outpoint(ch1_outpoint)
            wait_for_result(
                "A 与 B 均已收录 Ch1",
                lambda: _find_graph_channel(client_a, ch1_outpoint) is not None
                and _find_graph_channel(client_b, ch1_outpoint) is not None,
                timeout=30,
            )
            time.sleep(3)
            assert (
                _find_graph_channel(client_c, ch1_outpoint) is None
            ), "get_live_cell 故障期间 C 不应提前收录 Ch1"
            assert self.fiber2.get_pubkey() in _peer_pubkeys(client_c)
            assert fiber_c.get_pubkey() in _peer_pubkeys(client_b)

            # 3. 解除拦截并记录游标，验证 C 自动恢复收录且零 get_transaction。
            recover_cursor = proxy_c.request_cursor()
        finally:
            proxy_c.unblock_methods()

        c_ch1 = wait_for_result(
            "恢复转发后 C 自动收录 Ch1",
            lambda: _find_graph_channel(client_c, ch1_outpoint),
            timeout=30,
        )
        _, expected_ts = self._onchain_live_cell_and_timestamp(ch1_tx_hash, ch1_index)
        assert c_ch1["created_timestamp"] == expected_ts
        assert self.fiber2.get_pubkey() in _peer_pubkeys(client_c)
        assert fiber_c.get_pubkey() in _peer_pubkeys(client_b)
        assert _live_cell_with_data_requests(
            proxy_c, ch1_tx_hash, since=recover_cursor
        ), "恢复后 C 应通过 get_live_cell(with_data=true) 完成延后通道校验"
        c_get_tx = _requests_for_tx_hash(
            proxy_c.recorded_requests(since=recover_cursor, method="get_transaction"),
            ch1_tx_hash,
        )
        assert (
            c_get_tx == []
        ), f"恢复后 C 不应对存活 Ch1 调用 get_transaction: {c_get_tx}"
