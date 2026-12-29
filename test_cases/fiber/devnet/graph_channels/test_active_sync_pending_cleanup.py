"""Gossip active-sync pending-message cleanup regressions (nervosnetwork/fiber#1925).

Verifies that when active sync settles a previously pending ChannelAnnouncement
(via same-peer `Duplicate` retry or another peer's `InsertedDuplicate`) as either
stale (spent funding cell) or invalid (unknown funding transaction), the peer's
pending entry is immediately removed so the next store-maintenance sweep does not
repeat CKB RPC lookups or penalize the peer a second time.

Also verifies that continuous CKB RPC failures keep the announcement pending
across retries and allow normal graph synchronization once CKB recovers.

Upstream references:
- PR: https://github.com/nervosnetwork/fiber/pull/1925 (merge commit 9a90ca40)
- Issue: https://github.com/nervosnetwork/fiber/issues/1866
- Acceptance: https://github.com/nervosnetwork/acceptance-internal/issues/1912
"""

import time

from framework.basic_share_fiber import SharedFiberTest
from framework.ckb_rpc_proxy import CkbRpcProxy

CHANNEL_CAPACITY = 150 * 100000000  # 150 CKB
UNKNOWN_TX_RESPONSE = {
    "cycles": None,
    "fee": None,
    "min_replace_fee": None,
    "time_added_to_pool": None,
    "transaction": None,
    "tx_status": {
        "block_hash": None,
        "reason": None,
        "status": "unknown",
    },
}
UNKNOWN_CELL_RESPONSE = {
    "cell": None,
    "status": "unknown",
    "block_hash": None,
}


def _parse_channel_outpoint(channel_outpoint: str) -> tuple[str, str]:
    """Decode Molecule-encoded OutPoint hex (`0x<32B tx_hash><4B le index>`)."""
    raw = (
        channel_outpoint[2:] if channel_outpoint.startswith("0x") else channel_outpoint
    )
    assert (
        len(raw) == 72
    ), f"unexpected channel_outpoint hex length: {channel_outpoint!r}"
    tx_hash = f"0x{raw[:64].lower()}"
    index = int.from_bytes(bytes.fromhex(raw[64:72]), "little")
    return tx_hash, hex(index)


def _matches_live_cell(call: dict, tx_hash: str, index_hex: str) -> bool:
    if call.get("method") != "get_live_cell":
        return False
    params = call.get("params") or []
    if not params or not isinstance(params[0], dict):
        return False
    req_tx = str(params[0].get("tx_hash", "")).lower()
    req_idx = params[0].get("index")
    if req_tx != tx_hash.lower() or req_idx is None:
        return False
    return int(req_idx, 16) == int(index_hex, 16)


def _matches_get_tx(call: dict, tx_hash: str) -> bool:
    if call.get("method") != "get_transaction":
        return False
    params = call.get("params") or []
    return bool(params) and str(params[0]).lower() == tx_hash.lower()


def _peer_pubkeys(fiber) -> set[str]:
    peers = fiber.get_client().list_peers().get("peers", [])
    return {peer["pubkey"] for peer in peers}


def _graph_channel_outpoints(fiber) -> set[str]:
    channels = fiber.get_client().graph_channels({}).get("channels", [])
    return {ch["channel_outpoint"] for ch in channels}


def _graph_node_pubkeys(fiber) -> set[str]:
    nodes = fiber.get_client().graph_nodes({}).get("nodes", [])
    return {node["pubkey"] for node in nodes}


