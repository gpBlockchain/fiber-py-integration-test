"""Integration tests for fiber PR #1263.

PR #1263 — *Add gossip ban and rate limit policy*.

Background
----------
Adds ``FiberConfig.gossip_policy`` (``GossipPolicyConfig``) wiring an inbound
gossip rate-limiter + ban tracker into the fiber network actor:

* ``ban``: peers accumulate ``score`` on each ``GossipViolation``; once
  ``score >= threshold`` the peer is disconnected and rejected for the next
  ``duration_ms``. Peers with at least one active channel are NOT
  disconnected (only scored).
* ``inbound_channel_update``: token-bucket rate-limiter keyed by
  ``(peer, outpoint, direction)`` for ChannelUpdate gossip messages. After
  ``burst`` updates in ``interval_ms`` the limiter rejects further updates
  from that key.
* ``outbound_global`` / ``outbound_peer``: token-bucket rate-limit outbound
  gossip bytes; overflow goes to ``outbound_delay_queue_capacity``.
* Deferred ChannelAnnouncement: announcements whose funding tx is not yet
  visible locally are buffered rather than treated as invalid gossip
  (no ban).

The ``gossip_policy:`` block is loadable from the config file only — it is
not exposed via CLI flags or env vars. The dev_config_3 template the
framework renders does not include it; tests below inject it by patching
the rendered ``config.yml`` between ``prepare()`` and ``start()``.

What is observable from Python integration tests
------------------------------------------------
The Python layer can directly drive:
* ``open_channel`` / ``update_channel`` (broadcasts a ChannelUpdate).
* ``graph_channels`` on a peer (shows the latest accepted ChannelUpdate for
  each direction).

Hence we test:
1. Default ``gossip_policy`` doesn't break boot.
2. Custom ``gossip_policy`` block under ``fiber:`` is accepted by the parser.
3. Inbound ChannelUpdate rate-limit: with a very small ``burst`` override,
   spamming ``update_channel`` from one peer causes the receiver's graph to
   stop reflecting later fee rates.

Behaviors that require injecting invalid gossip (ban tracker scoring,
disconnect on threshold, deferred-announcement path) need internal hooks
not exposed via JSON-RPC, so they are not covered here.
"""

from pathlib import Path
import re
import secrets
import socket
import time

from framework.basic_fiber import FiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient, FiberRPCTransportError
from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import wait_for_result
from framework.test_fiber import FiberConfigPath
from framework.util import create_config_file

CKB = 100_000_000
CHANNEL_CAPACITY = 500 * CKB  # 500 CKB
PAYMENT_AMOUNT = 10 * CKB
PUBLIC_CHANNEL_OTHER = {"public": True}
MAX_NODE_ANNOUNCEMENT_BYTES = 4 * 1024
DEFAULT_MAX_OUTBOUND_GOSSIP_FRAME_BYTES = 64 * 1024
GET_BROADCAST_MESSAGES_RESULT_EMPTY_BYTES = 28
BULK_NODE_ANNOUNCEMENT_BYTES = 3891
OVERSIZED_NODE_ANNOUNCEMENT_BYTES = 4200
LOW_BURST_BYTES = 8192
LOW_RATE_BYTES_PER_SEC = 1024
TINY_BURST_BYTES = 2048
OBSERVE_ABSENCE_SECONDS = 10
BAN_PROBE_OBSERVE_SECONDS = 5
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
DEFAULT_P2P_MULTIHASH_BYTES = 34


def _varint_len(value):
    """Return unsigned LEB128 varint byte length for multiaddr framing."""
    assert value >= 0, value
    length = 1
    while value >= 0x80:
        value >>= 7
        length += 1
    return length


def _base58_decode_bytes_len(encoded):
    """Decode a Base58 string to its exact raw byte length (e.g. Qm... -> 34 B)."""
    num = 0
    for ch in encoded:
        idx = BASE58_ALPHABET.find(ch)
        if idx < 0:
            raise ValueError(f"invalid base58 character {ch!r} in {encoded!r}")
        num = num * 58 + idx
    leading_zeros = len(encoded) - len(encoded.lstrip("1"))
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num > 0 else b""
    return leading_zeros + len(raw)


def _multiaddr_binary_len(addr, *, default_p2p_bytes=DEFAULT_P2P_MULTIHASH_BYTES):
    """Compute tentacle Multiaddr::to_vec() byte length, including normalized /p2p."""
    parts = [p for p in addr.split("/") if p]
    idx = 0
    total = 0
    has_p2p = False
    while idx < len(parts):
        proto = parts[idx]
        if proto == "ip4":
            total += _varint_len(4) + 4
            idx += 2
        elif proto == "tcp":
            total += _varint_len(6) + 2
            idx += 2
        elif proto == "dns4":
            host_bytes = len(parts[idx + 1].encode("utf-8"))
            total += _varint_len(54) + _varint_len(host_bytes) + host_bytes
            idx += 2
        elif proto == "p2p":
            peer_bytes = _base58_decode_bytes_len(parts[idx + 1])
            total += _varint_len(421) + _varint_len(peer_bytes) + peer_bytes
            has_p2p = True
            idx += 2
        elif proto == "ws":
            total += _varint_len(477)
            idx += 1
        else:
            raise ValueError(f"unsupported multiaddr protocol {proto!r} in {addr!r}")
    if not has_p2p:
        total += _varint_len(421) + _varint_len(default_p2p_bytes) + default_p2p_bytes
    return total


def _udt_cfg_infos_molecule_len(udt_cfg_infos):
    """Compute Molecule encoded byte length of UdtCfgInfos."""
    total = 4 + 4 * len(udt_cfg_infos)
    for item in udt_cfg_infos:
        name_len = 4 + len(item["name"].encode("utf-8"))
        script_args_len = len(item["script"]["args"].encode("utf-8"))
        script_len = 4 + 3 * 4 + 32 + 1 + 4 + script_args_len
        auto_accept_len = 16 if item.get("auto_accept_amount") is not None else 0
        deps = item.get("cell_deps") or []
        deps_len = 4 + 4 * len(deps)
        for dep in deps:
            if dep.get("type_id") is not None:
                type_args = bytes.fromhex(dep["type_id"]["args"][2:])
                deps_len += 4 + (53 + len(type_args))
            else:
                # UdtDep union tag (4) + UdtCellDep table (4 + 8 + 36 + 1 = 49)
                deps_len += 4 + 49
        total += (4 + 4 * 4) + name_len + script_len + auto_accept_len + deps_len
    return total


def _broadcast_node_announcement_encoded_len(
    version, addresses, udt_cfg_infos, *, features_byte_len=1
):
    """Compute outer BroadcastMessage::NodeAnnouncement Molecule byte length."""
    outer_union_tag = 4
    table_header = 4 + 10 * 4
    fixed_fields = 64 + 8 + 33 + 32 + 32 + 8
    features_field = 4 + features_byte_len
    version_field = 4 + len(version.encode("utf-8"))
    address_field = (
        4
        + 4 * len(addresses)
        + sum(4 + _multiaddr_binary_len(addr) for addr in addresses)
    )
    udt_field = _udt_cfg_infos_molecule_len(udt_cfg_infos)
    return (
        outer_union_tag
        + table_header
        + fixed_fields
        + features_field
        + version_field
        + address_field
        + udt_field
    )


def _build_announced_addrs_for_target_len(
    target_bytes,
    version,
    base_addresses,
    udt_cfg_infos,
    *,
    prefix="n",
    features_byte_len=1,
):
    """Build /dns4 announced_addrs so outer BroadcastMessage::NodeAnnouncement equals target_bytes."""
    announced = []
    idx = 0

    def _current_len():
        return _broadcast_node_announcement_encoded_len(
            version,
            [*base_addresses, *announced],
            udt_cfg_infos,
            features_byte_len=features_byte_len,
        )

    def _dns4_addr(tag, host_len):
        # 严格保持单字节 varint（host_len < 128）且每个 DNS 标签 <= 60 字符（符合 RFC 1035 63 字节上限）。
        assert 10 <= host_len <= 120, host_len
        head = f"{prefix}{tag:02d}-"
        tail = ".ex"
        pad_len = host_len - len(head) - len(tail)
        assert pad_len >= 1, (head, tail, host_len)
        if len(head) + pad_len <= 60:
            host = f"{head}{'a' * pad_len}{tail}"
        else:
            first_pad = 58 - len(head)
            second_pad = pad_len - first_pad - 1
            assert first_pad >= 1 and 1 <= second_pad <= 60, (first_pad, second_pad)
            host = f"{head}{'a' * first_pad}.{'b' * second_pad}{tail}"
        assert len(host) == host_len, (host, host_len)
        assert all(1 <= len(label) <= 63 for label in host.split(".")), host
        return f"/dns4/{host}/tcp/8228"

    while target_bytes - _current_len() > 170:
        announced.append(_dns4_addr(idx, 100))
        idx += 1

    rem = target_bytes - _current_len()
    if rem < 60:
        assert announced, f"target_bytes too small: {target_bytes}"
        announced.pop()
        rem = target_bytes - _current_len()
        # 拆为两条短主机名（entry_cost = 50 + host_len）
        announced.append(_dns4_addr(idx, 50))
        idx += 1
        rem = target_bytes - _current_len()

    last_host_len = rem - 50
    announced.append(_dns4_addr(idx, last_host_len))
    actual = _current_len()
    assert actual == target_bytes, (actual, target_bytes)
    return announced


