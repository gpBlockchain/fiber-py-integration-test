"""路由图 RPC 分页边界、上限费率同步与 CKB 链重组已花费缓存恢复的长期黑盒回归。

来源：nervosnetwork/fiber#1828，验证 graph_nodes/graph_channels 的 limit=0、
大 limit 与非法 after 游标校验、u64::MAX 通道费率跨节点图视图传播，以及 CKB
链重组使已花费资金 cell 恢复存活后观测节点通过 get_live_cell 复验清除已花费
缓存并重新收录通道与最新费率。
"""

import shutil
import socket
import tempfile
import time

import requests

from framework.basic_fiber import FiberTest
from framework.basic_share_fiber import SharedFiberTest
from framework.ckb_rpc_proxy import CkbRpcProxy
from framework.fiber_rpc import FiberRPCClient
from framework.helper.fiber_ops import start_fiber, wait_for_result
from framework.util import generate_account_privakey

CKB = 100000000
MAX_U64 = (1 << 64) - 1
INVALID_PARAMS_CODE = -32602


def _raw_rpc(url: str, method: str, params: list) -> dict:
    """发送单次原始 HTTP JSON-RPC 请求并返回完整响应体（含 error.code）。"""
    resp = requests.post(
        url,
        json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params},
        headers={"Content-Type": "application/json"},
        timeout=15,
    )
    assert resp.status_code == 200, f"意外 HTTP 状态码 {resp.status_code}: {resp.text}"
    return resp.json()


def _decode_channel_outpoint(outpoint_hex: str) -> tuple[str, int]:
    """解析 36 字节 Molecule 编码的 channel_outpoint 为 (tx_hash, output_index)。"""
    raw = bytes.fromhex(outpoint_hex.removeprefix("0x"))
    assert len(raw) == 36, f"意外的 channel_outpoint 长度: {len(raw)} ({outpoint_hex})"
    return "0x" + raw[:32].hex(), int.from_bytes(raw[32:36], "little")


def _find_graph_channel(client, channel_outpoint: str):
    """在 graph_channels 中按 channel_outpoint 查找条目，未收录返回 None。"""
    channels = client.graph_channels({"limit": "0x1f4"})["channels"]
    for ch in channels:
        if ch["channel_outpoint"] == channel_outpoint:
            return ch
    return None


def _direction_fee_rate(entry: dict, pubkey: str):
    """返回 graph_channels 条目中指定节点方向的 fee_rate，缺失返回 None。"""
    if entry.get("node1") == pubkey:
        upd = entry.get("update_info_of_node1")
    elif entry.get("node2") == pubkey:
        upd = entry.get("update_info_of_node2")
    else:
        return None
    return None if upd is None else upd.get("fee_rate")


def _peer_pubkeys(client) -> set[str]:
    """返回节点当前已连接对端公钥集合。"""
    return {peer["pubkey"] for peer in client.list_peers()["peers"]}


def _get_channel_by_id(client, peer_pubkey: str, channel_id: str) -> dict:
    """查询指定对端下的单个通道记录。"""
    channels = client.list_channels({"pubkey": peer_pubkey})["channels"]
    matched = [ch for ch in channels if ch["channel_id"] == channel_id]
    assert len(matched) == 1, f"期望找到唯一通道 {channel_id}，实际={channels}"
    return matched[0]


def _requests_for_tx_hash(requests_list: list[dict], tx_hash: str) -> list[dict]:
    """筛选 CkbRpcProxy 记录中参数匹配指定 tx_hash 的 JSON-RPC 请求。"""
    target = tx_hash.lower()
    matched = []
    for entry in requests_list:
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