def _wait_until(predicate, timeout: float, description: str, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {description}")


def _wait_peer_connected(node_a, node_b, timeout: float = 15.0):
    pub_a = node_a.get_pubkey()
    pub_b = node_b.get_pubkey()
    _wait_until(
        lambda: pub_b in _peer_pubkeys(node_a) and pub_a in _peer_pubkeys(node_b),
        timeout=timeout,
        description=f"mutual peer connection between {pub_a} and {pub_b}",
    )


def _wait_peer_disconnected(node_a, node_b, timeout: float = 15.0):
    pub_a = node_a.get_pubkey()
    pub_b = node_b.get_pubkey()
    _wait_until(
        lambda: pub_b not in _peer_pubkeys(node_a)
        and pub_a not in _peer_pubkeys(node_b),
        timeout=timeout,
        description=f"mutual peer disconnect between {pub_a} and {pub_b}",
    )


class TestActiveSyncPendingCleanup(SharedFiberTest):
    """Black-box regressions for active-sync pending-message cleanup."""

    def _build_sync_node_config(
        self,
        proxy_url: str,
        *,
        maintenance_interval_ms: int,
        active_sync_peers: int = 1,
        gossip_policy_yaml: str | None = None,
    ) -> dict:
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        config = {
            "ckb_rpc_url": proxy_url,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
            "fiber_gossip_store_maintenance_interval_ms": maintenance_interval_ms,
            "fiber_gossip_network_num_targeted_active_syncing_peers": active_sync_peers,
            "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
        }
        if gossip_policy_yaml is not None:
            config["fiber_gossip_policy"] = gossip_policy_yaml
        return config

    # TEST-MAP: GOSSIP-PEND-01
    def test_stale_announcement_retry_drops_pending_before_sweep(self):
        """单对端活跃同步重试定案已关闭通道公告后，维护周期不再重复查链。

        1. fiber1 与 fiber2 建立 150 CKB 公开通道 C1，并确认双方路由图收录 C1。
        2. 协作关闭 C1 并等待链上资金 cell 变为已花费（unknown）。
        3. 经 CkbRpcProxy 启动 fiber3（维护周期 6s），配置代理仅对 C1 的首次 get_live_cell 返回 RPC 错误，后续自动放行。
        4. fiber3 连接 fiber1，等待首次错误触发待定状态及 500ms 活跃同步重试完成 Stale 定案与图同步。
        5. 清零代理记录并等待一个完整存储维护周期（8s），断言不再对 C1 发起任何 CKB RPC 且双端连接正常。
        """
        # 拓扑: fiber1 --(公开通道 C1, 关闭后资金 cell 已花费)--> fiber2；fiber3 经 CkbRpcProxy 主动同步 fiber1
        # 1. fiber1 与 fiber2 建立 150 CKB 公开通道 C1，并确认双方路由图收录 C1。
        fiber1_pub = self.fiber1.get_pubkey()
        fiber2_pub = self.fiber2.get_pubkey()
        channel_id = self.open_channel(
            self.fiber1,
            self.fiber2,
            CHANNEL_CAPACITY,
            0,
            other_config={"public": True},
        )
        channel_info = next(
            ch
            for ch in self.fiber1.get_client().list_channels(
                {"pubkey": fiber2_pub, "include_closed": True}
            )["channels"]
            if ch["channel_id"] == channel_id
        )
        channel_outpoint = channel_info["channel_outpoint"]
        tx_hash, index_hex = _parse_channel_outpoint(channel_outpoint)
        _wait_until(
            lambda: channel_outpoint in _graph_channel_outpoints(self.fiber1)
            and channel_outpoint in _graph_channel_outpoints(self.fiber2),
            timeout=20,
            description=f"public channel {channel_outpoint} to appear in fiber1/fiber2 graph",
        )

        # 2. 协作关闭 C1 并等待链上资金 cell 变为已花费（unknown）。
        self.fiber1.get_client().shutdown_channel(
            {
                "channel_id": channel_id,
                "close_script": self.get_account_script(self.fiber1.account_private),
                "fee_rate": "0x3fc",
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(),
            fiber2_pub,
            "Closed",
            channel_id=channel_id,
            include_closed=True,
        )
        self.wait_for_channel_state(
            self.fiber2.get_client(),
            fiber1_pub,
            "Closed",
            channel_id=channel_id,
            include_closed=True,
        )
        _wait_until(
            lambda: self.node.getClient().get_live_cell(index_hex, tx_hash, False)[
                "status"
            ]
            == "unknown",
            timeout=20,
            description=f"funding cell {tx_hash}:{index_hex} to become spent",
        )

        # 3. 经 CkbRpcProxy 启动 fiber3（维护周期 6s），配置代理仅对 C1 的首次 get_live_cell 返回 RPC 错误，后续自动放行。
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        fiber3 = None
        try:
            target_errors_injected = {"count": 0}

            def live_cell_handler(params):
                if not params or not isinstance(params[0], dict):
                    return None
                if (
                    str(params[0].get("tx_hash", "")).lower() == tx_hash
                    and int(params[0].get("index", "0x0"), 16) == int(index_hex, 16)
                    and target_errors_injected["count"] == 0
                ):
                    target_errors_injected["count"] += 1
                    return ("error", -32000, "injected transient CKB RPC error")
                return None

            proxy.set_method_handler("get_live_cell", live_cell_handler)
            fiber3 = self.start_new_fiber(
                self.generate_random_preimage(),
                config=self._build_sync_node_config(
                    proxy.url,
                    maintenance_interval_ms=6000,
                    active_sync_peers=1,
                ),
            )

            # 4. fiber3 连接 fiber1，等待首次错误触发待定状态及 500ms 活跃同步重试完成 Stale 定案与图同步。
            fiber3.connect_peer(self.fiber1)
            _wait_peer_connected(fiber3, self.fiber1)

            assert proxy.wait_for_call(
                lambda c: c["action"] == "custom_error"
                and _matches_live_cell(c, tx_hash, index_hex),
                timeout=15,
            ), "proxy did not observe initial injected get_live_cell error for C1"
            assert proxy.wait_for_call(
                lambda c: c["action"] == "forwarded" and _matches_get_tx(c, tx_hash),
                timeout=15,
            ), "proxy did not observe retry get_transaction lookup for stale C1"
            _wait_until(
                lambda: fiber1_pub in _graph_node_pubkeys(fiber3),
                timeout=15,
                description="fiber3 to complete active sync with fiber1",
            )
            assert channel_outpoint not in _graph_channel_outpoints(
                fiber3
            ), "closed channel C1 should not be added to fiber3 graph_channels"

            # 5. 清零代理记录并等待一个完整存储维护周期（8s），断言不再对 C1 发起任何 CKB RPC 且双端连接正常。
            time.sleep(1.0)
            proxy.clear_calls()
            time.sleep(8.0)

            sweep_live_calls = proxy.get_calls(
                "get_live_cell",
                predicate=lambda c: _matches_live_cell(c, tx_hash, index_hex),
            )
            sweep_tx_calls = proxy.get_calls(
                "get_transaction",
                predicate=lambda c: _matches_get_tx(c, tx_hash),
            )
            assert sweep_live_calls == [], (
                f"expected 0 get_live_cell calls for settled stale C1 in maintenance sweep, "
                f"got {len(sweep_live_calls)}: {sweep_live_calls}"
            )
            assert sweep_tx_calls == [], (
                f"expected 0 get_transaction calls for settled stale C1 in maintenance sweep, "
                f"got {len(sweep_tx_calls)}: {sweep_tx_calls}"
            )
            assert fiber1_pub in _peer_pubkeys(fiber3)
            assert fiber3.get_pubkey() in _peer_pubkeys(self.fiber1)
        finally:
            if fiber3 is not None:
                fiber3.stop()
            proxy.stop()

    # TEST-MAP: GOSSIP-PEND-02
    def test_invalid_announcement_retry_avoids_double_penalty_ban(self):
        """单对端活跃同步重试定案无效通道公告后，维护周期不再重复查链或二次惩罚触发误封禁。

        1. fiber1 与 fiber2 建立 150 CKB 活跃公开通道 C2，并确认 fiber1 路由图已收录 C2。
        2. 经 CkbRpcProxy 启动 fiber3（维护周期 5s，ban.threshold=150，duration_ms=600000）。
        3. 代理对 C2 首次 get_live_cell 注入 RPC 错误，随后对 C2 返回 unknown cell 与 unknown tx，触发 500ms 重试拒绝 C2 并记第 1 次违规分（100 < 150）。
        4. 验证首轮拒绝后双端仍保持连接，立即断开 fiber1 避开 10s 再次同步，清零代理记录并等待一个完整维护周期（7s），断言零冗余 CKB RPC。
        5. 恢复代理正常转发并由 fiber3 重连 fiber1，断言双端稳定保持连接（未被二次惩罚误封禁）且 fiber3 正常收录 C2。
        """
        # 拓扑: fiber1 --(活跃公开通道 C2)--> fiber2；fiber3 (ban.threshold=150) 经 CkbRpcProxy 主动同步 fiber1
        # 1. fiber1 与 fiber2 建立 150 CKB 活跃公开通道 C2，并确认 fiber1 路由图已收录 C2。
        fiber1_pub = self.fiber1.get_pubkey()
        fiber2_pub = self.fiber2.get_pubkey()
        channel_id = self.open_channel(
            self.fiber1,
            self.fiber2,
            CHANNEL_CAPACITY,
            0,
            other_config={"public": True},
        )
        channel_info = next(
            ch
            for ch in self.fiber1.get_client().list_channels(
                {"pubkey": fiber2_pub, "include_closed": True}
            )["channels"]
            if ch["channel_id"] == channel_id
        )
        channel_outpoint = channel_info["channel_outpoint"]
        tx_hash, index_hex = _parse_channel_outpoint(channel_outpoint)
        _wait_until(
            lambda: channel_outpoint in _graph_channel_outpoints(self.fiber1),
            timeout=20,
            description=f"public channel {channel_outpoint} to appear in fiber1 graph",
        )

        # 2. 经 CkbRpcProxy 启动 fiber3（维护周期 5s，ban.threshold=150，duration_ms=600000）。
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        fiber3 = None
        try:
            state = {"mode": "inject", "live_calls": 0}

            def live_cell_handler(params):
                if state["mode"] != "inject":
                    return None
                if not params or not isinstance(params[0], dict):
                    return None
                if str(params[0].get("tx_hash", "")).lower() == tx_hash and int(
                    params[0].get("index", "0x0"), 16
                ) == int(index_hex, 16):
                    state["live_calls"] += 1
                    if state["live_calls"] == 1:
                        return ("error", -32000, "injected transient CKB RPC error")
                    return ("result", UNKNOWN_CELL_RESPONSE)
                return None

            def get_tx_handler(params):
                if state["mode"] != "inject":
                    return None
                if params and str(params[0]).lower() == tx_hash:
                    return ("result", UNKNOWN_TX_RESPONSE)
                return None

            proxy.set_method_handler("get_live_cell", live_cell_handler)
            proxy.set_method_handler("get_transaction", get_tx_handler)

            gossip_policy_yaml = (
                "gossip_policy:\n"
                "  ban:\n"
                "    threshold: 150\n"
                "    duration_ms: 600000\n"
            )
            fiber3 = self.start_new_fiber(
                self.generate_random_preimage(),
                config=self._build_sync_node_config(
                    proxy.url,
                    maintenance_interval_ms=5000,
                    active_sync_peers=1,
                    gossip_policy_yaml=gossip_policy_yaml,
                ),
            )

            # 3. 连接 fiber1，等待首次错误及 500ms 重试收到 unknown tx 触发第 1 次拒绝（score=100 < 150）。
            fiber3.connect_peer(self.fiber1)
            _wait_peer_connected(fiber3, self.fiber1)

            assert proxy.wait_for_call(
                lambda c: c["action"] == "custom_error"
                and _matches_live_cell(c, tx_hash, index_hex),
                timeout=15,
            ), "proxy did not observe initial injected get_live_cell error for C2"
            assert proxy.wait_for_call(
                lambda c: c["action"] == "custom_result"
                and _matches_get_tx(c, tx_hash),
                timeout=15,
            ), "proxy did not observe retry get_transaction(unknown) rejection for C2"

            # 4. 验证首轮拒绝后双端仍保持连接，立即断开 fiber1 避开 10s 再次同步，清零代理记录并等待一个完整维护周期（7s）。
            time.sleep(0.5)
            assert fiber1_pub in _peer_pubkeys(
                fiber3
            ) and fiber3.get_pubkey() in _peer_pubkeys(
                self.fiber1
            ), "single violation (100 < 150) should not ban or disconnect fiber1"

            fiber3.get_client().disconnect_peer({"pubkey": fiber1_pub})
            _wait_peer_disconnected(fiber3, self.fiber1)

            proxy.clear_calls()
            time.sleep(7.0)

            sweep_live_calls = proxy.get_calls(
                "get_live_cell",
                predicate=lambda c: _matches_live_cell(c, tx_hash, index_hex),
            )
            sweep_tx_calls = proxy.get_calls(
                "get_transaction",
                predicate=lambda c: _matches_get_tx(c, tx_hash),
            )
            assert sweep_live_calls == [], (
                f"expected 0 get_live_cell calls for settled invalid C2 in maintenance sweep, "
                f"got {len(sweep_live_calls)}: {sweep_live_calls}"
            )
            assert sweep_tx_calls == [], (
                f"expected 0 get_transaction calls for settled invalid C2 in maintenance sweep, "
                f"got {len(sweep_tx_calls)}: {sweep_tx_calls}"
            )

            # 5. 恢复代理正常转发并由 fiber3 重连 fiber1，断言双端稳定保持连接（未被二次惩罚误封禁）且 fiber3 正常收录 C2。
            state["mode"] = "pass"
            proxy.clear_method_handlers()
            fiber3.connect_peer(self.fiber1)
            _wait_peer_connected(fiber3, self.fiber1)
            time.sleep(2.0)
            assert fiber1_pub in _peer_pubkeys(
                fiber3
            ) and fiber3.get_pubkey() in _peer_pubkeys(
                self.fiber1
            ), "fiber1 was unexpectedly banned/disconnected after maintenance sweep"
            _wait_until(
                lambda: channel_outpoint in _graph_channel_outpoints(fiber3),
                timeout=20,
                description=f"fiber3 to sync valid channel {channel_outpoint} after reconnect",
            )
        finally:
            if fiber3 is not None:
                fiber3.stop()
            proxy.stop()

    # TEST-MAP: GOSSIP-PEND-03
    def test_multi_peer_shared_pending_stale_announcement_drops_both_peers(self):
        """双对端共享待定过期公告并先后完成活跃同步定案后，维护周期不再重复查链。

        1. fiber1 与 fiber2 建立 150 CKB 公开通道 C3，确认双方路由图均收录 C3 后协作关闭至资金 cell 已花费。
        2. 经 CkbRpcProxy 启动 fiber3（维护周期 10s，活跃同步目标数 2），代理先阻断 C3 的 get_live_cell。
        3. fiber3 连接 fiber1，待代理捕获首次 get_live_cell 错误后立即断开 fiber1（确保 C3 留在 fiber1 的待处理集合中）。
        4. 恢复代理正常转发，连接 fiber2 使 fiber2 必然命中 InsertedDuplicate 并完成 Stale 定案；随即在维护周期前重连 fiber1 完成 Duplicate 定案。
        5. 清零代理记录并等待一个完整存储维护周期（12s），断言不再对 C3 发起任何 CKB RPC。
        """
        # 拓扑: fiber1 --(公开通道 C3, 关闭后双方均持有 C3 公告)--> fiber2；fiber3 (active_sync=2) 先连 fiber1 留 pending，再连 fiber2 走 InsertedDuplicate，再重连 fiber1
        # 1. fiber1 与 fiber2 建立 150 CKB 公开通道 C3，确认双方路由图均收录 C3 后协作关闭至资金 cell 已花费。
        fiber1_pub = self.fiber1.get_pubkey()
        fiber2_pub = self.fiber2.get_pubkey()
        channel_id = self.open_channel(
            self.fiber1,
            self.fiber2,
            CHANNEL_CAPACITY,
            0,
            other_config={"public": True},
        )
        channel_info = next(
            ch
            for ch in self.fiber1.get_client().list_channels(
                {"pubkey": fiber2_pub, "include_closed": True}
            )["channels"]
            if ch["channel_id"] == channel_id
        )
        channel_outpoint = channel_info["channel_outpoint"]
        tx_hash, index_hex = _parse_channel_outpoint(channel_outpoint)
        _wait_until(
            lambda: channel_outpoint in _graph_channel_outpoints(self.fiber1)
            and channel_outpoint in _graph_channel_outpoints(self.fiber2),
            timeout=20,
            description=f"public channel {channel_outpoint} to appear in fiber1/fiber2 graph",
        )

        self.fiber1.get_client().shutdown_channel(
            {
                "channel_id": channel_id,
                "close_script": self.get_account_script(self.fiber1.account_private),
                "fee_rate": "0x3fc",
            }
        )
        self.wait_for_channel_state(
            self.fiber1.get_client(),
            fiber2_pub,
            "Closed",
            channel_id=channel_id,
            include_closed=True,
        )
        self.wait_for_channel_state(
            self.fiber2.get_client(),
            fiber1_pub,
            "Closed",
            channel_id=channel_id,
            include_closed=True,
        )
        _wait_until(
            lambda: self.node.getClient().get_live_cell(index_hex, tx_hash, False)[
                "status"
            ]
            == "unknown",
            timeout=20,
            description=f"funding cell {tx_hash}:{index_hex} to become spent",
        )

        # 2. 经 CkbRpcProxy 启动 fiber3（维护周期 10s，活跃同步目标数 2），代理先阻断 C3 的 get_live_cell。
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        fiber3 = None
        try:
            block_target = {"enabled": True}

            def live_cell_handler(params):
                if not block_target["enabled"]:
                    return None
                if not params or not isinstance(params[0], dict):
                    return None
                if str(params[0].get("tx_hash", "")).lower() == tx_hash and int(
                    params[0].get("index", "0x0"), 16
                ) == int(index_hex, 16):
                    return ("error", -32000, "injected transient CKB RPC error")
                return None

            proxy.set_method_handler("get_live_cell", live_cell_handler)
            fiber3 = self.start_new_fiber(
                self.generate_random_preimage(),
                config=self._build_sync_node_config(
                    proxy.url,
                    maintenance_interval_ms=10000,
                    active_sync_peers=2,
                ),
            )

            # 3. fiber3 连接 fiber1，待代理捕获首次 get_live_cell 错误后立即断开 fiber1（确保 C3 留在 fiber1 的待处理集合中）。
            fiber3.connect_peer(self.fiber1)
            _wait_peer_connected(fiber3, self.fiber1)
            assert proxy.wait_for_call(
                lambda c: c["action"] == "custom_error"
                and _matches_live_cell(c, tx_hash, index_hex),
                timeout=15,
            ), "proxy did not observe initial get_live_cell error from fiber1 sync"
            fiber3.get_client().disconnect_peer({"pubkey": fiber1_pub})
            _wait_peer_disconnected(fiber3, self.fiber1)

            # 4. 恢复代理正常转发，连接 fiber2 使 fiber2 必然命中 InsertedDuplicate 并完成 Stale 定案；随即在维护周期前重连 fiber1 完成 Duplicate 定案。
            block_target["enabled"] = False
            proxy.clear_method_handlers()
            proxy.clear_calls()

            fiber3.connect_peer(self.fiber2)
            _wait_peer_connected(fiber3, self.fiber2)
            assert proxy.wait_for_call(
                lambda c: c["action"] == "forwarded" and _matches_get_tx(c, tx_hash),
                timeout=15,
            ), "proxy did not observe fiber2 InsertedDuplicate get_transaction lookup"
            _wait_until(
                lambda: fiber2_pub in _graph_node_pubkeys(fiber3),
                timeout=15,
                description="fiber3 to complete active sync with fiber2",
            )

            fiber3.connect_peer(self.fiber1)
            _wait_peer_connected(fiber3, self.fiber1)
            _wait_until(
                lambda: len(
                    proxy.get_calls(
                        "get_transaction",
                        predicate=lambda c: c["action"] == "forwarded"
                        and _matches_get_tx(c, tx_hash),
                    )
                )
                >= 2,
                timeout=15,
                description="fiber1 reconnect retry to trigger second get_transaction lookup for C3",
            )
            _wait_until(
                lambda: fiber1_pub in _graph_node_pubkeys(fiber3),
                timeout=15,
                description="fiber3 to complete active sync with fiber1 after reconnect",
            )
            assert channel_outpoint not in _graph_channel_outpoints(
                fiber3
            ), "closed channel C3 should not be added to fiber3 graph_channels"

            # 5. 清零代理记录并等待一个完整存储维护周期（12s），断言不再对 C3 发起任何 CKB RPC。
            time.sleep(1.0)
            proxy.clear_calls()
            time.sleep(12.0)

            sweep_live_calls = proxy.get_calls(
                "get_live_cell",
                predicate=lambda c: _matches_live_cell(c, tx_hash, index_hex),
            )
            sweep_tx_calls = proxy.get_calls(
                "get_transaction",
                predicate=lambda c: _matches_get_tx(c, tx_hash),
            )
            assert sweep_live_calls == [], (
                f"expected 0 get_live_cell calls after both peers settled C3, "
                f"got {len(sweep_live_calls)}: {sweep_live_calls}"
            )
            assert sweep_tx_calls == [], (
                f"expected 0 get_transaction calls after both peers settled C3, "
                f"got {len(sweep_tx_calls)}: {sweep_tx_calls}"
            )
            assert fiber1_pub in _peer_pubkeys(fiber3)
            assert fiber2_pub in _peer_pubkeys(fiber3)
        finally:
            if fiber3 is not None:
                fiber3.stop()
            proxy.stop()

    # TEST-MAP: GOSSIP-PEND-04
    def test_persistent_rpc_error_keeps_announcement_pending_until_recovery(self):
        """CKB RPC 持续失败期间保持公告待处理且不误封禁，恢复后正常同步入图。

        1. fiber1 与 fiber2 建立 150 CKB 活跃公开通道 C4，并确认 fiber1 路由图已收录 C4。
        2. 经 CkbRpcProxy 启动 fiber3（维护周期 6s），代理持续拦截 C4 的 get_live_cell 返回 RPC 错误。
        3. fiber3 连接 fiber1，等待观测到至少 3 次失败重试，断言 C4 尚未入图且双端连接正常未被误封禁。
        4. 恢复代理正常转发，断言 fiber3 正常校验并将 C4 收录至 graph_channels。
        """
        # 拓扑: fiber1 --(活跃公开通道 C4)--> fiber2；fiber3 经 CkbRpcProxy 经历持续 CKB RPC 失败后恢复
        # 1. fiber1 与 fiber2 建立 150 CKB 活跃公开通道 C4，并确认 fiber1 路由图已收录 C4。
        fiber1_pub = self.fiber1.get_pubkey()
        fiber2_pub = self.fiber2.get_pubkey()
        channel_id = self.open_channel(
            self.fiber1,
            self.fiber2,
            CHANNEL_CAPACITY,
            0,
            other_config={"public": True},
        )
        channel_info = next(
            ch
            for ch in self.fiber1.get_client().list_channels(
                {"pubkey": fiber2_pub, "include_closed": True}
            )["channels"]
            if ch["channel_id"] == channel_id
        )
        channel_outpoint = channel_info["channel_outpoint"]
        tx_hash, index_hex = _parse_channel_outpoint(channel_outpoint)
        _wait_until(
            lambda: channel_outpoint in _graph_channel_outpoints(self.fiber1),
            timeout=20,
            description=f"public channel {channel_outpoint} to appear in fiber1 graph",
        )

        # 2. 经 CkbRpcProxy 启动 fiber3（维护周期 6s），代理持续拦截 C4 的 get_live_cell 返回 RPC 错误。
        proxy = CkbRpcProxy(self.node.rpcUrl)
        proxy.start()
        fiber3 = None
        try:
            block_target = {"enabled": True}

            def live_cell_handler(params):
                if not block_target["enabled"]:
                    return None
                if not params or not isinstance(params[0], dict):
                    return None
                if str(params[0].get("tx_hash", "")).lower() == tx_hash and int(
                    params[0].get("index", "0x0"), 16
                ) == int(index_hex, 16):
                    return ("error", -32000, "injected persistent CKB RPC error")
                return None

            proxy.set_method_handler("get_live_cell", live_cell_handler)
            fiber3 = self.start_new_fiber(
                self.generate_random_preimage(),
                config=self._build_sync_node_config(
                    proxy.url,
                    maintenance_interval_ms=6000,
                    active_sync_peers=1,
                ),
            )

            # 3. fiber3 连接 fiber1，等待观测到至少 3 次失败重试，断言 C4 尚未入图且双端连接正常未被误封禁。
            fiber3.connect_peer(self.fiber1)
            _wait_peer_connected(fiber3, self.fiber1)
            _wait_until(
                lambda: len(
                    proxy.get_calls(
                        "get_live_cell",
                        predicate=lambda c: c["action"] == "custom_error"
                        and _matches_live_cell(c, tx_hash, index_hex),
                    )
                )
                >= 3,
                timeout=15,
                description="at least 3 deferred get_live_cell retries for C4",
            )
            assert channel_outpoint not in _graph_channel_outpoints(
                fiber3
            ), "C4 should not be added to graph_channels while get_live_cell keeps failing"
            assert fiber1_pub in _peer_pubkeys(
                fiber3
            ) and fiber3.get_pubkey() in _peer_pubkeys(
                self.fiber1
            ), "transient CKB RPC failures must not cause peer ban or disconnect"

            # 4. 恢复代理正常转发，断言 fiber3 正常校验并将 C4 收录至 graph_channels。
            block_target["enabled"] = False
            proxy.clear_method_handlers()
            _wait_until(
                lambda: channel_outpoint in _graph_channel_outpoints(fiber3),
                timeout=20,
                description=f"fiber3 to sync valid channel {channel_outpoint} after CKB recovery",
            )
            assert fiber1_pub in _peer_pubkeys(fiber3)
            assert fiber3.get_pubkey() in _peer_pubkeys(self.fiber1)
        finally:
            if fiber3 is not None:
                fiber3.stop()
            proxy.stop()