def _inject_gossip_policy_block(config_path, gossip_policy_yaml):
    """Insert (or replace) a ``gossip_policy:`` block immediately under the
    top-level ``fiber:`` key in the rendered ``config.yml``.

    ``gossip_policy_yaml`` is the raw multi-line YAML to splice in, already
    indented with two leading spaces on each non-empty line, e.g.::

        '  gossip_policy:\\n    inbound_channel_update:\\n      burst: 2\\n      interval_ms: 60000\\n'
    """
    with open(config_path) as f:
        content = f.read()

    # Drop any existing gossip_policy block we may have previously injected,
    # using a simple block-strip: from "  gossip_policy:" up to (but not
    # including) the next line whose indentation is 0–1 spaces (i.e. the
    # next top-level key or blank line that breaks indentation).
    content = re.sub(
        r"(?ms)^  gossip_policy:\n(?:    .*\n|      .*\n|        .*\n|\s*\n)+",
        "",
        content,
    )

    if not content.startswith("fiber:\n"):
        raise AssertionError(
            f"unexpected config.yml shape, doesn't start with 'fiber:': {content[:80]!r}"
        )

    content = content.replace("fiber:\n", "fiber:\n" + gossip_policy_yaml, 1)
    with open(config_path, "w") as f:
        f.write(content)


def _restart_fiber_with_gossip_policy(fiber, gossip_policy_yaml, fnn_log_level):
    fiber.stop()
    _inject_gossip_policy_block(fiber.fiber_config_path, gossip_policy_yaml)
    fiber.start(fnn_log_level=fnn_log_level)


def _channel_for_peer(fiber, peer_pubkey):
    channels = fiber.get_client().list_channels({"pubkey": peer_pubkey})["channels"]
    assert channels, f"no channel with peer {peer_pubkey}"
    return channels[0]


def _graph_channel(fiber, channel_outpoint):
    """Find a graph_channels entry by channel_outpoint. Returns None if
    not yet visible in this node's graph."""
    resp = fiber.get_client().graph_channels({})
    for ch in resp.get("channels", []):
        if ch.get("channel_outpoint") == channel_outpoint:
            return ch
    return None


def _wait_graph_channel(fiber, channel_outpoint, timeout=30):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = _graph_channel(fiber, channel_outpoint)
        if last is not None:
            return last
        time.sleep(1)
    raise AssertionError(
        f"channel {channel_outpoint} not found in {fiber.fiber_config_path}'s graph in {timeout}s"
    )