def _wait_tcp_port_bindable(port: int, timeout: int = 90) -> None:
    """等待本地 TCP 监听端口解除占用/TIME_WAIT，可供重启节点重新绑定。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return
            except OSError:
                time.sleep(0.5)
    raise AssertionError(f"端口 {port} 在 {timeout}s 内仍不可绑定")


class TestGraphRpcPaginationAndMaxFeeRate(SharedFiberTest):
    """共享 3 节点 2 公开通道拓扑，验证分页上下界与 u64::MAX 费率同步。"""

    fiber1_rpc_port = 8680
    fiber1_p2p_port = 8681
    fiber2_rpc_port = 8682
    fiber2_p2p_port = 8683
    extra_fiber_rpc_port = 8684
    extra_fiber_p2p_port = 8690

    _topology_ready = False
    fiber3 = None
    ch_ab_id = None
    ch_bc_id = None
    ab_outpoint = None
    bc_outpoint = None

    def _ensure_topology(self):
        """建立并同步 A(fiber1) - B(fiber2) - C(fiber3) 的 2 条公开 CKB 通道。"""
        cls = self.__class__
        if cls._topology_ready:
            return
        account_c = self.generate_account(1000)
        fiber_c = self.start_new_fiber(account_c)
        fiber_c.connect_peer(self.fiber2)
        ch_ab_id = self.open_channel(self.fiber1, self.fiber2, 200 * CKB, 0)
        ch_bc_id = self.open_channel(self.fiber2, fiber_c, 200 * CKB, 0)

        ab_outpoint = _get_channel_by_id(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), ch_ab_id
        )["channel_outpoint"]
        bc_outpoint = _get_channel_by_id(
            self.fiber2.get_client(), fiber_c.get_pubkey(), ch_bc_id
        )["channel_outpoint"]
        expected_nodes = {
            self.fiber1.get_pubkey(),
            self.fiber2.get_pubkey(),
            fiber_c.get_pubkey(),
        }
        expected_channels = {ab_outpoint, bc_outpoint}

        for node in (self.fiber1, self.fiber2, fiber_c):
            client = FiberRPCClient(node.get_client().url, try_count=1, timeout=10)
            wait_for_result(
                f"{node.rpc_port} 收录全部 3 节点与 2 通道",
                lambda c=client: (
                    {n["pubkey"] for n in c.graph_nodes({"limit": "0x1f4"})["nodes"]}
                    == expected_nodes
                    and {
                        ch["channel_outpoint"]
                        for ch in c.graph_channels({"limit": "0x1f4"})["channels"]
                    }
                    == expected_channels
                ),
                timeout=60,
            )

        cls.fiber3 = fiber_c
        cls.ch_ab_id = ch_ab_id
        cls.ch_bc_id = ch_bc_id
        cls.ab_outpoint = ab_outpoint
        cls.bc_outpoint = bc_outpoint
        cls._topology_ready = True

    # TEST-MAP: GGH-01
    def test_graph_rpc_pagination_bounds_and_invalid_cursor(self):
        """
        1. 复用 3 节点 2 公开通道已同步拓扑，确认全量节点与通道真值集合。
        2. 对 graph_nodes 与 graph_channels 分别校验 limit=0x0 返回空列表与 "0x" 空游标。
        3. 对 graph_nodes 与 graph_channels 校验 limit=0x1 逐页遍历无遗漏无重复，且 limit=0x3e8 与 limit=u64::MAX 正常返回全量集合。
        4. 对 graph_nodes 与 graph_channels 校验非法 after 游标在默认 limit 与 limit=0x0 下均返回 JSON-RPC -32602 错误。
        """
        # 拓扑：A (fiber1) --[public CKB]--> B (fiber2) --[public CKB]--> C (fiber3)
        # 1. 确保 3 节点 2 公开通道拓扑已同步并构造真值集合。
        self._ensure_topology()
        url_a = self.fiber1.get_client().url
        url_c = self.fiber3.get_client().url
        expected_pubkeys = {
            self.fiber1.get_pubkey(),
            self.fiber2.get_pubkey(),
            self.fiber3.get_pubkey(),
        }
        expected_outpoints = {self.ab_outpoint, self.bc_outpoint}

        # 2. 在 A 与 C 上分别核对 limit="0x0" 返回空列表与 "0x" 空游标。
        for url in (url_a, url_c):
            zero_nodes = _raw_rpc(url, "graph_nodes", [{"limit": "0x0"}])
            assert "error" not in zero_nodes, zero_nodes
            assert zero_nodes["result"]["nodes"] == []
            assert zero_nodes["result"]["last_cursor"] == "0x"

            zero_channels = _raw_rpc(url, "graph_channels", [{"limit": "0x0"}])
            assert "error" not in zero_channels, zero_channels
            assert zero_channels["result"]["channels"] == []
            assert zero_channels["result"]["last_cursor"] == "0x"

        # 3. 校验 limit="0x1" 逐页遍历与大 limit（0x3e8、u64::MAX）均与真值一致。
        for method, list_key, id_key, expected_ids in (
            ("graph_nodes", "nodes", "pubkey", expected_pubkeys),
            ("graph_channels", "channels", "channel_outpoint", expected_outpoints),
        ):
            collected = []
            after = None
            for _ in range(len(expected_ids) + 2):
                params = {"limit": "0x1"}
                if after is not None:
                    params["after"] = after
                resp = _raw_rpc(url_a, method, [params])
                assert "error" not in resp, resp
                items = resp["result"][list_key]
                if not items:
                    break
                assert len(items) == 1
                collected.append(items[0][id_key])
                after = resp["result"]["last_cursor"]
            assert len(collected) == len(expected_ids)
            assert set(collected) == expected_ids

            for large_limit in ("0x3e8", hex(MAX_U64)):
                resp = _raw_rpc(url_a, method, [{"limit": large_limit}])
                assert "error" not in resp, (method, large_limit, resp)
                returned_ids = {item[id_key] for item in resp["result"][list_key]}
                assert returned_ids == expected_ids

        # 4. 校验非法 after 游标在默认 limit 与 limit="0x0" 下均优先报 -32602。
        for method in ("graph_nodes", "graph_channels"):
            for params in (
                {"after": "0x1234"},
                {"limit": "0x0", "after": "0x1234"},
            ):
                resp = _raw_rpc(url_a, method, [params])
                assert "error" in resp, f"{method}({params}) 应拒绝非法 after: {resp}"
                assert resp["error"]["code"] == INVALID_PARAMS_CODE, resp

    # TEST-MAP: GGH-05
    def test_graph_channels_preserves_u64_max_fee_rate(self):
        """
        1. 复用 3 节点 2 公开通道拓扑，由 A 将通道 A-B 的 tlc_fee_proportional_millionths 更新为 u64::MAX（0xffffffffffffffff）。
        2. 核对 A 本地 list_channels 与 A、B、C 三端 graph_channels 中 A 方向 fee_rate 均精确等于 0xffffffffffffffff。
        3. 将费率恢复为 0x3e8，核对三端 graph_channels 均收敛回 0x3e8。
        """
        # 拓扑：A (fiber1) --[public CKB]--> B (fiber2) --[public CKB]--> C (fiber3)
        # 1. A 调用 update_channel 将公开通道 A-B 费率更新为 u64::MAX。
        self._ensure_topology()
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        client_c = FiberRPCClient(self.fiber3.get_client().url, try_count=1, timeout=10)
        pubkey_a = self.fiber1.get_pubkey()
        max_fee_hex = hex(MAX_U64)

        try:
            client_a.update_channel(
                {
                    "channel_id": self.ch_ab_id,
                    "tlc_fee_proportional_millionths": max_fee_hex,
                }
            )

            # 2. 核对 A 本地通道记录及 A、B、C 三端路由图均精确保留 0xffffffffffffffff。
            ch_a = _get_channel_by_id(client_a, self.fiber2.get_pubkey(), self.ch_ab_id)
            assert ch_a["tlc_fee_proportional_millionths"] == max_fee_hex
            for label, client in (("A", client_a), ("B", client_b), ("C", client_c)):
                wait_for_result(
                    f"{label} graph_channels 收敛至 u64::MAX 费率",
                    lambda c=client: (
                        (ch := _find_graph_channel(c, self.ab_outpoint)) is not None
                        and _direction_fee_rate(ch, pubkey_a) == max_fee_hex
                    ),
                    timeout=30,
                )
        finally:
            # 3. 恢复默认费率 0x3e8，保持共享拓扑清洁并核对三端收敛。
            client_a.update_channel(
                {
                    "channel_id": self.ch_ab_id,
                    "tlc_fee_proportional_millionths": hex(1000),
                }
            )
            for label, client in (("A", client_a), ("B", client_b), ("C", client_c)):
                wait_for_result(
                    f"{label} graph_channels 恢复 0x3e8 费率",
                    lambda c=client: (
                        (ch := _find_graph_channel(c, self.ab_outpoint)) is not None
                        and _direction_fee_rate(ch, pubkey_a) == hex(1000)
                    ),
                    timeout=30,
                )


class TestGossipSpentChannelReorg(FiberTest):
    """独立 CKB 链状态隔离环境，验证链重组后已花费通道缓存失效与重收录。"""

    fiber1_rpc_port = 8720
    fiber1_p2p_port = 8721
    fiber2_rpc_port = 8722
    fiber2_p2p_port = 8723
    extra_fiber_rpc_port = 8724
    extra_fiber_p2p_port = 8730

    def setup_method(self, method):
        self._proxies = []
        self._backup_dirs = []
        super().setup_method(method)

    def teardown_method(self, method):
        try:
            super().teardown_method(method)
        finally:
            for proxy in getattr(self, "_proxies", []):
                proxy.stop()
            self._proxies = []
            for path in getattr(self, "_backup_dirs", []):
                shutil.rmtree(path, ignore_errors=True)
            self._backup_dirs = []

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

    # TEST-MAP: GGH-06
    def test_reorg_restoring_spent_channel_evicts_spent_cache_and_readmits(self):
        """
        1. 启动中继 R（由 B 出站连接 R），A-B 开通公开通道 Ch1 并在 A/B/R 均入图后停矿记录高度 H_open，备份 A 与 B 的数据目录。
        2. 恢复挖矿并协作关闭 Ch1，确认链上资金 cell 变为 unknown；启动仅连 R 的观测节点 D（经 CkbRpcProxy），确认 D 同步完成、将 Ch1 记入已花费缓存且未收录 Ch1。
        3. 停矿并停止 A 与 B，调用 CKB truncate 回滚至 H_open、清空交易池并挖空块，确认 Ch1 资金 cell 在链上恢复为 live。
        4. 从关闭前备份恢复 A 与 B 并重连 R，由 A 将 Ch1 费率更新为 7777，核对代理观测到 D 新增 get_live_cell 复验且 D 重新收录 Ch1、费率更新为 0x1e61 并保持连接 R。
        """
        # 拓扑：A (fiber1) --[public CKB Ch1]--> B (fiber2) --> R (relay) <-- D (proxy_d)
        # 1. 启动中继 R 并建立公开通道 Ch1，三端入图后停矿记录 H_open 并备份 A/B。
        fiber_r = self.start_new_fiber(generate_account_privakey())
        self.fiber2.connect_peer(fiber_r)
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        client_r = FiberRPCClient(fiber_r.get_client().url, try_count=1, timeout=10)

        ch1_id = self.open_channel(self.fiber1, self.fiber2, 200 * CKB, 0)
        ch1_a = _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch1_id)
        ch1_outpoint = ch1_a["channel_outpoint"]
        ch1_tx_hash, ch1_index = _decode_channel_outpoint(ch1_outpoint)
        for label, client in (("A", client_a), ("B", client_b), ("R", client_r)):
            wait_for_result(
                f"{label} 收录 Ch1",
                lambda c=client: _find_graph_channel(c, ch1_outpoint),
                timeout=30,
            )

        self.node.stop_miner()
        h_open = self.node.getClient().get_tip_block_number()
        h_open_hash = self.node.getClient().get_block_hash(hex(h_open))
        assert (
            self.node.getClient().get_live_cell(hex(ch1_index), ch1_tx_hash, False)[
                "status"
            ]
            == "live"
        )

        # 停机备份 A 与 B 的关闭前状态（先停出站端 A，再停 B，减少监听端 TIME_WAIT）。
        backup_root = tempfile.mkdtemp(prefix="ggh06_backup_")
        self._backup_dirs.append(backup_root)
        self.fiber1.stop()
        self.fiber2.stop()
        shutil.copytree(self.fiber1.tmp_path, f"{backup_root}/node1")
        shutil.copytree(self.fiber2.tmp_path, f"{backup_root}/node2")

        # 2. 重启 A/B 并协作关闭 Ch1，确认链上花费后由 D（经代理）仅连 R 写入已花费缓存。
        _wait_tcp_port_bindable(self.fiber1_p2p_port)
        _wait_tcp_port_bindable(self.fiber2_p2p_port)
        start_fiber(self.fiber2, peers=(fiber_r,), log_level=self.fnn_log_level)
        start_fiber(self.fiber1, peers=(self.fiber2,), log_level=self.fnn_log_level)
        self.node.start_miner()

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
            "Ch1 资金 cell 在链上变为 unknown",
            lambda: self.node.getClient().get_live_cell(
                hex(ch1_index), ch1_tx_hash, False
            )["status"]
            == "unknown",
            timeout=30,
        )
        self.node.stop_miner()

        proxy_d = CkbRpcProxy(self.node.rpcUrl)
        proxy_d.start()
        self._proxies.append(proxy_d)
        fiber_d = self.start_new_fiber(
            generate_account_privakey(),
            config=self._proxy_fiber_config(proxy_d),
            env={"FIBER_MIN_OUTBOUND_PEERS": "0"},
        )
        client_d = FiberRPCClient(fiber_d.get_client().url, try_count=1, timeout=10)
        fiber_d.connect_peer(fiber_r)
        wait_for_result(
            "D 仅连接 R 且完成初始图同步",
            lambda: _peer_pubkeys(client_d) == {fiber_r.get_pubkey()}
            and client_d.node_info()["synced_to_graph"] is True,
            timeout=30,
        )
        assert _find_graph_channel(client_d, ch1_outpoint) is None
        pre_reorg_live_calls = _requests_for_tx_hash(
            proxy_d.recorded_requests(method="get_live_cell"), ch1_tx_hash
        )
        assert pre_reorg_live_calls, "重组前 D 应对已花费 Ch1 发起过 get_live_cell 查询"
        pre_reorg_cursor = proxy_d.request_cursor()

        # 3. 停 A/B，执行 CKB truncate 回滚至 H_open 并挖空块使 Ch1 恢复 live。
        self.fiber1.stop()
        self.fiber2.stop()
        self.node.getClient().truncate(h_open_hash)
        self.node.getClient().clear_tx_pool()
        for _ in range(3):
            self.Miner.miner_with_version(self.node, "0x0")
        assert (
            self.node.getClient().get_live_cell(hex(ch1_index), ch1_tx_hash, False)[
                "status"
            ]
            == "live"
        ), "链重组后 Ch1 资金 cell 应恢复为 live"

        # 4. 恢复关闭前 A/B 备份并更新 Ch1 费率，核对 D 复验并重新收录 Ch1。
        shutil.rmtree(self.fiber1.tmp_path)
        shutil.rmtree(self.fiber2.tmp_path)
        shutil.copytree(f"{backup_root}/node1", self.fiber1.tmp_path)
        shutil.copytree(f"{backup_root}/node2", self.fiber2.tmp_path)
        _wait_tcp_port_bindable(self.fiber1_p2p_port)
        _wait_tcp_port_bindable(self.fiber2_p2p_port)
        start_fiber(self.fiber2, peers=(fiber_r,), log_level=self.fnn_log_level)
        start_fiber(self.fiber1, peers=(self.fiber2,), log_level=self.fnn_log_level)

        wait_for_result(
            "恢复后 A/B 通道回到 ChannelReady",
            lambda: (
                _get_channel_by_id(client_a, self.fiber2.get_pubkey(), ch1_id)["state"][
                    "state_name"
                ]
                == "ChannelReady"
                and _get_channel_by_id(client_b, self.fiber1.get_pubkey(), ch1_id)[
                    "state"
                ]["state_name"]
                == "ChannelReady"
            ),
            timeout=30,
        )
        new_fee_hex = hex(7777)
        pubkey_a = self.fiber1.get_pubkey()
        client_a.update_channel(
            {
                "channel_id": ch1_id,
                "tlc_fee_proportional_millionths": new_fee_hex,
            }
        )

        recovered = wait_for_result(
            "D 清除已花费缓存并重新收录 Ch1 及新费率 7777",
            lambda: (
                (ch := _find_graph_channel(client_d, ch1_outpoint))
                if (ch := _find_graph_channel(client_d, ch1_outpoint)) is not None
                and _direction_fee_rate(ch, pubkey_a) == new_fee_hex
                else None
            ),
            timeout=45,
        )
        assert _direction_fee_rate(recovered, pubkey_a) == new_fee_hex
        assert fiber_r.get_pubkey() in _peer_pubkeys(client_d)
        post_reorg_live_calls = _requests_for_tx_hash(
            proxy_d.recorded_requests(since=pre_reorg_cursor, method="get_live_cell"),
            ch1_tx_hash,
        )
        assert (
            post_reorg_live_calls
        ), "链重组后 D 应通过 get_live_cell 复验已花费缓存并重新收录 Ch1"
