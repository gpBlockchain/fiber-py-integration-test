"""Black-box integration tests for stopping gossip syncing with banned channel peers.

Covers nervosnetwork/fiber#1926 (fixes nervosnetwork/fiber#1867):
- A banned peer that shares an active channel stays connected, while all its
  inbound gossip messages are dropped.
- Banning immediately stops any running passive/active sync with that channel
  peer so another healthy peer can take the freed sync slot, without disrupting
  the channel or payments.
- Reconnecting while still banned does not allow the banned channel peer to
  occupy active sync slots.
- Once the ban expires, the channel peer becomes eligible for gossip syncing
  again.
"""

import time

from framework.basic_fiber import FiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient
from framework.helper.fiber_ops import get_channel, wait_for_result
from framework.util import generate_account_privakey

CHANNEL_CAPACITY = 500 * 100000000  # 500 CKB
PAYMENT_AMOUNT = 10 * 100000000  # 10 CKB


def _rpc_client(fiber):
    return FiberRPCClient(fiber.get_client().url, try_count=1, timeout=5)


def _peer_pubkeys(client):
    return {peer["pubkey"] for peer in client.list_peers()["peers"]}


def _graph_node_pubkeys(client):
    return {node["pubkey"] for node in client.graph_nodes()["nodes"]}


def _direction_fee_in_graph(client, channel_outpoint, pubkey):
    for entry in client.graph_channels({}).get("channels", []):
        if entry.get("channel_outpoint") != channel_outpoint:
            continue
        if entry.get("node1") == pubkey:
            upd = entry.get("update_info_of_node1")
        elif entry.get("node2") == pubkey:
            upd = entry.get("update_info_of_node2")
        else:
            return None
        if upd is None:
            return None
        return int(upd.get("fee_rate", "0x0"), 16)
    return None


def _wait_mutual_peer_state(
    client_a, pubkey_a, client_b, pubkey_b, *, connected, timeout=30
):
    label = "双方互相出现在对端列表" if connected else "双方互相从对端列表移除"
    wait_for_result(
        label,
        lambda: ((pubkey_b in _peer_pubkeys(client_a)) is connected)
        and ((pubkey_a in _peer_pubkeys(client_b)) is connected),
        timeout=timeout,
    )