class TestGossipPolicy(FiberTest):
    __test__ = True
    # 同一 pytest 进程内串行或换序执行时，使用仓库未占用的 14000-16999 端口段
    # （低于 Linux 临时端口下限 32768），每条方法预留 100 个独立端口（满足批量播种及重启换口需求），
    # 避免 tentacle 0.7.8（默认关闭 SO_REUSEADDR）在跨方法连跑、换序或同节点重启时复用端口触发 TIME_WAIT（AddrInUse）。
    _port_offset = 0

    def setup_method(self, method):
        offset = type(self)._port_offset
        assert (
            offset + 100 <= 1500
        ), f"TestGossipPolicy port range 14000-16999 exhausted: offset={offset}"
        type(self)._port_offset = offset + 100
        self.fiber1_rpc_port = 14000 + offset
        self.fiber1_p2p_port = 15500 + offset
        self.fiber2_rpc_port = 14001 + offset
        self.fiber2_p2p_port = 15501 + offset
        self.extra_fiber_rpc_port = 14002 + offset
        self.extra_fiber_p2p_port = 15502 + offset
        self._restart_p2p_port_cursor = self.extra_fiber_p2p_port + 97
        super().setup_method(method)

    def _alloc_restart_p2p_port(self):
        """从本方法预留的 P2P 端口段尾部倒序分配新监听端口，彻底避开重启时的 TIME_WAIT。"""
        next_start_port = self.extra_fiber_p2p_port + len(self.new_fibers)
        assert self._restart_p2p_port_cursor >= next_start_port, (
            f"method P2P port slice exhausted: cursor={self._restart_p2p_port_cursor}, "
            f"next_start_port={next_start_port}"
        )
        port = self._restart_p2p_port_cursor
        self._restart_p2p_port_cursor -= 1
        return port

    def _wait_tcp_port_bindable(self, port, timeout=75):
        """等待 TCP 端口在关闭 SO_REUSEADDR 下可重新绑定（与 tentacle 0.7.8 行为一致）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                try:
                    sock.bind(("127.0.0.1", int(port)))
                    return
                except OSError:
                    time.sleep(0.5)
        raise TimeoutError(
            f"TCP port {port} stayed unbindable (TIME_WAIT) for {timeout}s"
        )

    def _random_private_key(self):
        """生成无需链上 CKB 资金的随机私钥，用于仅发 NodeAnnouncement 或同步的临时节点。"""
        return "0x" + secrets.token_hex(32)

    def _wait_node_info_ready(self, client, label, timeout=30):
        """等待节点 JSON-RPC 就绪；容忍端口刚打开瞬间的短暂传输层连接错误。"""

        def _try_node_info():
            try:
                return client.node_info()
            except FiberRPCTransportError:
                return None

        return wait_for_result(label, _try_node_info, timeout=timeout)

    def _start_gossip_fiber(
        self,
        account_private,
        config,
        *,
        fiber_version=FiberConfigPath.CURRENT_DEV,
        fnn_log_level="info",
        env=None,
    ):
        saved_log_level = self.fnn_log_level
        self.fnn_log_level = fnn_log_level
        try:
            fiber = self.start_new_fiber(
                account_private,
                dict(config),
                fiber_version=fiber_version,
                env=env,
            )
        finally:
            self.fnn_log_level = saved_log_level
        client = FiberRPCClient(fiber.get_client().url, try_count=1, timeout=15)
        self._wait_node_info_ready(client, "节点启动后 node_info 就绪", timeout=30)
        return fiber, client

    def _rerender_and_restart_fiber(
        self, fiber, update_config, *, fnn_log_level="info"
    ):
        """通过 Jinja2 模板重新渲染 config.yml 并切换新 P2P 监听端口重启，保留原有密钥与存储目录。"""
        fiber.stop()
        merged = dict(fiber.fiber_config)
        for key, value in update_config.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        if "fiber_listening_addr" not in update_config:
            new_p2p_port = self._alloc_restart_p2p_port()
            merged["fiber_listening_addr"] = f"/ip4/127.0.0.1/tcp/{new_p2p_port}"
        fiber.fiber_config = merged
        create_config_file(
            fiber.fiber_config,
            fiber.fiber_config_enum.fiber_config_path,
            fiber.fiber_config_path,
        )
        fiber.start(fnn_log_level=fnn_log_level)
        client = FiberRPCClient(fiber.get_client().url, try_count=1, timeout=15)
        self._wait_node_info_ready(client, "节点重启后 node_info 就绪", timeout=30)
        return client

    def _fetch_all_graph_nodes(self, client):
        nodes = {}
        after = None
        while True:
            params = {"limit": "0x1f4"}
            if after is not None:
                params["after"] = after
            resp = client.graph_nodes(params)
            batch = resp.get("nodes", [])
            for node in batch:
                nodes[node["pubkey"]] = node
            last_cursor = resp.get("last_cursor")
            if len(batch) < 500 or not last_cursor or last_cursor == after:
                break
            after = last_cursor
        return nodes

    def _read_clean_log_since(self, fiber, offset):
        log_path = Path(fiber.tmp_path) / "node.log"
        with log_path.open("rb") as log_file:
            log_file.seek(offset)
            raw = log_file.read().decode(errors="replace")
        return ANSI_ESCAPE_RE.sub("", raw)

    def _peer_listen_addr(self, fiber, client):
        """获取节点可拨号地址；当关闭自公告导致 node_info.addresses 为空时使用其监听地址。"""
        addresses = client.node_info().get("addresses") or []
        if addresses:
            return addresses[0]
        return fiber.fiber_config["fiber_listening_addr"]

    def _connect_to_peer(self, src_client, dst_fiber, dst_client):
        """支持向 announce_listening_addr=False 的节点发起连接。"""
        src_client.connect_peer(
            {"address": self._peer_listen_addr(dst_fiber, dst_client)}
        )

    def _wait_local_announcement_stored(self, client, pubkey, label, timeout=15):
        """等待源节点自身 NodeAnnouncement 落入底层 gossip_store（graph_nodes 直接读取 store.get_broadcast_messages）。"""
        wait_for_result(
            f"{label} 本地 NodeAnnouncement 已落盘至 gossip_store",
            lambda: pubkey in self._fetch_all_graph_nodes(client),
            timeout=timeout,
        )

    def _seed_large_announcements(
        self,
        seed_fiber,
        seed_client,
        *,
        count,
        target_bytes,
        version,
        base_addresses,
        batch_size=6,
    ):
        """分批启动临时节点并让 seed 主动拉取其合法大公告，确认入库后即停止源节点。"""
        seeder_env = {
            "FIBER_MIN_OUTBOUND_PEERS": "0",
            "FIBER_ANNOUNCE_NODE_INTERVAL_SECONDS": "1",
        }
        seeded_pubkeys = []
        created = 0
        batch_idx = 0
        while created < count:
            step = min(batch_size, count - created)
            batch_fibers = []
            batch_pubkeys = []
            for j in range(step):
                addrs = _build_announced_addrs_for_target_len(
                    target_bytes,
                    version,
                    base_addresses,
                    [],
                    prefix=f"b{batch_idx}n{j}",
                )
                seeder_cfg = {
                    "ckb_rpc_url": self.node.rpcUrl,
                    "fiber_announce_listening_addr": True,
                    "fiber_announced_addrs": addrs,
                    "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                    "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                }
                seeder, seeder_client = self._start_gossip_fiber(
                    self._random_private_key(),
                    seeder_cfg,
                    fiber_version=FiberConfigPath.CURRENT_DEV,
                    fnn_log_level="info",
                    env=seeder_env,
                )
                seeder_info = seeder_client.node_info()
                assert (
                    _broadcast_node_announcement_encoded_len(
                        seeder_info["version"],
                        seeder_info["addresses"],
                        seeder_info["udt_cfg_infos"],
                    )
                    == target_bytes
                )
                batch_fibers.append((seeder, seeder_client, seeder_info["pubkey"]))
                batch_pubkeys.append(seeder_info["pubkey"])

            for j, (seeder, seeder_client, seeder_pubkey) in enumerate(batch_fibers):
                self._wait_local_announcement_stored(
                    seeder_client, seeder_pubkey, f"batch{batch_idx}-seeder{j}"
                )
                self._connect_to_peer(seeder_client, seed_fiber, seed_client)

            wait_for_result(
                f"seed 收录第 {batch_idx + 1} 批 {step} 条 {target_bytes} B 公告",
                lambda expected=set(batch_pubkeys): expected.issubset(
                    self._fetch_all_graph_nodes(seed_client).keys()
                ),
                timeout=60,
            )
            for seeder, _, _ in batch_fibers:
                seeder.stop()
            wait_for_result(
                f"seed 清空第 {batch_idx + 1} 批源节点会话",
                lambda: seed_client.list_peers()["peers"] == [],
                timeout=30,
            )
            seeded_pubkeys.extend(batch_pubkeys)
            created += step
            batch_idx += 1
        return seeded_pubkeys

    # ------------------------------------------------------------------
    # 1. Default gossip_policy (no override) — the new field must be
    #    optional, so an existing-template config should still boot.
    # ------------------------------------------------------------------
    def test_node_boots_with_default_gossip_policy(self):
        # setup_method already brought up fiber1 + fiber2 with the
        # dev_config_3 template, which doesn't set gossip_policy. If the
        # binary requires the field, both startups would have failed and
        # this assertion line wouldn't be reached.
        info1 = self.fiber1.get_client().node_info()
        info2 = self.fiber2.get_client().node_info()
        assert info1["pubkey"], "fiber1 node_info missing pubkey"
        assert info2["pubkey"], "fiber2 node_info missing pubkey"

    # ------------------------------------------------------------------
    # 2. Custom gossip_policy block under fiber: — the parser must accept
    #    the new keys.
    # ------------------------------------------------------------------
    def test_node_boots_with_custom_gossip_policy(self):
        custom = (
            "gossip_policy:\n"
            "  ban:\n"
            "    threshold: 50\n"
            "    duration_ms: 1000\n"
            "  inbound_channel_update:\n"
            "    interval_ms: 1000\n"
            "    burst: 3\n"
            "  outbound_global:\n"
            "    rate_bytes_per_sec: 1024000\n"
            "    burst_bytes: 2048000\n"
            "  outbound_peer:\n"
            "    rate_bytes_per_sec: 51200\n"
            "    burst_bytes: 102400\n"
            "  outbound_delay_queue_capacity: 1024\n"
        )
        self._rerender_and_restart_fiber(
            self.fiber1,
            {"fiber_gossip_policy": custom},
            fnn_log_level=self.fnn_log_level,
        )
        info = self.fiber1.get_client().node_info()
        assert info["pubkey"], "fiber1 node_info missing pubkey after restart"

    # ------------------------------------------------------------------
    # 3. Inbound ChannelUpdate rate-limit: with burst=2 / interval_ms=60s
    #    on fiber2, send 8 update_channel calls from fiber1 with
    #    increasing fee rates. The 8th value must NOT propagate to fiber2.
    # ------------------------------------------------------------------
    def test_channel_update_throttled_when_burst_exceeded(self):
        # Restart fiber2 with a tight inbound ChannelUpdate limit so we
        # can observe drops. burst=2 means only 2 updates per 60s per
        # (peer, outpoint, direction) tuple are accepted before drops kick
        # in.
        gossip_yaml = (
            "gossip_policy:\n"
            "  inbound_channel_update:\n"
            "    interval_ms: 60000\n"
            "    burst: 2\n"
        )
        self._rerender_and_restart_fiber(
            self.fiber2,
            {"fiber_gossip_policy": gossip_yaml},
            fnn_log_level=self.fnn_log_level,
        )
        self.fiber1.connect_peer(self.fiber2)

        # Open a *public* channel — only public channels broadcast
        # ChannelUpdate via gossip (private ones don't trigger inbound
        # gossip on the peer).
        self.open_channel(
            self.fiber1,
            self.fiber2,
            CHANNEL_CAPACITY,
            0,
            fiber1_fee=1000,
            fiber2_fee=1000,
        )

        channel = _channel_for_peer(self.fiber1, self.fiber2.get_pubkey())
        channel_id = channel["channel_id"]
        # Wait until both nodes see the channel in their graph (post
        # ChannelAnnouncement + initial ChannelUpdates).
        # The graph_channels entry's channel_outpoint identifies the channel
        # but we don't have the funding tx hash in list_channels response;
        # fall back to picking the unique channel in graph.

        # First: poll fiber2 until it has at least one channel in its graph
        # (which means the burst-limited initial updates went through).
        deadline = time.time() + 30
        graph_entry = None
        while time.time() < deadline:
            chans = self.fiber2.get_client().graph_channels({}).get("channels", [])
            if chans:
                graph_entry = chans[0]
                break
            time.sleep(1)
        assert graph_entry is not None, (
            "fiber2's graph never saw the new channel — the initial "
            "ChannelAnnouncement + ChannelUpdate didn't propagate at all"
        )

        # Now spam 8 update_channel calls from fiber1 with strictly
        # increasing fee rates. Each call causes fiber1 to broadcast a new
        # ChannelUpdate. After fiber2 has accepted `burst` of them within
        # `interval_ms`, subsequent ones must be dropped.
        sent_fees = [2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000]
        for fee in sent_fees:
            self.fiber1.get_client().update_channel(
                {
                    "channel_id": channel_id,
                    "tlc_fee_proportional_millionths": hex(fee),
                }
            )
            # No sleep between calls — we want them within one burst window.

        fiber1_pubkey = self.fiber1.get_pubkey()
        outpoint = graph_entry.get("channel_outpoint")
        min_sender_fee = sent_fees[-2]

        # graph_channels response shape (observed):
        #   {"node1": "<pubkey>", "node2": "<pubkey>",
        #    "update_info_of_node1": {"fee_rate": "0x..", "enabled": .., ...},
        #    "update_info_of_node2": {...}, ...}
        # The direction whose top-level node pubkey matches fiber1's pubkey
        # is the one being rate-limited.
        def _direction_fee(entry, pubkey):
            if entry.get("node1") == pubkey:
                upd = entry.get("update_info_of_node1")
            elif entry.get("node2") == pubkey:
                upd = entry.get("update_info_of_node2")
            else:
                return None
            if upd is None:
                return None
            return int(upd.get("fee_rate", "0x0"), 16)

        # Wait until the sender's own graph reflects the high-frequency
        # update burst. Depending on timestamp/order coalescing, the final
        # RPC update may not be the one that lands locally, so use the
        # sender's actual latest graph value as the comparison baseline.
        # update_channel is asynchronous, so a fixed sleep can observe the
        # previous value on slower CI runners.
        own = None
        own_fee = None
        for _ in range(30):
            own_chans = self.fiber1.get_client().graph_channels({}).get("channels", [])
            own = next(
                (c for c in own_chans if c.get("channel_outpoint") == outpoint), None
            )
            if own is not None:
                own_fee = _direction_fee(own, fiber1_pubkey)
                if own_fee is not None and own_fee >= min_sender_fee:
                    break
            time.sleep(1)
        assert own is not None, "fiber1 lost the channel from its own graph"
        assert (
            own_fee is not None and own_fee >= min_sender_fee
        ), f"fiber1's own graph fee={own_fee} did not reach expected burst updates"

        # Re-fetch fiber2's view. The latest fee rate seen on fiber1's
        # direction in fiber2's graph must be strictly less than the
        # sender's latest local value — otherwise the rate-limit isn't
        # working.
        chans = self.fiber2.get_client().graph_channels({}).get("channels", [])
        assert chans, "fiber2 lost the channel from its graph after updates"

        ours = None
        for c in chans:
            if c.get("channel_outpoint") == outpoint:
                ours = c
                break
        assert ours is not None, f"fiber2's graph no longer contains channel {outpoint}"

        fiber1_direction_fee = _direction_fee(ours, fiber1_pubkey)
        assert (
            fiber1_direction_fee is not None
        ), f"could not locate fiber1's direction in graph entry: {ours!r}"

        # Rate-limited: fiber2 must NOT have caught up with fiber1's latest
        # local graph value.
        assert fiber1_direction_fee < own_fee, (
            f"fiber2 absorbed the latest update fee={fiber1_direction_fee} "
            f"(sender latest={own_fee}); rate-limit appears not to be in effect"
        )

    # TEST-MAP: GOSSIP-BND-03
    def test_local_node_announcement_exact_4096_and_4097_bounds(self):
        """
        1. 启动干净的 CURRENT_DEV observer，按外层 BroadcastMessage::NodeAnnouncement 精确公式为 exact_4096（4096 B）与 exact_4097（4097 B）构造 announced_addrs。
        2. 启动 exact_4096 与 exact_4097 并分别连接 observer，校验两节点 node_info.addresses 与实际 Molecule 编码长度分别恰好为 4096 B 与 4097 B。
        3. 断言 exact_4096 公钥及全部预期地址完整进入自身与 observer 的 graph_nodes。
        4. 断言 exact_4097 日志记录 Cannot publish node announcement 且含 encoded_len=4097，在 10 秒有界观察窗口内自身与 observer 的 graph_nodes 均不出现 exact_4097，且双端保持连接无封禁。
        """
        # 1. 启动 observer 并构造精确 4096 B 与 4097 B 外层 NodeAnnouncement 的 announced_addrs。
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        observer, observer_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 2,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 2,
            },
            env=no_autodial_env,
        )
        observer_info = observer_client.node_info()
        current_version = observer_info["version"]
        assert observer_info["udt_cfg_infos"] == []

        addrs_4096 = _build_announced_addrs_for_target_len(
            MAX_NODE_ANNOUNCEMENT_BYTES,
            current_version,
            observer_info["addresses"],
            [],
            prefix="ok",
        )
        addrs_4097 = _build_announced_addrs_for_target_len(
            MAX_NODE_ANNOUNCEMENT_BYTES + 1,
            current_version,
            observer_info["addresses"],
            [],
            prefix="ng",
        )

        # 2. 启动 exact_4096 与 exact_4097 并连接 observer，双向核验 node_info 与精确编码长度。
        exact_4096_env = {
            "FIBER_MIN_OUTBOUND_PEERS": "0",
            "FIBER_ANNOUNCE_NODE_INTERVAL_SECONDS": "1",
        }
        exact_4096, client_4096 = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": True,
                "fiber_announced_addrs": addrs_4096,
            },
            fnn_log_level="info",
            env=exact_4096_env,
        )
        exact_4097, client_4097 = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": True,
                "fiber_announced_addrs": addrs_4097,
            },
            env=no_autodial_env,
        )
        info_4096 = client_4096.node_info()
        info_4097 = client_4097.node_info()
        self._wait_local_announcement_stored(
            client_4096, info_4096["pubkey"], "exact_4096"
        )
        assert (
            _broadcast_node_announcement_encoded_len(
                info_4096["version"],
                info_4096["addresses"],
                info_4096["udt_cfg_infos"],
            )
            == MAX_NODE_ANNOUNCEMENT_BYTES
        )
        assert (
            _broadcast_node_announcement_encoded_len(
                info_4097["version"],
                info_4097["addresses"],
                info_4097["udt_cfg_infos"],
            )
            == MAX_NODE_ANNOUNCEMENT_BYTES + 1
        )
        for configured in addrs_4096:
            assert any(
                addr.startswith(configured + "/p2p/") for addr in info_4096["addresses"]
            ), (configured, info_4096["addresses"])
        for configured in addrs_4097:
            assert any(
                addr.startswith(configured + "/p2p/") for addr in info_4097["addresses"]
            ), (configured, info_4097["addresses"])

        exact_4096.connect_peer(observer)
        exact_4097.connect_peer(observer)
        wait_for_result(
            "exact_4096 与 exact_4097 均与 observer 建连就绪",
            lambda: {info_4096["pubkey"], info_4097["pubkey"]}.issubset(
                {p["pubkey"] for p in observer_client.list_peers()["peers"]}
            ),
            timeout=30,
        )

        # 3. 断言 exact_4096 正常发布且完整进入自身及 observer 的 graph_nodes。
        def _4096_visible_on_both():
            own_node = self._fetch_all_graph_nodes(client_4096).get(info_4096["pubkey"])
            obs_node = self._fetch_all_graph_nodes(observer_client).get(
                info_4096["pubkey"]
            )
            return (own_node, obs_node) if own_node and obs_node else None

        own_4096, obs_4096 = wait_for_result(
            "exact_4096 公钥与地址进入自身及 observer 图库",
            _4096_visible_on_both,
            timeout=30,
        )
        assert set(own_4096["addresses"]) == set(info_4096["addresses"])
        assert set(obs_4096["addresses"]) == set(info_4096["addresses"])

        # 4. 断言 exact_4097 记录 encoded_len=4097 错误日志并在 10 秒有界窗口内不入自身及 observer 图库、双端不断连。
        wait_for_result(
            "exact_4097 记录 Cannot publish node announcement 与 encoded_len=4097",
            lambda: any(
                "Cannot publish node announcement" in line
                and re.search(
                    rf"\bencoded_len\s*[:=]\s*{MAX_NODE_ANNOUNCEMENT_BYTES + 1}\b", line
                )
                is not None
                for line in self._read_clean_log_since(exact_4097, 0).splitlines()
            ),
            timeout=30,
        )

        observe_deadline = time.monotonic() + OBSERVE_ABSENCE_SECONDS
        while True:
            assert info_4097["pubkey"] not in self._fetch_all_graph_nodes(client_4097)
            assert info_4097["pubkey"] not in self._fetch_all_graph_nodes(
                observer_client
            )
            assert observer_info["pubkey"] in {
                p["pubkey"] for p in client_4097.list_peers()["peers"]
            }
            assert info_4097["pubkey"] in {
                p["pubkey"] for p in observer_client.list_peers()["peers"]
            }
            if time.monotonic() >= observe_deadline:
                break
            time.sleep(1)

    # TEST-MAP: GOSSIP-BND-04
    def test_v0101_oversized_node_announcement_active_vs_passive_and_channel_keepalive(
        self,
    ):
        """
        1. 纯主动同步组：V0101_DEV relay_a 依次收录首条超限节点 over_first、正常节点 valid_mid 与库尾超限节点 over_tail；CURRENT_DEV observer_active 仅连 relay_a，断言无封禁跳过首尾超限公告、推进游标达 synced_to_graph==true 并收录 valid_mid。
        2. 被动无通道组：全新 CURRENT_DEV observer_passive 出站仅连 V0101_DEV relay_b，先达 synced_to_graph==true 并经正常探针 probe_ok 双端收录证实被动订阅生效，随后触发超限推送，断言拒收并封禁断开 relay_b。
        3. 被动有活跃通道组：全新 CURRENT_DEV observer_ch 与 V0101_DEV relay_c 建 500 CKB 公开通道，经 synced_to_graph==true 与 probe_ok2 证实被动订阅生效后触发超限推送，断言触发 gossip 封禁（封禁期已入 relay_c 的 probe_banned 不被收录）且双端不断连、通道 ChannelReady、10 CKB 付款与余额守恒。
        """
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        seeder_env = {
            "FIBER_MIN_OUTBOUND_PEERS": "0",
            "FIBER_ANNOUNCE_NODE_INTERVAL_SECONDS": "1",
        }
        v10_oversized_addrs = _build_announced_addrs_for_target_len(
            OVERSIZED_NODE_ANNOUNCEMENT_BYTES,
            "0.10.1",
            ["/ip4/127.0.0.1/tcp/16000"],
            [],
            prefix="ov",
        )

        # 1. 纯主动同步组：双边 outbound_passive=0，首尾超限公告夹正常节点。
        relay_a, relay_a_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 3,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fiber_version=FiberConfigPath.V0101_DEV,
            fnn_log_level="info",
            env=seeder_env,
        )
        assert relay_a_client.node_info()["version"].startswith("0.10.1")
        self._wait_local_announcement_stored(
            relay_a_client, relay_a.get_pubkey(), "relay_a"
        )

        def _seed_single_v10_into(relay_fiber, relay_client, *, oversized, tag):
            cfg = {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            }
            if oversized:
                cfg["fiber_announced_addrs"] = list(v10_oversized_addrs)
            src, src_client = self._start_gossip_fiber(
                self._random_private_key(),
                cfg,
                fiber_version=FiberConfigPath.V0101_DEV,
                fnn_log_level="info",
                env=seeder_env,
            )
            src_pubkey = src_client.node_info()["pubkey"]
            self._wait_local_announcement_stored(src_client, src_pubkey, tag)
            src.connect_peer(relay_fiber)
            wait_for_result(
                f"relay 收录 V0101_DEV 源节点 ({tag})",
                lambda: src_pubkey in self._fetch_all_graph_nodes(relay_client),
                timeout=30,
            )
            src.stop()
            wait_for_result(
                f"relay 清理 V0101_DEV 源节点会话 ({tag})",
                lambda: src_pubkey
                not in {p["pubkey"] for p in relay_client.list_peers()["peers"]},
                timeout=30,
            )
            return src_pubkey

        over_first_pk = _seed_single_v10_into(
            relay_a, relay_a_client, oversized=True, tag="over_first"
        )
        time.sleep(1.1)
        valid_mid_pk = _seed_single_v10_into(
            relay_a, relay_a_client, oversized=False, tag="valid_mid"
        )
        time.sleep(1.1)
        over_tail_pk = _seed_single_v10_into(
            relay_a, relay_a_client, oversized=True, tag="over_tail"
        )
        relay_a_nodes = self._fetch_all_graph_nodes(relay_a_client)
        assert {
            relay_a.get_pubkey(),
            over_first_pk,
            valid_mid_pk,
            over_tail_pk,
        }.issubset(relay_a_nodes.keys())
        assert (
            int(relay_a_nodes[over_first_pk]["timestamp"], 16)
            < int(relay_a_nodes[valid_mid_pk]["timestamp"], 16)
            < int(relay_a_nodes[over_tail_pk]["timestamp"], 16)
        )

        observer_active, observer_active_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fiber_version=FiberConfigPath.CURRENT_DEV,
            env=no_autodial_env,
        )
        observer_active.connect_peer(relay_a)
        wait_for_result(
            "observer_active 纯主动同步收敛并跳过首尾超限公告",
            lambda: observer_active_client.node_info().get("synced_to_graph") is True
            and {relay_a.get_pubkey(), valid_mid_pk}.issubset(
                self._fetch_all_graph_nodes(observer_active_client).keys()
            ),
            timeout=45,
        )
        active_graph = self._fetch_all_graph_nodes(observer_active_client)
        assert over_first_pk not in active_graph
        assert over_tail_pk not in active_graph
        assert {p["pubkey"] for p in observer_active_client.list_peers()["peers"]} == {
            relay_a.get_pubkey()
        }
        assert {p["pubkey"] for p in relay_a_client.list_peers()["peers"]} == {
            observer_active.get_pubkey()
        }
        observer_active.stop()
        relay_a.stop()

        # 2. 被动推送（无通道）：先同步收敛 + probe_ok 证实被动订阅生效，再推送超限公告触发封禁断连。
        relay_b, relay_b_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 3,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 1,
            },
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        observer_passive, observer_passive_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 1,
            },
            fiber_version=FiberConfigPath.CURRENT_DEV,
            fnn_log_level="debug",
            env=no_autodial_env,
        )
        observer_passive.connect_peer(relay_b)
        wait_for_result(
            "observer_passive 初始主动同步完成",
            lambda: observer_passive_client.node_info().get("synced_to_graph") is True
            and relay_b.get_pubkey()
            in self._fetch_all_graph_nodes(observer_passive_client),
            timeout=30,
        )
        probe_ok_pk = _seed_single_v10_into(
            relay_b, relay_b_client, oversized=False, tag="probe_ok"
        )
        wait_for_result(
            "observer_passive 经被动订阅收录 probe_ok",
            lambda: probe_ok_pk in self._fetch_all_graph_nodes(observer_passive_client),
            timeout=30,
        )
        obs_passive_log_offset = (
            (Path(observer_passive.tmp_path) / "node.log").stat().st_size
        )
        relay_b_pk_bare = (
            relay_b.get_pubkey()[2:]
            if relay_b.get_pubkey().startswith("0x")
            else relay_b.get_pubkey()
        )
        over_passive_pk = _seed_single_v10_into(
            relay_b, relay_b_client, oversized=True, tag="over_passive"
        )

        def _passive_banned_and_disconnected():
            lines = self._read_clean_log_since(
                observer_passive, obs_passive_log_offset
            ).splitlines()
            has_violation = any(
                "WARN" in line
                and "Malicious gossip peer found" in line
                and relay_b_pk_bare in line
                and "InvalidBroadcastMessage" in line
                for line in lines
            )
            has_banned_disconnect = any(
                "DEBUG" in line
                and "Disconnecting peer" in line
                and relay_b_pk_bare in line
                and "with reason Banned" in line
                for line in lines
            )
            if (
                has_violation
                and has_banned_disconnect
                and relay_b.get_pubkey()
                not in {
                    p["pubkey"] for p in observer_passive_client.list_peers()["peers"]
                }
                and observer_passive.get_pubkey()
                not in {p["pubkey"] for p in relay_b_client.list_peers()["peers"]}
            ):
                return lines
            return None

        wait_for_result(
            "observer_passive 被动收到超限公告后按 InvalidBroadcastMessage 封禁并断开 relay_b",
            _passive_banned_and_disconnected,
            timeout=30,
        )
        assert over_passive_pk not in self._fetch_all_graph_nodes(
            observer_passive_client
        )
        observer_passive.stop()
        relay_b.stop()

        # 3. 被动推送（有活跃通道）：封禁期丢弃新 gossip 但不断连、通道 ChannelReady 且 10 CKB 付款守恒。
        relay_c_key = self.generate_account(2_000)
        observer_ch_key = self.generate_account(2_000)
        relay_c, relay_c_client = self._start_gossip_fiber(
            relay_c_key,
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 3,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 1,
            },
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        observer_ch, observer_ch_client = self._start_gossip_fiber(
            observer_ch_key,
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 1,
                "fiber_gossip_policy": (
                    "gossip_policy:\n"
                    "  ban:\n"
                    "    threshold: 100\n"
                    "    duration_ms: 120000\n"
                ),
            },
            fiber_version=FiberConfigPath.CURRENT_DEV,
            env=no_autodial_env,
        )
        observer_ch.connect_peer(relay_c)
        wait_for_result(
            "observer_ch 与 relay_c 建连并完成初始同步",
            lambda: observer_ch_client.node_info().get("synced_to_graph") is True
            and relay_c.get_pubkey()
            in {p["pubkey"] for p in observer_ch_client.list_peers()["peers"]},
            timeout=30,
        )

        observer_ch_client.open_channel(
            {
                "pubkey": relay_c.get_pubkey(),
                "funding_amount": hex(CHANNEL_CAPACITY),
                "public": True,
            }
        )

        def _ch_ready_pair():
            obs_chs = observer_ch_client.list_channels(
                {"pubkey": relay_c.get_pubkey()}
            )["channels"]
            rel_chs = relay_c_client.list_channels(
                {"pubkey": observer_ch.get_pubkey()}
            )["channels"]
            if (
                len(obs_chs) == 1
                and len(rel_chs) == 1
                and obs_chs[0]["state"]["state_name"] == "ChannelReady"
                and rel_chs[0]["state"]["state_name"] == "ChannelReady"
            ):
                return obs_chs[0], rel_chs[0]
            return None

        ch_obs_before, ch_rel_before = wait_for_result(
            "observer_ch 与 relay_c 500 CKB 公开通道进入 ChannelReady",
            _ch_ready_pair,
            timeout=120,
        )
        channel_id = ch_obs_before["channel_id"]

        probe_ok2_pk = _seed_single_v10_into(
            relay_c, relay_c_client, oversized=False, tag="probe_ok2"
        )
        wait_for_result(
            "observer_ch 经被动订阅收录 probe_ok2",
            lambda: probe_ok2_pk in self._fetch_all_graph_nodes(observer_ch_client),
            timeout=30,
        )

        log_offset = (Path(observer_ch.tmp_path) / "node.log").stat().st_size
        relay_c_pk_bare = (
            relay_c.get_pubkey()[2:]
            if relay_c.get_pubkey().startswith("0x")
            else relay_c.get_pubkey()
        )
        over_passive_ch_pk = _seed_single_v10_into(
            relay_c, relay_c_client, oversized=True, tag="over_passive_ch"
        )
        wait_for_result(
            "observer_ch 对活跃通道对端 relay_c 记录 InvalidBroadcastMessage 封禁",
            lambda: any(
                "WARN" in line
                and "Malicious gossip peer found" in line
                and relay_c_pk_bare in line
                and "InvalidBroadcastMessage" in line
                for line in self._read_clean_log_since(
                    observer_ch, log_offset
                ).splitlines()
            ),
            timeout=30,
        )

        probe_banned_pk = _seed_single_v10_into(
            relay_c, relay_c_client, oversized=False, tag="probe_banned"
        )
        assert probe_banned_pk in self._fetch_all_graph_nodes(relay_c_client)

        observe_deadline = time.monotonic() + BAN_PROBE_OBSERVE_SECONDS
        while True:
            obs_graph = self._fetch_all_graph_nodes(observer_ch_client)
            assert over_passive_ch_pk not in obs_graph
            assert probe_banned_pk not in obs_graph
            assert relay_c.get_pubkey() in {
                p["pubkey"] for p in observer_ch_client.list_peers()["peers"]
            }
            assert observer_ch.get_pubkey() in {
                p["pubkey"] for p in relay_c_client.list_peers()["peers"]
            }
            if time.monotonic() >= observe_deadline:
                break
            time.sleep(1)

        before_obs_bal = int(ch_obs_before["local_balance"], 16)
        before_rel_bal = int(ch_rel_before["local_balance"], 16)
        invoice = relay_c_client.new_invoice(
            {
                "amount": hex(PAYMENT_AMOUNT),
                "currency": "Fibd",
                "description": "banned channel peer keepalive payment",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        invoice_hash = invoice["invoice"]["data"]["payment_hash"]
        payment = observer_ch_client.send_payment(
            {"invoice": invoice["invoice_address"]}
        )
        assert payment["payment_hash"] == invoice_hash

        def _pay_success():
            resp = observer_ch_client.get_payment({"payment_hash": invoice_hash})
            if resp["status"] == "Failed":
                raise AssertionError(f"封禁通道对端付款失败: {resp}")
            return resp if resp["status"] == "Success" else None

        wait_for_result("封禁通道对端 10 CKB 付款成功", _pay_success, timeout=60)
        wait_for_result(
            "封禁通道对端发票 Paid",
            lambda: relay_c_client.get_invoice({"payment_hash": invoice_hash})["status"]
            == "Paid",
            timeout=60,
        )
        ch_obs_after = next(
            ch
            for ch in observer_ch_client.list_channels(
                {"pubkey": relay_c.get_pubkey()}
            )["channels"]
            if ch["channel_id"] == channel_id
        )
        ch_rel_after = next(
            ch
            for ch in relay_c_client.list_channels(
                {"pubkey": observer_ch.get_pubkey()}
            )["channels"]
            if ch["channel_id"] == channel_id
        )
        assert ch_obs_after["state"]["state_name"] == "ChannelReady"
        assert ch_rel_after["state"]["state_name"] == "ChannelReady"
        assert before_obs_bal - int(ch_obs_after["local_balance"], 16) == PAYMENT_AMOUNT
        assert int(ch_rel_after["local_balance"], 16) - before_rel_bal == PAYMENT_AMOUNT
        assert ch_obs_after["pending_tlcs"] == []
        assert ch_rel_after["pending_tlcs"] == []

    # TEST-MAP: GOSSIP-BND-05
    def test_v0101_store_upgrade_filters_oversized_node_announcements_on_active_sync(
        self,
    ):
        """
        1. 启动 V0101_DEV seed，先后收录 3 条真实 V0101_DEV 超限（>4096 B）节点公告、正常节点 valid_tail 及一条公开 CKB 通道公告，记录升级前 seed 本地快照。
        2. 停机后通过 migrate_stopped_store 将 seed 原地升级为 CURRENT_DEV 并重启，确认升级后 seed 自身图库仍保留原 3 条超限公钥、valid_tail 与公开通道。
        3. 分别启动关闭自动拨号与出站被动同步的 CURRENT_DEV fresh_new 与 V0101_DEV fresh_old，各自仅连 seed 执行主动同步。
        4. 断言 fresh_new 达 synced_to_graph==true，fresh_new 与 fresh_old 均完整收录 valid_tail 与目标通道 outpoint、均未收录任何超限公钥，且各自与 seed 保持在线不断连。
        """
        # 1. 在 V0101_DEV seed 中持久化 3 条超限节点公告、valid_tail 及一条公开 CKB 通道公告。
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        seeder_env = {
            "FIBER_MIN_OUTBOUND_PEERS": "0",
            "FIBER_ANNOUNCE_NODE_INTERVAL_SECONDS": "1",
        }
        v10_oversized_addrs = _build_announced_addrs_for_target_len(
            OVERSIZED_NODE_ANNOUNCEMENT_BYTES,
            "0.10.1",
            ["/ip4/127.0.0.1/tcp/16000"],
            [],
            prefix="up",
        )
        seed_key = self.generate_account(2_000)
        ch_peer_key = self.generate_account(2_000)
        seed, seed_client = self._start_gossip_fiber(
            seed_key,
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 4,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fiber_version=FiberConfigPath.V0101_DEV,
            fnn_log_level="info",
            env=seeder_env,
        )
        assert seed_client.node_info()["version"].startswith("0.10.1")
        self._wait_local_announcement_stored(seed_client, seed.get_pubkey(), "seed")

        oversized_pubkeys = []
        for idx in range(3):
            src, src_client = self._start_gossip_fiber(
                self._random_private_key(),
                {
                    "ckb_rpc_url": self.node.rpcUrl,
                    "fiber_announced_addrs": list(v10_oversized_addrs),
                    "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                    "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                },
                fiber_version=FiberConfigPath.V0101_DEV,
                fnn_log_level="info",
                env=seeder_env,
            )
            pk = src_client.node_info()["pubkey"]
            self._wait_local_announcement_stored(
                src_client, pk, f"upgrade-over-{idx + 1}"
            )
            src.connect_peer(seed)
            wait_for_result(
                f"V0101_DEV seed 收录超限节点 #{idx + 1}",
                lambda target=pk: target in self._fetch_all_graph_nodes(seed_client),
                timeout=30,
            )
            src.stop()
            wait_for_result(
                f"V0101_DEV seed 清理超限节点 #{idx + 1} 会话",
                lambda target=pk: target
                not in {p["pubkey"] for p in seed_client.list_peers()["peers"]},
                timeout=30,
            )
            oversized_pubkeys.append(pk)

        time.sleep(1.1)
        valid_tail, valid_tail_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fiber_version=FiberConfigPath.V0101_DEV,
            fnn_log_level="info",
            env=seeder_env,
        )
        valid_tail_pk = valid_tail_client.node_info()["pubkey"]
        self._wait_local_announcement_stored(
            valid_tail_client, valid_tail_pk, "valid_tail"
        )
        valid_tail.connect_peer(seed)
        wait_for_result(
            "V0101_DEV seed 收录 valid_tail",
            lambda: valid_tail_pk in self._fetch_all_graph_nodes(seed_client),
            timeout=30,
        )
        valid_tail.stop()

        ch_peer, ch_peer_client = self._start_gossip_fiber(
            ch_peer_key,
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        ch_peer.connect_peer(seed)
        wait_for_result(
            "ch_peer 与 seed 建连就绪",
            lambda: ch_peer.get_pubkey()
            in {p["pubkey"] for p in seed_client.list_peers()["peers"]},
            timeout=30,
        )
        seed_client.open_channel(
            {
                "pubkey": ch_peer.get_pubkey(),
                "funding_amount": hex(CHANNEL_CAPACITY),
                "public": True,
            }
        )
        seed_ch = wait_for_result(
            "seed 与 ch_peer 公开通道进入 ChannelReady",
            lambda: next(
                (
                    ch
                    for ch in seed_client.list_channels(
                        {"pubkey": ch_peer.get_pubkey()}
                    )["channels"]
                    if ch["state"]["state_name"] == "ChannelReady"
                ),
                None,
            ),
            timeout=120,
        )
        channel_outpoint = seed_ch["channel_outpoint"]
        assert isinstance(channel_outpoint, str) and channel_outpoint.startswith("0x")
        wait_for_result(
            "V0101_DEV seed 图库收录目标公开通道公告",
            lambda: any(
                ch["channel_outpoint"] == channel_outpoint
                for ch in seed_client.graph_channels({})["channels"]
            ),
            timeout=60,
        )

        pre_nodes = self._fetch_all_graph_nodes(seed_client)
        assert set(oversized_pubkeys).issubset(pre_nodes.keys())
        assert valid_tail_pk in pre_nodes

        # 2. 停机并通过 migrate_stopped_store 原地升级 seed 至 CURRENT_DEV，验证库内仍保留原 3 条超限记录。
        ch_peer.stop()
        seed.stop()
        seed_p2p_port = int(
            seed.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1]
        )
        self._wait_tcp_port_bindable(seed_p2p_port)
        migrate_stopped_store(seed, FiberConfigPath.CURRENT_DEV, timeout=90)
        seed_client = FiberRPCClient(seed.get_client().url, try_count=1, timeout=15)
        upgraded_info = seed_client.node_info()
        assert not upgraded_info["version"].startswith("0.10.1")

        post_nodes = self._fetch_all_graph_nodes(seed_client)
        assert set(oversized_pubkeys).issubset(post_nodes.keys())
        assert valid_tail_pk in post_nodes
        assert any(
            ch["channel_outpoint"] == channel_outpoint
            for ch in seed_client.graph_channels({})["channels"]
        )

        # 3. 启动隔离的 CURRENT_DEV fresh_new 与 V0101_DEV fresh_old，各自仅连升级后的 seed 主动同步。
        sync_cfg = {
            "ckb_rpc_url": self.node.rpcUrl,
            "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
            "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
        }
        fresh_new, fresh_new_client = self._start_gossip_fiber(
            self._random_private_key(),
            sync_cfg,
            fiber_version=FiberConfigPath.CURRENT_DEV,
            env=no_autodial_env,
        )
        fresh_old, fresh_old_client = self._start_gossip_fiber(
            self._random_private_key(),
            sync_cfg,
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        assert fresh_old_client.node_info()["version"].startswith("0.10.1")

        fresh_new.connect_peer(seed)
        fresh_old.connect_peer(seed)

        # 4. 断言新旧节点均过滤超限记录、完整收录 valid_tail 与目标通道且持续在线。
        wait_for_result(
            "fresh_new 主动同步收敛且收录 valid_tail 与目标通道",
            lambda: fresh_new_client.node_info().get("synced_to_graph") is True
            and valid_tail_pk in self._fetch_all_graph_nodes(fresh_new_client)
            and any(
                ch["channel_outpoint"] == channel_outpoint
                for ch in fresh_new_client.graph_channels({})["channels"]
            ),
            timeout=45,
        )
        wait_for_result(
            "fresh_old 主动同步收录 valid_tail 与目标通道",
            lambda: valid_tail_pk in self._fetch_all_graph_nodes(fresh_old_client)
            and any(
                ch["channel_outpoint"] == channel_outpoint
                for ch in fresh_old_client.graph_channels({})["channels"]
            ),
            timeout=45,
        )

        for label, peer_fiber, peer_client in (
            ("fresh_new", fresh_new, fresh_new_client),
            ("fresh_old", fresh_old, fresh_old_client),
        ):
            synced_nodes = self._fetch_all_graph_nodes(peer_client)
            assert set(oversized_pubkeys).isdisjoint(synced_nodes.keys()), (
                label,
                oversized_pubkeys,
                synced_nodes.keys(),
            )
            assert valid_tail_pk in synced_nodes, label
            assert seed.get_pubkey() in {
                p["pubkey"] for p in peer_client.list_peers()["peers"]
            }, label
            assert peer_fiber.get_pubkey() in {
                p["pubkey"] for p in seed_client.list_peers()["peers"]
            }, label

    # TEST-MAP: GOSSIP-BND-06
    def test_active_sync_outbound_frame_bounds_and_single_message_floor(self):
        """
        1. 主动超 130 KiB 默认分帧：向关闭自公告的 CURRENT_DEV seed 分批播种 38 条 3891 B 合法公告（总计约 144.4 KiB > 130 KiB），重启为纯供数配置后分别由 CURRENT_DEV sync_new 与 V0101_DEV sync_old 主动同步，断言双端均完整收敛全部 38 个公钥且不断连。
        2. 可排队低突发主动分帧：向独立 seed_low 预装 6 条 3891 B 合法公告，分别以模板渲染 outbound_peer=8192 与 outbound_global=8192（1024 B/s）重启并由全新节点主动同步，断言 45s 内收敛全部 6 条、日志无 Bypassing 且延迟帧 bytes<=8192。
        3. 极低突发单条保底：向独立 seed_tiny 预装 1 条 3891 B 合法公告并以 outbound_peer.burst_bytes=2048 重启，断言由全新节点主动同步时触发 Bypassing 并完整送达该单条公告且 synced_to_graph==true。
        """
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        fiber1_info = self.fiber1.get_client().node_info()
        current_version = fiber1_info["version"]
        current_base_addrs = fiber1_info["addresses"]

        # 1. 主动超 130 KiB 默认分帧（38 条 × 3891 B ≈ 144.4 KiB > 130 KiB）。
        seed, seed_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": False,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 6,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            env=no_autodial_env,
        )
        seeded_38 = self._seed_large_announcements(
            seed,
            seed_client,
            count=38,
            target_bytes=BULK_NODE_ANNOUNCEMENT_BYTES,
            version=current_version,
            base_addresses=current_base_addrs,
            batch_size=6,
        )
        seed_client = self._rerender_and_restart_fiber(
            seed,
            {
                "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fnn_log_level="trace",
        )
        assert set(self._fetch_all_graph_nodes(seed_client).keys()) == set(seeded_38)

        sync_new, sync_new_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": False,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fiber_version=FiberConfigPath.CURRENT_DEV,
            fnn_log_level="trace",
            env=no_autodial_env,
        )
        sync_old, sync_old_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": False,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        assert sync_old_client.node_info()["version"].startswith("0.10.1")

        sync_new_log_offset = (Path(sync_new.tmp_path) / "node.log").stat().st_size
        seed_log_offset = (Path(seed.tmp_path) / "node.log").stat().st_size
        seed_pk_bare = (
            seed.get_pubkey()[2:]
            if seed.get_pubkey().startswith("0x")
            else seed.get_pubkey()
        )
        sync_new_pk_bare = (
            sync_new.get_pubkey()[2:]
            if sync_new.get_pubkey().startswith("0x")
            else sync_new.get_pubkey()
        )

        self._connect_to_peer(sync_new_client, seed, seed_client)
        self._connect_to_peer(sync_old_client, seed, seed_client)
        expected_38 = set(seeded_38)
        wait_for_result(
            "CURRENT_DEV sync_new 跨多页完整主动同步 38 条大公告",
            lambda: sync_new_client.node_info().get("synced_to_graph") is True
            and expected_38.issubset(
                self._fetch_all_graph_nodes(sync_new_client).keys()
            ),
            timeout=45,
        )
        wait_for_result(
            "V0101_DEV sync_old 跨多页完整主动同步 38 条大公告（含末条）",
            lambda: expected_38.issubset(
                self._fetch_all_graph_nodes(sync_old_client).keys()
            )
            and seeded_38[-1] in self._fetch_all_graph_nodes(sync_old_client),
            timeout=45,
        )
        # 独立核对默认 64 KiB (65,536 B) 分帧上限：每页 GetBroadcastMessagesResult 不得超过 65,536 B（至多 16 条），38 条至少拆为 3 页。
        sync_new_response_lines = [
            line
            for line in self._read_clean_log_since(
                sync_new, sync_new_log_offset
            ).splitlines()
            if "Received GetBroadcastMessages response from peer" in line
            and seed_pk_bare in line
        ]
        non_empty_page_counts = [
            count
            for line in sync_new_response_lines
            if (count := line.count("NodeAnnouncement(")) > 0
        ]
        assert sum(non_empty_page_counts) == 38, non_empty_page_counts
        assert len(non_empty_page_counts) >= 3, non_empty_page_counts
        for page_count in non_empty_page_counts:
            page_bytes = GET_BROADCAST_MESSAGES_RESULT_EMPTY_BYTES + page_count * (
                4 + BULK_NODE_ANNOUNCEMENT_BYTES
            )
            assert page_bytes <= DEFAULT_MAX_OUTBOUND_GOSSIP_FRAME_BYTES, (
                page_count,
                page_bytes,
                non_empty_page_counts,
            )
        seed_default_lines = self._read_clean_log_since(
            seed, seed_log_offset
        ).splitlines()
        assert not any(
            "Bypassing outbound gossip rate limiter for single oversized payload"
            in line
            and sync_new_pk_bare in line
            for line in seed_default_lines
        ), seed_default_lines[-40:]
        for peer_fiber, peer_client in (
            (sync_new, sync_new_client),
            (sync_old, sync_old_client),
        ):
            assert seed.get_pubkey() in {
                p["pubkey"] for p in peer_client.list_peers()["peers"]
            }
            assert peer_fiber.get_pubkey() in {
                p["pubkey"] for p in seed_client.list_peers()["peers"]
            }
        sync_new.stop()
        sync_old.stop()
        seed.stop()

        # 2. 可排队低突发主动分帧：独立 6 条库存，分别测试 outbound_peer 与 outbound_global 8192 B / 1024 B/s。
        seed_low, seed_low_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": False,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 6,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            env=no_autodial_env,
        )
        seeded_6 = self._seed_large_announcements(
            seed_low,
            seed_low_client,
            count=6,
            target_bytes=BULK_NODE_ANNOUNCEMENT_BYTES,
            version=current_version,
            base_addresses=current_base_addrs,
            batch_size=6,
        )
        expected_6 = set(seeded_6)

        for bucket_name in ("outbound_peer", "outbound_global"):
            policy_yaml = (
                "gossip_policy:\n"
                f"  {bucket_name}:\n"
                f"    rate_bytes_per_sec: {LOW_RATE_BYTES_PER_SEC}\n"
                f"    burst_bytes: {LOW_BURST_BYTES}\n"
            )
            seed_low_client = self._rerender_and_restart_fiber(
                seed_low,
                {
                    "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                    "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                    "fiber_gossip_policy": policy_yaml,
                },
                fnn_log_level="trace",
            )
            assert (
                set(self._fetch_all_graph_nodes(seed_low_client).keys()) == expected_6
            )

            obs_low, obs_low_client = self._start_gossip_fiber(
                self._random_private_key(),
                {
                    "ckb_rpc_url": self.node.rpcUrl,
                    "fiber_announce_listening_addr": False,
                    "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                    "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                },
                env=no_autodial_env,
            )
            obs_pk = obs_low.get_pubkey()
            obs_pk_bare = obs_pk[2:] if obs_pk.startswith("0x") else obs_pk
            log_offset = (Path(seed_low.tmp_path) / "node.log").stat().st_size

            self._connect_to_peer(obs_low_client, seed_low, seed_low_client)
            wait_for_result(
                f"低突发主动同步收敛 ({bucket_name}={LOW_BURST_BYTES})",
                lambda: obs_low_client.node_info().get("synced_to_graph") is True
                and expected_6.issubset(
                    self._fetch_all_graph_nodes(obs_low_client).keys()
                ),
                timeout=45,
            )
            assert seed_low.get_pubkey() in {
                p["pubkey"] for p in obs_low_client.list_peers()["peers"]
            }
            assert obs_pk in {
                p["pubkey"] for p in seed_low_client.list_peers()["peers"]
            }

            window_lines = self._read_clean_log_since(seed_low, log_offset).splitlines()
            bypass_lines = [
                line
                for line in window_lines
                if "Bypassing outbound gossip rate limiter for single oversized payload"
                in line
                and obs_pk_bare in line
            ]
            assert bypass_lines == [], (bucket_name, bypass_lines)
            delay_lines = [
                line
                for line in window_lines
                if "Delaying outbound gossip payload due to rate limiter" in line
                and obs_pk_bare in line
            ]
            assert delay_lines, (bucket_name, window_lines[-40:])
            for line in delay_lines:
                match = re.search(r"\bbytes\s*[:=]\s*(\d+)\b", line)
                assert match is not None, line
                assert int(match.group(1)) <= LOW_BURST_BYTES, (bucket_name, line)
            obs_low.stop()
        seed_low.stop()

        # 3. 极低突发单条保底：burst_bytes=2048 < 3891 B 单条公告，零欠账隔离会话应保底直发并收敛。
        seed_tiny, seed_tiny_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": False,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            env=no_autodial_env,
        )
        seeded_1 = self._seed_large_announcements(
            seed_tiny,
            seed_tiny_client,
            count=1,
            target_bytes=BULK_NODE_ANNOUNCEMENT_BYTES,
            version=current_version,
            base_addresses=current_base_addrs,
            batch_size=1,
        )
        seed_tiny_client = self._rerender_and_restart_fiber(
            seed_tiny,
            {
                "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                "fiber_gossip_policy": (
                    "gossip_policy:\n"
                    "  outbound_peer:\n"
                    f"    rate_bytes_per_sec: {LOW_RATE_BYTES_PER_SEC}\n"
                    f"    burst_bytes: {TINY_BURST_BYTES}\n"
                ),
            },
            fnn_log_level="trace",
        )
        assert set(self._fetch_all_graph_nodes(seed_tiny_client).keys()) == set(
            seeded_1
        )

        obs_tiny, obs_tiny_client = self._start_gossip_fiber(
            self._random_private_key(),
            {
                "ckb_rpc_url": self.node.rpcUrl,
                "fiber_announce_listening_addr": False,
                "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
            },
            env=no_autodial_env,
        )
        obs_tiny_pk = obs_tiny.get_pubkey()
        obs_tiny_pk_bare = (
            obs_tiny_pk[2:] if obs_tiny_pk.startswith("0x") else obs_tiny_pk
        )
        log_offset = (Path(seed_tiny.tmp_path) / "node.log").stat().st_size

        self._connect_to_peer(obs_tiny_client, seed_tiny, seed_tiny_client)
        wait_for_result(
            "极低突发 burst_bytes=2048 单条保底送达并收敛",
            lambda: obs_tiny_client.node_info().get("synced_to_graph") is True
            and seeded_1[0] in self._fetch_all_graph_nodes(obs_tiny_client),
            timeout=45,
        )
        tiny_lines = self._read_clean_log_since(seed_tiny, log_offset).splitlines()
        assert any(
            "Bypassing outbound gossip rate limiter for single oversized payload"
            in line
            and obs_tiny_pk_bare in line
            for line in tiny_lines
        ), tiny_lines[-40:]
        assert seed_tiny.get_pubkey() in {
            p["pubkey"] for p in obs_tiny_client.list_peers()["peers"]
        }
        assert obs_tiny_pk in {
            p["pubkey"] for p in seed_tiny_client.list_peers()["peers"]
        }

    # TEST-MAP: GOSSIP-BND-08
    def test_passive_subscription_batch_frame_splitting_under_default_and_low_bursts(
        self,
    ):
        """
        1. 默认 64 KiB 超 130 KiB 预装推库：向关闭自公告的 seed_default 预装精确 36 条 3891 B 合法公告（总计约 140,236 B > 130 KiB），由入站无反向订阅 dummy_default 占满 observer_default 唯一主动槽位后，observer_default 出站连 seed_default，断言单批加载 36 条、无主动同步回包且完整被动收敛全部 36 个公钥不断连。
        2. 双预算 8192 B 低突发被动拆帧：分别向 seed_peer（outbound_peer=8192, 1024 B/s）与 seed_global（outbound_global=8192, 1024 B/s）预装精确 4 条 3891 B 公告（约 15,596 B > 8192 B），在各自入站 dummy 占满主动槽位后由 observer 出站连接，断言首批加载 4 条、无主动回包、无 Bypassing、延迟帧 bytes<=8192 且完整收录全部 4 个公钥不断连。
        """
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        fiber1_info = self.fiber1.get_client().node_info()
        current_version = fiber1_info["version"]
        current_base_addrs = fiber1_info["addresses"]

        def _run_passive_group(
            label,
            *,
            count,
            gossip_policy_yaml,
            max_delayed_bytes,
            min_delayed_frames,
            min_delayed_total_bytes,
        ):
            seed, seed_client = self._start_gossip_fiber(
                self._random_private_key(),
                {
                    "ckb_rpc_url": self.node.rpcUrl,
                    "fiber_announce_listening_addr": False,
                    "fiber_gossip_network_num_targeted_active_syncing_peers": 6,
                    "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                },
                env=no_autodial_env,
            )
            seeded_pks = self._seed_large_announcements(
                seed,
                seed_client,
                count=count,
                target_bytes=BULK_NODE_ANNOUNCEMENT_BYTES,
                version=current_version,
                base_addresses=current_base_addrs,
                batch_size=6,
            )
            expected_pks = set(seeded_pks)
            restart_cfg = {
                "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                "fiber_gossip_policy": gossip_policy_yaml,
            }
            seed_client = self._rerender_and_restart_fiber(
                seed, restart_cfg, fnn_log_level="trace"
            )
            assert set(self._fetch_all_graph_nodes(seed_client).keys()) == expected_pks

            # dummy 显式设 active=0, outbound_passive=0 且关闭自公告，入站连 observer 后始终占住其唯一主动槽位。
            dummy, dummy_client = self._start_gossip_fiber(
                self._random_private_key(),
                {
                    "ckb_rpc_url": self.node.rpcUrl,
                    "fiber_announce_listening_addr": False,
                    "fiber_gossip_network_num_targeted_active_syncing_peers": 0,
                    "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 0,
                },
                env=no_autodial_env,
            )
            observer, observer_client = self._start_gossip_fiber(
                self._random_private_key(),
                {
                    "ckb_rpc_url": self.node.rpcUrl,
                    "fiber_announce_listening_addr": False,
                    "fiber_gossip_network_num_targeted_active_syncing_peers": 1,
                    "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers": 1,
                },
                fnn_log_level="trace",
                env=no_autodial_env,
            )
            assert self._fetch_all_graph_nodes(dummy_client) == {}
            assert self._fetch_all_graph_nodes(observer_client) == {}

            self._connect_to_peer(dummy_client, observer, observer_client)
            wait_for_result(
                f"入站 dummy 占满 observer 唯一主动槽位 ({label})",
                lambda: observer_client.node_info().get("synced_to_graph") is True
                and dummy.get_pubkey()
                in {p["pubkey"] for p in observer_client.list_peers()["peers"]},
                timeout=30,
            )

            seed_log_offset = (Path(seed.tmp_path) / "node.log").stat().st_size
            obs_log_offset = (Path(observer.tmp_path) / "node.log").stat().st_size
            obs_pk = observer.get_pubkey()
            obs_pk_bare = obs_pk[2:] if obs_pk.startswith("0x") else obs_pk
            seed_pk = seed.get_pubkey()
            seed_pk_bare = seed_pk[2:] if seed_pk.startswith("0x") else seed_pk

            self._connect_to_peer(observer_client, seed, seed_client)
            wait_for_result(
                f"observer 仅凭被动订阅收敛全部 {count} 条公告 ({label})",
                lambda: expected_pks.issubset(
                    self._fetch_all_graph_nodes(observer_client).keys()
                ),
                timeout=45,
            )
            assert seed_pk in {
                p["pubkey"] for p in observer_client.list_peers()["peers"]
            }
            assert obs_pk in {p["pubkey"] for p in seed_client.list_peers()["peers"]}
            assert dummy.get_pubkey() in {
                p["pubkey"] for p in observer_client.list_peers()["peers"]
            }

            seed_lines = self._read_clean_log_since(seed, seed_log_offset).splitlines()
            obs_lines = self._read_clean_log_since(
                observer, obs_log_offset
            ).splitlines()
            assert any(
                "Loaded messages for subscription" in line
                and f"(number of messages {count})" in line
                for line in seed_lines
            ), (label, seed_lines[-40:])
            assert not any(
                "Received GetBroadcastMessages response from peer" in line
                and seed_pk_bare in line
                for line in obs_lines
            ), (label, obs_lines[-40:])

            bypass_lines = [
                line
                for line in seed_lines
                if "Bypassing outbound gossip rate limiter for single oversized payload"
                in line
                and obs_pk_bare in line
            ]
            assert bypass_lines == [], (label, bypass_lines)
            delay_lines = [
                line
                for line in seed_lines
                if "Delaying outbound gossip payload due to rate limiter" in line
                and obs_pk_bare in line
            ]
            assert delay_lines, (label, seed_lines[-40:])
            delayed_sizes = []
            for line in delay_lines:
                match = re.search(r"\bbytes\s*[:=]\s*(\d+)\b", line)
                assert match is not None, line
                delayed_sizes.append(int(match.group(1)))
            for frame_bytes in delayed_sizes:
                assert frame_bytes <= max_delayed_bytes, (label, delayed_sizes)
            if min_delayed_frames is not None:
                assert len(delayed_sizes) >= min_delayed_frames, (label, delayed_sizes)
            if min_delayed_total_bytes is not None:
                assert sum(delayed_sizes) >= min_delayed_total_bytes, (
                    label,
                    delayed_sizes,
                )

            observer.stop()
            dummy.stop()
            seed.stop()

        # 1. 默认 64 KiB (65,536 B) 超 130 KiB 协议上限的 36 条预装整库被动拆帧：
        # 1 帧直发至多承载 16 条（62,336 B <= 65,536 B），剩余至少 20 条（>= 77,900 B）必拆出 >= 2 帧延迟且每帧 <= 65,536 B。
        _run_passive_group(
            "default_64kib_36",
            count=36,
            gossip_policy_yaml=None,
            max_delayed_bytes=DEFAULT_MAX_OUTBOUND_GOSSIP_FRAME_BYTES,
            min_delayed_frames=2,
            min_delayed_total_bytes=20 * (4 + BULK_NODE_ANNOUNCEMENT_BYTES),
        )

        # 2. outbound_peer=8192 与 outbound_global=8192（1024 B/s）双预算 4 条被动拆帧。
        for bucket_name in ("outbound_peer", "outbound_global"):
            _run_passive_group(
                f"{bucket_name}_8192_4",
                count=4,
                gossip_policy_yaml=(
                    "gossip_policy:\n"
                    f"  {bucket_name}:\n"
                    f"    rate_bytes_per_sec: {LOW_RATE_BYTES_PER_SEC}\n"
                    f"    burst_bytes: {LOW_BURST_BYTES}\n"
                ),
                max_delayed_bytes=LOW_BURST_BYTES,
                min_delayed_frames=1,
                min_delayed_total_bytes=None,
            )