class TestBannedChannelPeerGossipSync(FiberTest):
    """回归验证被封禁的通道对端停止图同步、释放槽位及解封后恢复。"""

    __test__ = True
    _port_offset = 0

    def setup_method(self, method):
        # 跨方法单调递增端口偏移，规避 tentacle 0.7.8 在 Linux 下的 TIME_WAIT 端口复用冲突。
        offset = type(self)._port_offset
        type(self)._port_offset += 20
        self.fiber1_rpc_port = 8900 + offset
        self.fiber1_p2p_port = 8910 + offset
        self.fiber2_rpc_port = 8901 + offset
        self.fiber2_p2p_port = 8911 + offset
        self.extra_fiber_rpc_port = 8902 + offset
        self.extra_fiber_p2p_port = 8912 + offset
        super().setup_method(method)

    def _default_fiber_config(self, **overrides):
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        config = {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }
        config.update(overrides)
        return config

    # TEST-MAP: BGPS-01
    def test_banned_channel_peer_releases_passive_sync_slot_and_recovers(self):
        """
        1. 启动受测节点 observer（主/被动出站目标数均为 1，25s 封禁窗口）与相互隔离的 banned_peer、healthy_peer；
           observer 先出站连接 banned_peer 并开设 500 CKB 公开通道完成同步，占满唯一被动槽位。
        2. 预装种子节点到 healthy_peer 后由 observer 出站连接 healthy_peer 完成初始主动同步，再在 healthy_peer
           侧挂载探针 canary_before_ban；确认封禁前该探针不会同步到 observer，证明被动槽位正被 banned_peer 占用。
        3. banned_peer 连续发送 6 次 update_channel 触发封禁；封禁期内验证：
           observer 立即切换到 healthy_peer 并收录 canary_before_ban 与新增探针 sentinel_during_ban，
           继续丢弃 banned_peer 侧新探针 banned_during_ban，同时双方保持连接且 10 CKB 付款成功、余额守恒。
        4. 等待 25s 封禁期满后，确认 observer 自动恢复与 banned_peer 的图同步，
           先后收录封禁期间积压的 banned_during_ban 及解封后新增探针 banned_after_expiry。
        """
        # 拓扑：observer --(500 CKB public channel, outbound)--> banned_peer <-- banned_during_ban / banned_after_expiry
        #       observer --(outbound, no channel)-------------> healthy_peer <-- healthy_seed / canary_before_ban / sentinel_during_ban
        # 1. 启动 observer、banned_peer、healthy_peer，建立 observer -> banned_peer 公开通道并占满唯一被动同步槽位。
        ban_duration_s = 25
        gossip_policy_yaml = (
            "gossip_policy:\n"
            "  ban:\n"
            "    threshold: 50\n"
            f"    duration_ms: {ban_duration_s * 1000}\n"
            "  inbound_channel_update:\n"
            "    interval_ms: 60000\n"
            "    burst: 2\n"
        )
        observer = self.start_new_fiber(
            self.generate_account(1000),
            config=self._default_fiber_config(
                fiber_gossip_network_num_targeted_active_syncing_peers=1,
                fiber_gossip_network_num_targeted_outbound_passive_syncing_peers=1,
                fiber_gossip_policy=gossip_policy_yaml,
            ),
            startup_timeout=60,
        )
        banned_peer = self.start_new_fiber(
            self.generate_account(200),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        healthy_peer = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        healthy_seed = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )

        client_obs = _rpc_client(observer)
        client_banned = _rpc_client(banned_peer)
        client_healthy = _rpc_client(healthy_peer)
        obs_pubkey = client_obs.node_info()["pubkey"]
        banned_info = client_banned.node_info()
        banned_pubkey = banned_info["pubkey"]
        healthy_info = client_healthy.node_info()
        healthy_pubkey = healthy_info["pubkey"]
        healthy_seed_pubkey = _rpc_client(healthy_seed).node_info()["pubkey"]

        # 预连接 healthy_seed -> healthy_peer，使 healthy_peer 与 healthy_seed 的节点公告提前写入其 gossip store。
        _rpc_client(healthy_seed).connect_peer(
            {"address": healthy_info["addresses"][0], "save": False}
        )
        wait_for_result(
            "healthy_peer 收录初始种子节点 healthy_seed",
            lambda: healthy_seed_pubkey in _graph_node_pubkeys(client_healthy),
            timeout=30,
        )

        client_obs.connect_peer({"address": banned_info["addresses"][0], "save": False})
        _wait_mutual_peer_state(
            client_obs, obs_pubkey, client_banned, banned_pubkey, connected=True
        )
        wait_for_result(
            "observer 完成对 banned_peer 的初始主动同步",
            lambda: client_obs.node_info()["synced_to_graph"] is True
            and banned_pubkey in _graph_node_pubkeys(client_obs),
            timeout=30,
        )

        # 开设 500 CKB 公开通道（observer 单边出资，banned_peer 自动接受），使 banned_peer 拥有活跃通道。
        client_obs.open_channel(
            {
                "pubkey": banned_pubkey,
                "funding_amount": hex(CHANNEL_CAPACITY + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
                "public": True,
            }
        )
        channel_id = self.wait_for_channel_state(
            client_obs, banned_pubkey, "ChannelReady", timeout=120
        )
        self.wait_for_channel_state(
            client_banned, obs_pubkey, "ChannelReady", timeout=60, channel_id=channel_id
        )
        channel_outpoint = get_channel(observer, channel_id)["channel_outpoint"]
        assert channel_outpoint is not None
        wait_for_result(
            "双端图视图均收录公开通道及 banned_peer 初始费率",
            lambda: _direction_fee_in_graph(client_obs, channel_outpoint, banned_pubkey)
            is not None
            and _direction_fee_in_graph(client_banned, channel_outpoint, banned_pubkey)
            is not None,
            timeout=30,
        )
        # 等待至少两个 1s 维护周期，确保 banned_peer 已从 FinishedActiveSyncing 进入 PassiveFilter 占满唯一槽位。
        time.sleep(2.5)

        # 2. observer 出站连接隔离的 healthy_peer 完成主动同步，再用封禁前探针验证被动槽位尚未分配给 healthy_peer。
        client_obs.connect_peer(
            {"address": healthy_info["addresses"][0], "save": False}
        )
        _wait_mutual_peer_state(
            client_obs, obs_pubkey, client_healthy, healthy_pubkey, connected=True
        )
        wait_for_result(
            "observer 完成对 healthy_peer 的主动同步（收录 healthy_peer 与 healthy_seed）",
            lambda: healthy_pubkey in _graph_node_pubkeys(client_obs)
            and healthy_seed_pubkey in _graph_node_pubkeys(client_obs),
            timeout=30,
        )

        canary_before_ban = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        canary_before_pubkey = _rpc_client(canary_before_ban).node_info()["pubkey"]
        _rpc_client(canary_before_ban).connect_peer(
            {"address": healthy_info["addresses"][0], "save": False}
        )
        wait_for_result(
            "healthy_peer 收录封禁前探针 canary_before_ban",
            lambda: canary_before_pubkey in _graph_node_pubkeys(client_healthy),
            timeout=30,
        )
        time.sleep(3)
        assert canary_before_pubkey not in _graph_node_pubkeys(
            client_obs
        ), "封禁前 healthy_peer 不应占用被动同步槽位，canary_before_ban 不应已同步到 observer"

        # 3. banned_peer 突发发送 6 次 update_channel 触发封禁，在封禁期内验证槽位切换、消息拦截及通道付款。
        for fee in (2000, 3000, 4000, 5000, 6000, 7000):
            client_banned.update_channel(
                {
                    "channel_id": channel_id,
                    "tlc_fee_proportional_millionths": hex(fee),
                }
            )
            time.sleep(0.05)
        ban_triggered_at = time.monotonic()

        wait_for_result(
            "封禁触发后 observer 立即切换被动槽位到 healthy_peer 并收录 canary_before_ban",
            lambda: canary_before_pubkey in _graph_node_pubkeys(client_obs),
            timeout=10,
        )
        assert (
            time.monotonic() - ban_triggered_at < ban_duration_s - 3
        ), "canary_before_ban 应在封禁期内由 healthy_peer 接管后立即同步"

        sentinel_during_ban = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        sentinel_during_pubkey = _rpc_client(sentinel_during_ban).node_info()["pubkey"]
        _rpc_client(sentinel_during_ban).connect_peer(
            {"address": healthy_info["addresses"][0], "save": False}
        )
        wait_for_result(
            "healthy_peer 收录封禁期新探针 sentinel_during_ban",
            lambda: sentinel_during_pubkey in _graph_node_pubkeys(client_healthy),
            timeout=15,
        )
        wait_for_result(
            "observer 在封禁期内经 healthy_peer 被动接收 sentinel_during_ban",
            lambda: sentinel_during_pubkey in _graph_node_pubkeys(client_obs),
            timeout=10,
        )

        banned_during_ban = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        banned_during_pubkey = _rpc_client(banned_during_ban).node_info()["pubkey"]
        _rpc_client(banned_during_ban).connect_peer(
            {"address": banned_info["addresses"][0], "save": False}
        )
        wait_for_result(
            "banned_peer 收录封禁期探针 banned_during_ban",
            lambda: banned_during_pubkey in _graph_node_pubkeys(client_banned),
            timeout=15,
        )
        time.sleep(2)
        assert (
            time.monotonic() - ban_triggered_at < ban_duration_s - 1
        ), "封禁期断言前已超时出窗，需调整封禁窗口"
        assert banned_during_pubkey not in _graph_node_pubkeys(
            client_obs
        ), "封禁期内 observer 必须继续丢弃 banned_peer 的 gossip 消息"

        # 双端核对连接、通道状态及 10 CKB 实付余额守恒。
        assert banned_pubkey in _peer_pubkeys(client_obs)
        assert obs_pubkey in _peer_pubkeys(client_banned)
        obs_ch_before = get_channel(observer, channel_id)
        banned_ch_before = get_channel(banned_peer, channel_id)
        assert obs_ch_before["state"]["state_name"] == "ChannelReady"
        assert banned_ch_before["state"]["state_name"] == "ChannelReady"
        assert obs_ch_before["enabled"] is True
        assert banned_ch_before["enabled"] is True
        obs_local_before = int(obs_ch_before["local_balance"], 16)
        banned_local_before = int(banned_ch_before["local_balance"], 16)

        payment = client_obs.send_payment(
            {
                "target_pubkey": banned_pubkey,
                "amount": hex(PAYMENT_AMOUNT),
                "keysend": True,
                "max_fee_rate": hex(1000000000000000),
            }
        )
        self.wait_payment_state(
            observer, payment["payment_hash"], "Success", timeout=30
        )
        for node in (observer, banned_peer):
            self.wait_channel_tlcs_settled(node, channel_id)
        obs_ch_after = get_channel(observer, channel_id)
        banned_ch_after = get_channel(banned_peer, channel_id)
        assert (
            int(obs_ch_after["local_balance"], 16) == obs_local_before - PAYMENT_AMOUNT
        )
        assert (
            int(banned_ch_after["local_balance"], 16)
            == banned_local_before + PAYMENT_AMOUNT
        )
        assert obs_ch_after["pending_tlcs"] == []
        assert banned_ch_after["pending_tlcs"] == []

        # 4. 等待封禁期满，确认 observer 自动恢复与 banned_peer 的图同步并收录积压及新增探针。
        remaining_ban = (ban_triggered_at + ban_duration_s + 2) - time.monotonic()
        if remaining_ban > 0:
            time.sleep(remaining_ban)

        wait_for_result(
            "解封后 observer 恢复与 banned_peer 同步并补齐 banned_during_ban",
            lambda: banned_during_pubkey in _graph_node_pubkeys(client_obs),
            timeout=20,
        )

        banned_after_expiry = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        banned_after_pubkey = _rpc_client(banned_after_expiry).node_info()["pubkey"]
        _rpc_client(banned_after_expiry).connect_peer(
            {"address": banned_info["addresses"][0], "save": False}
        )
        wait_for_result(
            "banned_peer 收录解封后新探针 banned_after_expiry",
            lambda: banned_after_pubkey in _graph_node_pubkeys(client_banned),
            timeout=15,
        )
        wait_for_result(
            "observer 解封后持续接收来自 banned_peer 的新探针 banned_after_expiry",
            lambda: banned_after_pubkey in _graph_node_pubkeys(client_obs),
            timeout=20,
        )

    # TEST-MAP: BGPS-02
    def test_banned_channel_peer_excluded_from_active_sync_on_reconnect(self):
        """
        1. 启动受测节点 observer（主动同步目标数 1、出站被动目标数 0，35s 封禁窗口）、banned_peer
           与预装探针 healthy_canary 的隔离节点 healthy_peer；banned_peer 连入 observer 并开设 500 CKB 公开通道。
        2. banned_peer 突发发送 6 次 update_channel 触发封禁，确认双端保持连接且末次费率被拦截。
        3. 在封禁期内为 banned_peer 挂载探针 banned_canary，随后 observer 断开并重新连接 banned_peer，
           等待 3 个维护周期以验证被封禁通道对端不会占用唯一主动同步槽位。
        4. observer 出站连接 healthy_peer，确认在封禁期内立即完成对 healthy_peer 的主动同步并收录
           healthy_canary，同时继续屏蔽 banned_canary 且既有通道保持 ChannelReady。
        5. 断开 healthy_peer 释放主动同步名额并等待 35s 封禁期满，确认 observer 重新选择 banned_peer
           完成主动同步并收录 banned_canary。
        """
        # 拓扑：banned_peer --(500 CKB public channel)--> observer --(outbound)--> healthy_peer <-- healthy_canary
        #       banned_peer <-- banned_canary
        # 1. 启动全部参与节点并预装 healthy_canary，由 banned_peer 连入 observer 并开设 500 CKB 公开通道。
        ban_duration_s = 35
        gossip_policy_yaml = (
            "gossip_policy:\n"
            "  ban:\n"
            "    threshold: 50\n"
            f"    duration_ms: {ban_duration_s * 1000}\n"
            "  inbound_channel_update:\n"
            "    interval_ms: 60000\n"
            "    burst: 2\n"
        )
        observer = self.start_new_fiber(
            self.generate_account(1000),
            config=self._default_fiber_config(
                fiber_gossip_network_num_targeted_active_syncing_peers=1,
                fiber_gossip_network_num_targeted_outbound_passive_syncing_peers=0,
                fiber_gossip_policy=gossip_policy_yaml,
            ),
            startup_timeout=60,
        )
        banned_peer = self.start_new_fiber(
            self.generate_account(200),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        healthy_peer = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        healthy_canary = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )
        banned_canary = self.start_new_fiber(
            generate_account_privakey(),
            config=self._default_fiber_config(),
            startup_timeout=60,
        )

        client_obs = _rpc_client(observer)
        client_banned = _rpc_client(banned_peer)
        client_healthy = _rpc_client(healthy_peer)
        obs_info = client_obs.node_info()
        obs_pubkey = obs_info["pubkey"]
        banned_info = client_banned.node_info()
        banned_pubkey = banned_info["pubkey"]
        healthy_info = client_healthy.node_info()
        healthy_pubkey = healthy_info["pubkey"]
        healthy_canary_pubkey = _rpc_client(healthy_canary).node_info()["pubkey"]
        banned_canary_pubkey = _rpc_client(banned_canary).node_info()["pubkey"]

        # 预装 healthy_canary 到 healthy_peer（全程与 observer、banned_peer 隔离）。
        _rpc_client(healthy_canary).connect_peer(
            {"address": healthy_info["addresses"][0], "save": False}
        )
        wait_for_result(
            "healthy_peer 收录隔离探针 healthy_canary",
            lambda: healthy_canary_pubkey in _graph_node_pubkeys(client_healthy),
            timeout=30,
        )

        # banned_peer 主动拨号连入 observer，建立双向被动订阅后由 observer 开设 500 CKB 公开通道。
        client_banned.connect_peer({"address": obs_info["addresses"][0], "save": False})
        _wait_mutual_peer_state(
            client_obs, obs_pubkey, client_banned, banned_pubkey, connected=True
        )
        wait_for_result(
            "observer 完成初始同步并收录 banned_peer",
            lambda: client_obs.node_info()["synced_to_graph"] is True
            and banned_pubkey in _graph_node_pubkeys(client_obs),
            timeout=30,
        )

        client_obs.open_channel(
            {
                "pubkey": banned_pubkey,
                "funding_amount": hex(CHANNEL_CAPACITY + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(1000),
                "public": True,
            }
        )
        channel_id = self.wait_for_channel_state(
            client_obs, banned_pubkey, "ChannelReady", timeout=120
        )
        self.wait_for_channel_state(
            client_banned, obs_pubkey, "ChannelReady", timeout=60, channel_id=channel_id
        )
        channel_outpoint = get_channel(observer, channel_id)["channel_outpoint"]
        assert channel_outpoint is not None
        wait_for_result(
            "observer 图视图收录公开通道及 banned_peer 初始费率",
            lambda: _direction_fee_in_graph(client_obs, channel_outpoint, banned_pubkey)
            is not None,
            timeout=30,
        )

        # 2. banned_peer 连续发送 6 次 update_channel 触发封禁，验证通道对端不被断开且超限费率被拦截。
        for fee in (2000, 3000, 4000, 5000, 6000, 7000):
            client_banned.update_channel(
                {
                    "channel_id": channel_id,
                    "tlc_fee_proportional_millionths": hex(fee),
                }
            )
            time.sleep(0.05)
        ban_triggered_at = time.monotonic()
        time.sleep(2)

        assert banned_pubkey in _peer_pubkeys(client_obs)
        assert obs_pubkey in _peer_pubkeys(client_banned)
        obs_fee_after_burst = _direction_fee_in_graph(
            client_obs, channel_outpoint, banned_pubkey
        )
        assert (
            obs_fee_after_burst is not None and obs_fee_after_burst < 7000
        ), f"banned_peer 突发更新应已触发限流封禁，但 observer 仍吸收了费率 {obs_fee_after_burst}"

        # 3. 封禁期内挂载 banned_canary 到 banned_peer，并让 observer 断连再重连 banned_peer。
        _rpc_client(banned_canary).connect_peer(
            {"address": banned_info["addresses"][0], "save": False}
        )
        wait_for_result(
            "banned_peer 收录隔离探针 banned_canary",
            lambda: banned_canary_pubkey in _graph_node_pubkeys(client_banned),
            timeout=15,
        )
        assert banned_canary_pubkey not in _graph_node_pubkeys(client_obs)

        client_obs.disconnect_peer({"pubkey": banned_pubkey})
        _wait_mutual_peer_state(
            client_obs, obs_pubkey, client_banned, banned_pubkey, connected=False
        )
        client_obs.connect_peer({"address": banned_info["addresses"][0], "save": False})
        _wait_mutual_peer_state(
            client_obs, obs_pubkey, client_banned, banned_pubkey, connected=True
        )
        # 经过 3 个 1s 维护周期：修复前 banned_peer 会在此处抢占唯一主动同步槽位并陷入 400s 超时循环。
        time.sleep(3)

        # 4. 接入 healthy_peer，验证 observer 未被 banned_peer 堵死并在封禁期内立即同步 healthy_canary。
        client_obs.connect_peer(
            {"address": healthy_info["addresses"][0], "save": False}
        )
        _wait_mutual_peer_state(
            client_obs, obs_pubkey, client_healthy, healthy_pubkey, connected=True
        )
        wait_for_result(
            "封禁期内 observer 跳过已封禁通道对端并从 healthy_peer 主动同步 healthy_canary",
            lambda: healthy_pubkey in _graph_node_pubkeys(client_obs)
            and healthy_canary_pubkey in _graph_node_pubkeys(client_obs),
            timeout=12,
        )
        assert (
            time.monotonic() - ban_triggered_at < ban_duration_s - 2
        ), "healthy_canary 必须在封禁期内完成同步"
        assert banned_canary_pubkey not in _graph_node_pubkeys(
            client_obs
        ), "封禁期内 banned_canary 不得进入 observer 图视图"
        assert (
            get_channel(observer, channel_id)["state"]["state_name"] == "ChannelReady"
        )
        assert (
            get_channel(banned_peer, channel_id)["state"]["state_name"]
            == "ChannelReady"
        )

        # 5. 断开 healthy_peer 释放唯一主动同步槽位，等待封禁期满后确认 observer 重新向 banned_peer 主动同步。
        client_obs.disconnect_peer({"pubkey": healthy_pubkey})
        _wait_mutual_peer_state(
            client_obs, obs_pubkey, client_healthy, healthy_pubkey, connected=False
        )
        remaining_ban = (ban_triggered_at + ban_duration_s + 2) - time.monotonic()
        if remaining_ban > 0:
            time.sleep(remaining_ban)

        wait_for_result(
            "解封后 observer 重新选择 banned_peer 主动同步并收录 banned_canary",
            lambda: banned_canary_pubkey in _graph_node_pubkeys(client_obs),
            timeout=20,
        )
