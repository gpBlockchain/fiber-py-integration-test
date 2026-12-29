"""Regression coverage for the June 2026 external-funding fixes.

Covered PRs:
* #1388: peer TxUpdate must not bypass external signed submission.
* #1390: stale post-submit TxComplete must not stall the handshake.
* #1391/#1394/#1404: stale funding exclusions and external lock-script
  verification must not leave externally-funded channels stuck.
* #1887: abandon_channel sends TxAbort to peer and releases funding cells.
"""

import re
import time

import pytest

from framework.test_fiber import FiberConfigPath
from test_cases.fiber.devnet.open_channel_with_external_funding.external_funding_base import (
    ExternalFundingBase,
)

CKB = 100_000_000
EXTERNAL_FUNDING_AMOUNT = 500 * CKB
ABANDON_EXTERNAL_FUNDING_AMOUNT = 200 * CKB
LONG_EXTERNAL_FUNDING_TIMEOUT_SECONDS = 3600
LONG_FUNDING_TIMEOUT_SECONDS = 86400
PEER_ABORT_POLL_TIMEOUT_SECONDS = 30
SINGLE_CELL_HUB_CKB = 180
PAYMENT_AMOUNT = 1 * CKB
V0101_EXACT_VERSION = "0.10.1"
MIN_FIXED_VERSION = (0, 11, 0, 0, 3, 0)  # v0.11.0-rc3
PEER_SESSION_OBSERVE_SECONDS = 2.0
PEER_SESSION_SAMPLE_INTERVAL_SECONDS = 0.2
PEER_SESSION_SINGLE_CALL_TIMEOUT_SECONDS = 1.0


def _parse_node_version(version_str):
    """Parse Fiber node_info.version into (major, minor, patch, is_release, rc, rc_sub)."""
    match = re.fullmatch(
        r"v?(\d+)\.(\d+)\.(\d+)(?:-(?:rc\.?(\d+)(?:\.(\d+))?|([0-9A-Za-z.-]+)))?(?:\+[0-9A-Za-z.-]+)?",
        version_str.strip(),
    )
    assert match is not None, f"unexpected node version format: {version_str!r}"
    major, minor, patch = (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
    )
    rc_group, rc_sub, other_pre = match.group(4), match.group(5), match.group(6)
    if rc_group is None and other_pre is None:
        return (major, minor, patch, 1, 0, 0)
    if rc_group is not None:
        return (major, minor, patch, 0, int(rc_group), int(rc_sub or 0))
    return (major, minor, patch, 0, -1, 0)


class TestExternalFundingRegressions(ExternalFundingBase):
    __test__ = True
    # 同一 pytest 进程内串行执行时，使用仓库未占用的 31000-31999 端口段
    # （低于 Linux 临时端口下限 32768）并按方法单调递增，避免 tentacle 0.7.8
    # （默认关闭 SO_REUSEADDR）在跨方法连跑或换序时复用端口撞上 TIME_WAIT（AddrInUse）。
    _port_offset = 0

    def setup_method(self, method):
        type(self)._port_offset += 20
        offset = type(self)._port_offset
        self.fiber1_rpc_port = 31000 + offset
        self.fiber1_p2p_port = 31500 + offset
        self.fiber2_rpc_port = 31001 + offset
        self.fiber2_p2p_port = 31501 + offset
        self.extra_fiber_rpc_port = 31002 + offset
        self.extra_fiber_p2p_port = 31502 + offset
        super().setup_method(method)

    def _restart_with_long_external_funding_timeout(self, fiber):
        """Apply long external/ordinary funding timeouts before connecting peers."""
        overrides = {
            "external_funding_timeout_seconds": LONG_EXTERNAL_FUNDING_TIMEOUT_SECONDS,
            "funding_timeout_seconds": LONG_FUNDING_TIMEOUT_SECONDS,
        }
        fiber.stop()
        self._update_fiber_config_file(fiber.fiber_config_path, overrides)
        with open(fiber.fiber_config_path, encoding="utf-8") as config_file:
            rendered = config_file.read()
        assert (
            f"  external_funding_timeout_seconds: {LONG_EXTERNAL_FUNDING_TIMEOUT_SECONDS}"
            in rendered
        ), rendered
        assert (
            f"  funding_timeout_seconds: {LONG_FUNDING_TIMEOUT_SECONDS}" in rendered
        ), rendered
        fiber.start(fnn_log_level=self.fnn_log_level)

    def _call_within_deadline(self, client, method, params, deadline, role):
        """Invoke a Fiber RPC bounded strictly by remaining monotonic deadline."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(
                f"{role}: deadline already exceeded before RPC {method}"
            )
        original_timeout = client.timeout
        original_try_count = client.try_count
        client.timeout = remaining
        client.try_count = 1
        try:
            result = client.call(method, params)
        finally:
            client.timeout = original_timeout
            client.try_count = original_try_count
        if time.monotonic() > deadline:
            raise AssertionError(f"{role}: RPC {method} completed after deadline")
        return result

    def _call_expect_error_within_deadline(
        self, client, method, params, deadline, role
    ):
        """Invoke an RPC expected to fail and enforce the deadline on the error too."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(
                f"{role}: deadline already exceeded before RPC {method}"
            )
        original_timeout = client.timeout
        original_try_count = client.try_count
        client.timeout = remaining
        client.try_count = 1
        try:
            result = client.call(method, params)
        except Exception as exc:
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"{role}: RPC {method} failed after deadline: {exc}"
                ) from exc
            return exc.args[0] if exc.args else str(exc)
        finally:
            client.timeout = original_timeout
            client.try_count = original_try_count
        raise AssertionError(f"{role}: expected RPC {method} to fail, got {result!r}")

    def _wait_channel_absent_within_deadline(
        self, client, peer_pubkey, channel_id, deadline, role
    ):
        """Poll list_channels(include_closed=True) until channel_id disappears."""
        last_channel = None
        while True:
            channels = self._call_within_deadline(
                client,
                "list_channels",
                [{"pubkey": peer_pubkey, "include_closed": True}],
                deadline,
                f"{role}(include_closed)",
            )["channels"]
            last_channel = next(
                (ch for ch in channels if ch["channel_id"] == channel_id), None
            )
            if last_channel is None:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"{role}: channel {channel_id} still present in include_closed "
                    f"after deadline; last={last_channel}"
                )
            time.sleep(min(0.5, remaining))

    def _wait_only_pending_failed_record(
        self, client, peer_pubkey, channel_id, deadline, role
    ):
        """Poll only_pending until channel_id reaches Closed with failure_detail."""
        last_channels = []
        while True:
            last_channels = self._call_within_deadline(
                client,
                "list_channels",
                [{"pubkey": peer_pubkey, "only_pending": True}],
                deadline,
                f"{role}(only_pending)",
            )["channels"]
            for channel in last_channels:
                if (
                    channel["channel_id"] == channel_id
                    and channel["state"]["state_name"] == "Closed"
                    and channel.get("failure_detail")
                ):
                    return channel
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"{role}: Closed/failure_detail record not found in only_pending "
                    f"for {channel_id} before deadline; last={last_channels}"
                )
            time.sleep(min(0.5, remaining))

    def _assert_abandoned_pair_records(
        self,
        abandoner_label,
        abandoner_client,
        abandoner_pubkey,
        peer_label,
        peer_client,
        peer_pubkey,
        channel_id,
        deadline,
    ):
        """Share one strict monotonic deadline to verify dual-side cleanup and details."""
        self._wait_channel_absent_within_deadline(
            abandoner_client, peer_pubkey, channel_id, deadline, abandoner_label
        )
        self._wait_channel_absent_within_deadline(
            peer_client, abandoner_pubkey, channel_id, deadline, peer_label
        )

        abandoner_record = self._wait_only_pending_failed_record(
            abandoner_client, peer_pubkey, channel_id, deadline, abandoner_label
        )
        peer_record = self._wait_only_pending_failed_record(
            peer_client, abandoner_pubkey, channel_id, deadline, peer_label
        )

        abandoner_detail = abandoner_record["failure_detail"]
        peer_detail = peer_record["failure_detail"]
        assert abandoner_record["channel_outpoint"] is None, abandoner_record
        assert "FUNDING_ABORTED" in (
            abandoner_record["state"].get("state_flags") or ""
        ), abandoner_record
        assert "Channel was abandoned" in abandoner_detail, abandoner_record
        assert "Channel abandoned" not in abandoner_detail, abandoner_record

        assert peer_record["channel_outpoint"] is None, peer_record
        assert "FUNDING_ABORTED" in (
            peer_record["state"].get("state_flags") or ""
        ), peer_record
        assert "Received TxAbort from peer" in peer_detail, peer_record
        assert "Channel abandoned" in peer_detail, peer_record
        assert "Channel was abandoned" not in peer_detail, peer_record

    def _prepare_single_cell_hub(self, fiber_version=None):
        """Start a hub fiber funded by exactly one 180 CKB live Cell."""
        hub_private_key = self.generate_account(SINGLE_CELL_HUB_CKB)
        hub_lock_script = self.get_account_script(hub_private_key)
        hub_cells = self.node.getClient().get_cells(
            {
                "script": hub_lock_script,
                "script_type": "lock",
                "script_search_mode": "exact",
            },
            "asc",
            "0x10",
            None,
        )["objects"]
        assert len(hub_cells) == 1, hub_cells
        assert int(hub_cells[0]["output"]["capacity"], 16) == SINGLE_CELL_HUB_CKB * CKB
        hub_cell_outpoint = hub_cells[0]["out_point"]

        hub = self.start_new_fiber(
            hub_private_key, fiber_version=fiber_version or self.fiber_version
        )
        self._restart_with_long_external_funding_timeout(hub)
        return hub, hub_cell_outpoint

    def _connect_peer_without_save(self, dialer, listener, timeout=30):
        """Dial listener with save=False so transient disconnects cannot auto-reconnect."""
        listener_info = listener.get_client().node_info()
        address = listener_info["addresses"][0].replace("0.0.0.0", "127.0.0.1")
        dialer.get_client().connect_peer({"address": address, "save": False})
        dialer_pubkey = dialer.get_pubkey()
        listener_pubkey = listener.get_pubkey()
        deadline = time.monotonic() + timeout
        while True:
            dialer_peers = {
                peer["pubkey"]
                for peer in self._call_within_deadline(
                    dialer.get_client(),
                    "list_peers",
                    [],
                    deadline,
                    "dialer(connect list_peers)",
                )["peers"]
            }
            listener_peers = {
                peer["pubkey"]
                for peer in self._call_within_deadline(
                    listener.get_client(),
                    "list_peers",
                    [],
                    deadline,
                    "listener(connect list_peers)",
                )["peers"]
            }
            if listener_pubkey in dialer_peers and dialer_pubkey in listener_peers:
                return self._snapshot_peer_session(
                    dialer, listener, call_deadline=deadline
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"peers did not connect with save=False within {timeout}s: "
                    f"dialer={dialer_peers}, listener={listener_peers}"
                )
            time.sleep(min(0.2, remaining))

    def _snapshot_peer_session(self, fiber_a, fiber_b, call_deadline=None):
        """Capture both peers' live list_peers session addresses with bounded RPC timeout."""
        pubkey_a = fiber_a.get_pubkey()
        pubkey_b = fiber_b.get_pubkey()
        deadline = (
            call_deadline
            if call_deadline is not None
            else time.monotonic() + PEER_SESSION_SINGLE_CALL_TIMEOUT_SECONDS
        )
        peers_a = self._call_within_deadline(
            fiber_a.get_client(),
            "list_peers",
            [],
            deadline,
            "peer_a(list_peers)",
        )["peers"]
        peers_b = self._call_within_deadline(
            fiber_b.get_client(),
            "list_peers",
            [],
            deadline,
            "peer_b(list_peers)",
        )["peers"]
        entry_b_on_a = next(
            (peer for peer in peers_a if peer["pubkey"] == pubkey_b),
            None,
        )
        entry_a_on_b = next(
            (peer for peer in peers_b if peer["pubkey"] == pubkey_a),
            None,
        )
        assert entry_b_on_a is not None and entry_b_on_a.get("address"), entry_b_on_a
        assert entry_a_on_b is not None and entry_a_on_b.get("address"), entry_a_on_b
        return (entry_b_on_a["address"], entry_a_on_b["address"])

    def _assert_peer_session_uninterrupted(
        self,
        fiber_a,
        fiber_b,
        expected_session,
        observe_seconds=PEER_SESSION_OBSERVE_SECONDS,
        interval=PEER_SESSION_SAMPLE_INTERVAL_SECONDS,
    ):
        """Sample both peers with bounded single-shot RPCs across observe_seconds."""
        end = time.monotonic() + observe_seconds
        samples = 0
        while True:
            sample_deadline = (
                time.monotonic() + PEER_SESSION_SINGLE_CALL_TIMEOUT_SECONDS
            )
            current_session = self._snapshot_peer_session(
                fiber_a, fiber_b, call_deadline=sample_deadline
            )
            samples += 1
            assert current_session == expected_session, (
                f"peer session changed (transient disconnect/reconnect detected): "
                f"expected={expected_session}, actual={current_session}"
            )
            remaining = end - time.monotonic()
            if remaining <= 0 and samples >= 2:
                return
            time.sleep(min(interval, max(0.0, remaining)))

    def _assert_mixed_versions(self, new_fiber, old_fiber):
        """Verify mixed-version nodes are >= v0.11.0-rc3 and exact 0.10.1."""
        new_version = new_fiber.get_client().node_info()["version"]
        old_version = old_fiber.get_client().node_info()["version"]
        assert old_version == V0101_EXACT_VERSION, old_version
        assert _parse_node_version(new_version) >= MIN_FIXED_VERSION, new_version

    def _get_ckb_transaction_within_deadline(self, tx_hash, deadline):
        """Query CKB get_transaction with monotonic deadline and try_count=1."""
        ckb_client = self.node.getClient()
        original_deadline = ckb_client.deadline
        original_try_count = ckb_client.try_count
        ckb_client.deadline = deadline
        ckb_client.try_count = 1
        try:
            return ckb_client.get_transaction(tx_hash)
        finally:
            ckb_client.deadline = original_deadline
            ckb_client.try_count = original_try_count

    def _wait_tx_in_mempool(self, tx_hash, timeout=30):
        """Poll CKB RPC with bounded deadline until tx_hash enters pending/proposed."""
        deadline = time.monotonic() + timeout
        while True:
            tx_info = self._get_ckb_transaction_within_deadline(tx_hash, deadline)
            status = (tx_info.get("tx_status") or {}).get("status")
            if status in ("pending", "proposed"):
                return tx_info
            assert status != "committed", tx_info
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"funding tx {tx_hash} did not enter tx pool within {timeout}s: "
                    f"{tx_info}"
                )
            time.sleep(min(0.5, remaining))

    def _wait_peer_disconnected(self, fiber, peer_pubkey, timeout=15):
        """Wait until peer_pubkey disappears from fiber's list_peers."""
        deadline = time.monotonic() + timeout
        last_peers = []
        while True:
            last_peers = self._call_within_deadline(
                fiber.get_client(),
                "list_peers",
                [],
                deadline,
                "peer(disconnect list_peers)",
            )["peers"]
            if all(peer["pubkey"] != peer_pubkey for peer in last_peers):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"peer {peer_pubkey} still connected after {timeout}s: {last_peers}"
                )
            time.sleep(min(0.5, remaining))

    def _assert_single_cell_second_open_rejected(
        self,
        opener_client,
        hub_client,
        opener_pubkey,
        hub_pubkey,
        opener_shutdown_script,
        ext_script,
        existing_channel_id,
        hub_label="hub(B)",
    ):
        """Assert a second open against a busy single-cell hub fails with cell shortage."""
        with pytest.raises(Exception) as exc_info_b:
            opener_client.call(
                "open_channel_with_external_funding",
                [
                    {
                        "pubkey": hub_pubkey,
                        "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                        "public": True,
                        "shutdown_script": opener_shutdown_script,
                        "funding_lock_script": ext_script,
                    }
                ],
            )
        error_b = exc_info_b.value.args[0]
        assert "Funding failed" in error_b or "TxAbort" in error_b, error_b
        channel_b_match = re.search(r"Hash256\((0x[0-9a-f]{64})\)", error_b)
        assert channel_b_match is not None, error_b
        channel_id_b = channel_b_match.group(1)
        assert channel_id_b != existing_channel_id, (existing_channel_id, channel_id_b)

        deadline_b = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        self._wait_channel_absent_within_deadline(
            hub_client, opener_pubkey, channel_id_b, deadline_b, hub_label
        )
        hub_failed_b = self._wait_only_pending_failed_record(
            hub_client, opener_pubkey, channel_id_b, deadline_b, hub_label
        )
        assert hub_failed_b["channel_outpoint"] is None, hub_failed_b
        assert "FUNDING_ABORTED" in (
            hub_failed_b["state"].get("state_flags") or ""
        ), hub_failed_b
        hub_b_detail = hub_failed_b["failure_detail"].lower()
        assert "fund channel" in hub_b_detail and (
            "insufficient cells" in hub_b_detail
            or "capacitynotenough" in hub_b_detail
            or "capacity not enough" in hub_b_detail
            or "not enough capacity" in hub_b_detail
        ), hub_failed_b

    def _assert_abandoned_local_record(
        self, label, client, peer_pubkey, channel_id, deadline
    ):
        """Assert one node removes channel_id and records local abandonment."""
        self._wait_channel_absent_within_deadline(
            client, peer_pubkey, channel_id, deadline, label
        )
        record = self._wait_only_pending_failed_record(
            client, peer_pubkey, channel_id, deadline, label
        )
        detail = record["failure_detail"]
        assert record["channel_outpoint"] is None, record
        assert "FUNDING_ABORTED" in (record["state"].get("state_flags") or ""), record
        assert "Channel was abandoned" in detail, record
        assert "Channel abandoned" not in detail, record

    def test_external_funding_does_not_progress_before_signed_submit(self):
        context = self._open_external_funding_channel(
            funding_amount=EXTERNAL_FUNDING_AMOUNT,
            public=True,
        )

        self.fiber1.connect_peer(self.fiber2)
        channel = self._wait_until_channel_condition(
            self.fiber1.get_client(),
            self.fiber2.get_pubkey(),
            context["channel_id"],
            lambda ch: ch["state"]["state_name"]
            in ("AwaitingExternalFunding", "NegotiatingFunding", "SigningCommitment"),
            timeout=20,
        )
        state = channel["state"]
        name = state["state_name"]
        flags = state.get("state_flags") or ""
        assert (
            name == "AwaitingExternalFunding"
            or (name == "NegotiatingFunding" and "AWAITING_EXTERNAL_FUNDING" in flags)
            or (
                name == "SigningCommitment"
                and "OUR_COMMITMENT_SIGNED_SENT" in flags
                and "THEIR_COMMITMENT_SIGNED_SENT" in flags
            )
        ), state

        pending = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey(), "only_pending": True}
        )["channels"]
        assert any(ch["channel_id"] == context["channel_id"] for ch in pending)

    def test_external_funding_submit_then_restart_reaches_ready(self):
        context = self._open_sign_submit_external_channel(
            funding_amount=EXTERNAL_FUNDING_AMOUNT,
            public=True,
        )

        self.fiber1.stop()
        self.fiber1.start(fnn_log_level=self.fnn_log_level)
        self.fiber1.connect_peer(self.fiber2)

        self._wait_both_channel_ready(context["channel_id"], timeout=180)

    def test_external_funding_uses_external_wallet_and_remains_payable(self):
        context = self._open_sign_submit_external_channel(
            funding_amount=EXTERNAL_FUNDING_AMOUNT,
            public=True,
        )
        self._wait_both_channel_ready(context["channel_id"], timeout=180)

        payment_hash = self.send_payment(self.fiber1, self.fiber2, 1 * 100000000)
        payment = self.fiber1.get_client().get_payment({"payment_hash": payment_hash})
        assert payment["status"] == "Success"

        external_lock_script = context["external_lock_script"]
        assert external_lock_script != self.get_account_script(
            self.fiber1.account_private
        )

    # TEST-MAP: ABANDON-01
    def test_opener_abandon_releases_single_cell_hub_for_reopen(self):
        """
        拓扑：opener(CURRENT_DEV) --外部出资公有通道(200 CKB)--> hub(CURRENT_DEV, 单枚 180 CKB Cell)

        1. 准备长外部出资超时（3600s）的发起方、单 Cell（180 CKB）接收方并记录其唯一 out_point，提前为 A/B/C/D 四个外部钱包充值备妥。
        2. 发起方开外部出资通道 A 达 SigningCommitment（核对输入引用该唯一 Cell）；不放弃 A 即试开通道 B，按 B 的真实 channel_id 等 Hub 清理后确认其落盘为选币不足失败且 A 仍停在 SigningCommitment。
        3. 发起方放弃通道 A，在同一 30 秒单调时钟预算内完成双端清理、空 channel_outpoint 与落盘原因核对、拒绝 A 旧交易提交、验证接收方重复调用 abandon_channel 报错，并立即复开通道 C 复用同一枚 Hub Cell。
        4. 等待通道 C 达 SigningCommitment 后再次放弃，在同一 30 秒单调时钟预算内完成双端清理、拒绝 C 旧交易提交、验证接收方重复调用 abandon_channel 报错，并立即复开通道 D 复用同一枚 Hub Cell。
        5. 提交通道 D 的签名交易并出块至双端 ChannelReady，发起 1 CKB 直连付款并等待双端 TLC 结清核对余额精确变化 -1 / +1 CKB。
        """
        # 1. 准备长超时发起方、单 Cell（180 CKB）接收方（记录唯一 out_point）及 A/B/C/D 外部钱包。
        opener = self.fiber1
        self._restart_with_long_external_funding_timeout(opener)
        hub, hub_cell_outpoint = self._prepare_single_cell_hub()

        ext_key_a = self.generate_account(1000)
        ext_key_b = self.generate_account(1000)
        ext_key_c = self.generate_account(1000)
        ext_key_d = self.generate_account(1000)
        ext_script_a = self.get_account_script(ext_key_a)
        ext_script_b = self.get_account_script(ext_key_b)
        ext_script_c = self.get_account_script(ext_key_c)
        ext_script_d = self.get_account_script(ext_key_d)

        opener.connect_peer(hub)

        opener_client = opener.get_client()
        hub_client = hub.get_client()
        opener_pubkey = opener.get_pubkey()
        hub_pubkey = hub.get_pubkey()
        opener_shutdown_script = self.get_account_script(opener.account_private)

        # 2. 开通外部出资通道 A 达 SigningCommitment（确认占用 Hub 唯一 Cell），未放弃 A 即试开 B 并按 B 的精确 channel_id 核对 Hub 选币不足落盘。
        open_a = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_a,
                }
            ],
        )
        channel_id_a = open_a["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_a["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_a["unsigned_funding_tx"]["inputs"])
        signed_tx_a = self._sign_external_funding_tx(
            open_a["unsigned_funding_tx"], ext_key_a
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )

        self._assert_single_cell_second_open_rejected(
            opener_client,
            hub_client,
            opener_pubkey,
            hub_pubkey,
            opener_shutdown_script,
            ext_script_b,
            channel_id_a,
            hub_label="hub(B)",
        )
        assert (
            self._get_channel_by_id(opener_client, hub_pubkey, channel_id_a)["state"][
                "state_name"
            ]
            == "SigningCommitment"
        )
        assert (
            self._get_channel_by_id(hub_client, opener_pubkey, channel_id_a)["state"][
                "state_name"
            ]
            == "SigningCommitment"
        )

        # 3. 发起方放弃通道 A，在同一 30 秒预算内完成双端清理、空 outpoint、落盘原因核对、拒收 A 旧交易、接收方重复放弃报错并立即复开通道 C 复用同一枚 Hub Cell。
        abandon_resp_a = opener_client.abandon_channel({"channel_id": channel_id_a})
        deadline_a = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_resp_a is None or abandon_resp_a == {}
        self._assert_abandoned_pair_records(
            "opener",
            opener_client,
            opener_pubkey,
            "hub",
            hub_client,
            hub_pubkey,
            channel_id_a,
            deadline_a,
        )
        submit_err_a = self._call_expect_error_within_deadline(
            opener_client,
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_a, "signed_funding_tx": signed_tx_a}],
            deadline_a,
            "opener(submit A)",
        )
        assert (
            f"Channel not found error: Hash256({channel_id_a})" in submit_err_a
        ), submit_err_a
        hub_repeat_err_a = self._call_expect_error_within_deadline(
            hub_client,
            "abandon_channel",
            [{"channel_id": channel_id_a}],
            deadline_a,
            "hub(repeat abandon A)",
        )
        assert hub_repeat_err_a

        open_c = self._call_within_deadline(
            opener_client,
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_c,
                }
            ],
            deadline_a,
            "opener(reopen C)",
        )
        channel_id_c = open_c["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_c["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_c["unsigned_funding_tx"]["inputs"])

        # 4. 等待通道 C 达 SigningCommitment 后再次放弃，在同一 30 秒预算内完成双端清理、拒收 C 旧交易、接收方重复放弃报错并立即复开通道 D 复用同一枚 Hub Cell。
        signed_tx_c = self._sign_external_funding_tx(
            open_c["unsigned_funding_tx"], ext_key_c
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "SigningCommitment", 30, channel_id=channel_id_c
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "SigningCommitment", 30, channel_id=channel_id_c
        )

        abandon_resp_c = opener_client.abandon_channel({"channel_id": channel_id_c})
        deadline_c = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_resp_c is None or abandon_resp_c == {}
        self._assert_abandoned_pair_records(
            "opener",
            opener_client,
            opener_pubkey,
            "hub",
            hub_client,
            hub_pubkey,
            channel_id_c,
            deadline_c,
        )
        submit_err_c = self._call_expect_error_within_deadline(
            opener_client,
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_c, "signed_funding_tx": signed_tx_c}],
            deadline_c,
            "opener(submit C)",
        )
        assert (
            f"Channel not found error: Hash256({channel_id_c})" in submit_err_c
        ), submit_err_c
        hub_repeat_err_c = self._call_expect_error_within_deadline(
            hub_client,
            "abandon_channel",
            [{"channel_id": channel_id_c}],
            deadline_c,
            "hub(repeat abandon C)",
        )
        assert hub_repeat_err_c

        open_d = self._call_within_deadline(
            opener_client,
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_d,
                }
            ],
            deadline_c,
            "opener(reopen D)",
        )
        channel_id_d = open_d["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_d["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_d["unsigned_funding_tx"]["inputs"])

        # 5. 提交通道 D 的签名交易并出块至双端 ChannelReady，付 1 CKB 并核对双端 TLC 结清与余额守恒。
        signed_tx_d = self._sign_external_funding_tx(
            open_d["unsigned_funding_tx"], ext_key_d
        )
        submit_d = opener_client.call(
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_d, "signed_funding_tx": signed_tx_d}],
        )
        self.Miner.miner_until_tx_committed(
            self.node, submit_d["funding_tx_hash"], True
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "ChannelReady", 120, channel_id=channel_id_d
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "ChannelReady", 120, channel_id=channel_id_d
        )

        before_opener = int(
            self._get_channel_by_id(opener_client, hub_pubkey, channel_id_d)[
                "local_balance"
            ],
            16,
        )
        before_hub = int(
            self._get_channel_by_id(hub_client, opener_pubkey, channel_id_d)[
                "local_balance"
            ],
            16,
        )
        payment = opener_client.send_payment(
            {
                "target_pubkey": hub_pubkey,
                "amount": hex(PAYMENT_AMOUNT),
                "keysend": True,
            }
        )
        self.wait_payment_state(opener, payment["payment_hash"], "Success", 120)

        self.wait_channel_tlcs_settled(
            opener,
            channel_id_d,
            timeout=30,
            expected_local_balance=before_opener - PAYMENT_AMOUNT,
        )
        self.wait_channel_tlcs_settled(
            hub,
            channel_id_d,
            timeout=30,
            expected_local_balance=before_hub + PAYMENT_AMOUNT,
        )

    # TEST-MAP: ABANDON-02
    def test_receiver_abandon_notifies_opener_and_releases_single_cell(self):
        """
        拓扑：opener(CURRENT_DEV) --外部出资公有通道(200 CKB)--> hub(CURRENT_DEV, 单枚 180 CKB Cell)

        1. 准备长外部出资超时（3600s）的发起方与单 Cell（180 CKB）接收方，记录唯一 out_point 并预备 A/B 外部钱包。
        2. 发起方开外部出资通道 A 达 SigningCommitment（核对占用该唯一 Cell）并预先签名旧交易（未提交）。
        3. 接收方调用 abandon_channel，在同一 30 秒单调时钟预算内验证双端清理、空 outpoint、落盘原因（接收方 "Channel was abandoned"、发起方 "Channel abandoned"）、发起方提交旧交易被拒且重复调用 abandon_channel 报错，并立即复开通道 B 复用同一枚 Hub Cell。
        4. 提交复开通道 B 的签名交易并出块，验证双端达到 ChannelReady。
        """
        # 1. 准备长超时发起方、单 Cell（180 CKB）接收方及 A/B 外部钱包。
        opener = self.fiber1
        self._restart_with_long_external_funding_timeout(opener)
        hub, hub_cell_outpoint = self._prepare_single_cell_hub()
        ext_key_a = self.generate_account(1000)
        ext_key_b = self.generate_account(1000)
        ext_script_a = self.get_account_script(ext_key_a)
        ext_script_b = self.get_account_script(ext_key_b)
        opener.connect_peer(hub)

        opener_client = opener.get_client()
        hub_client = hub.get_client()
        opener_pubkey = opener.get_pubkey()
        hub_pubkey = hub.get_pubkey()
        opener_shutdown_script = self.get_account_script(opener.account_private)

        # 2. 开通通道 A 达 SigningCommitment，确认占用唯一 Hub Cell 并预签旧交易。
        open_a = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_a,
                }
            ],
        )
        channel_id_a = open_a["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_a["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_a["unsigned_funding_tx"]["inputs"])
        signed_tx_a = self._sign_external_funding_tx(
            open_a["unsigned_funding_tx"], ext_key_a
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )

        # 3. 接收方放弃通道 A，在同一 30 秒预算内完成双端清理与落盘核对、旧交易被拒、发起方重复放弃报错及复开通道 B 复用同一 Hub Cell。
        abandon_resp = hub_client.abandon_channel({"channel_id": channel_id_a})
        deadline = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_resp is None or abandon_resp == {}
        self._assert_abandoned_pair_records(
            "hub",
            hub_client,
            hub_pubkey,
            "opener",
            opener_client,
            opener_pubkey,
            channel_id_a,
            deadline,
        )
        submit_err_a = self._call_expect_error_within_deadline(
            opener_client,
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_a, "signed_funding_tx": signed_tx_a}],
            deadline,
            "opener(submit A)",
        )
        assert (
            f"Channel not found error: Hash256({channel_id_a})" in submit_err_a
        ), submit_err_a
        opener_repeat_err_a = self._call_expect_error_within_deadline(
            opener_client,
            "abandon_channel",
            [{"channel_id": channel_id_a}],
            deadline,
            "opener(repeat abandon A)",
        )
        assert opener_repeat_err_a

        open_b = self._call_within_deadline(
            opener_client,
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_b,
                }
            ],
            deadline,
            "opener(reopen B)",
        )
        channel_id_b = open_b["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_b["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_b["unsigned_funding_tx"]["inputs"])

        # 4. 提交通道 B 的签名交易并出块，验证双端达 ChannelReady。
        signed_tx_b = self._sign_external_funding_tx(
            open_b["unsigned_funding_tx"], ext_key_b
        )
        submit_b = opener_client.call(
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_b, "signed_funding_tx": signed_tx_b}],
        )
        self.Miner.miner_until_tx_committed(
            self.node, submit_b["funding_tx_hash"], True
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )

    # TEST-MAP: ABANDON-03
    def test_abandon_isolates_ready_channel_and_other_opener_on_hub(self):
        """
        拓扑：opener_a(CURRENT_DEV) --常规通道 + 外部出资通道--> hub_b(多 Cell) <--外部出资通道-- opener_c(CURRENT_DEV)

        1. 准备多 Cell 钱包的 Hub B 及发起方 A、C（均配置长外部出资超时 3600s），先建立 A-B 常规通道至 ChannelReady 并记录双端余额。
        2. A 与 C 分别向 Hub B 发起外部出资开通道并均进入 SigningCommitment（预先签名 C 的交易）。
        3. A 放弃其待提交通道，在 30 秒预算内验证仅 A 的待提交通道双端中止清理（B 落盘 "Channel abandoned"），而 A-B 常规通道仍为 ChannelReady 且余额未变、C-B 通道仍停在 SigningCommitment。
        4. 暂停后台 miner 并由 C 提交签名交易使其停在交易池（B 进入 AwaitingChannelReady、交易未确认）；在 C 出资待确认窗口内并发发起 A 经原常规通道直连付 B 1 CKB，等待双端 TLC 结清并核对余额精确变化 -1 / +1 CKB，同时确认 C 交易仍未上链。
        5. 恢复出块确认 C 的出资交易，验证 C-B 外部出资通道双端达到 ChannelReady。
        """
        # 1. 准备多 Cell Hub B 与发起方 A、C，建立 A-B 健康常规通道并记录初始余额。
        opener_a = self.fiber1
        hub_b = self.fiber2
        self.faucet(hub_b.account_private, 500)
        self.faucet(hub_b.account_private, 500)
        self._restart_with_long_external_funding_timeout(opener_a)
        self._restart_with_long_external_funding_timeout(hub_b)

        opener_c = self.start_new_fiber(
            self.generate_account(1000), fiber_version=self.fiber_version
        )
        self._restart_with_long_external_funding_timeout(opener_c)
        opener_a.connect_peer(hub_b)
        opener_c.connect_peer(hub_b)

        ext_key_a = self.generate_account(1000)
        ext_key_c = self.generate_account(1000)
        ext_script_a = self.get_account_script(ext_key_a)
        ext_script_c = self.get_account_script(ext_key_c)

        ready_channel_id = self.open_channel(opener_a, hub_b, 200 * CKB, 200 * CKB)
        opener_a_client = opener_a.get_client()
        hub_b_client = hub_b.get_client()
        opener_c_client = opener_c.get_client()
        opener_a_pubkey = opener_a.get_pubkey()
        hub_b_pubkey = hub_b.get_pubkey()
        opener_c_pubkey = opener_c.get_pubkey()

        self.wait_for_channel_state(
            opener_a_client,
            hub_b_pubkey,
            "ChannelReady",
            120,
            channel_id=ready_channel_id,
        )
        self.wait_for_channel_state(
            hub_b_client,
            opener_a_pubkey,
            "ChannelReady",
            120,
            channel_id=ready_channel_id,
        )
        before_a_balance = int(
            self._get_channel_by_id(opener_a_client, hub_b_pubkey, ready_channel_id)[
                "local_balance"
            ],
            16,
        )
        before_b_balance = int(
            self._get_channel_by_id(hub_b_client, opener_a_pubkey, ready_channel_id)[
                "local_balance"
            ],
            16,
        )

        # 2. A 与 C 分别向 Hub B 开外部出资通道进入 SigningCommitment（预签 C 交易）。
        open_a = opener_a_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_b_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": self.get_account_script(
                        opener_a.account_private
                    ),
                    "funding_lock_script": ext_script_a,
                }
            ],
        )
        pending_a_id = open_a["channel_id"]
        self.wait_for_channel_state(
            opener_a_client,
            hub_b_pubkey,
            "SigningCommitment",
            30,
            channel_id=pending_a_id,
        )
        self.wait_for_channel_state(
            hub_b_client,
            opener_a_pubkey,
            "SigningCommitment",
            30,
            channel_id=pending_a_id,
        )

        open_c = opener_c_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_b_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": self.get_account_script(
                        opener_c.account_private
                    ),
                    "funding_lock_script": ext_script_c,
                }
            ],
        )
        pending_c_id = open_c["channel_id"]
        signed_tx_c = self._sign_external_funding_tx(
            open_c["unsigned_funding_tx"], ext_key_c
        )
        self.wait_for_channel_state(
            opener_c_client,
            hub_b_pubkey,
            "SigningCommitment",
            30,
            channel_id=pending_c_id,
        )
        self.wait_for_channel_state(
            hub_b_client,
            opener_c_pubkey,
            "SigningCommitment",
            30,
            channel_id=pending_c_id,
        )

        # 3. A 放弃待提交通道，验证仅 A 的待提交通道双端清理，A-B 原通道与 C-B 待提交通道均不受影响。
        abandon_resp = opener_a_client.abandon_channel({"channel_id": pending_a_id})
        deadline = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_resp is None or abandon_resp == {}
        self._assert_abandoned_pair_records(
            "opener_a",
            opener_a_client,
            opener_a_pubkey,
            "hub_b",
            hub_b_client,
            hub_b_pubkey,
            pending_a_id,
            deadline,
        )

        ready_on_a = self._get_channel_by_id(
            opener_a_client, hub_b_pubkey, ready_channel_id
        )
        ready_on_b = self._get_channel_by_id(
            hub_b_client, opener_a_pubkey, ready_channel_id
        )
        assert ready_on_a["state"]["state_name"] == "ChannelReady", ready_on_a
        assert ready_on_b["state"]["state_name"] == "ChannelReady", ready_on_b
        assert int(ready_on_a["local_balance"], 16) == before_a_balance
        assert int(ready_on_b["local_balance"], 16) == before_b_balance

        assert (
            self._get_channel_by_id(opener_c_client, hub_b_pubkey, pending_c_id)[
                "state"
            ]["state_name"]
            == "SigningCommitment"
        )
        assert (
            self._get_channel_by_id(hub_b_client, opener_c_pubkey, pending_c_id)[
                "state"
            ]["state_name"]
            == "SigningCommitment"
        )

        # 4. 暂停 miner 让 C 提交交易停在交易池未确认，在并发窗口内完成 A->B 1 CKB 付款并核对双端余额守恒。
        self.node.stop_miner()
        try:
            submit_c = opener_c_client.call(
                "submit_signed_funding_tx",
                [{"channel_id": pending_c_id, "signed_funding_tx": signed_tx_c}],
            )
            funding_tx_hash_c = submit_c["funding_tx_hash"]
            self.wait_for_channel_state(
                hub_b_client,
                opener_c_pubkey,
                "AwaitingChannelReady",
                30,
                channel_id=pending_c_id,
            )
            self._wait_tx_in_mempool(funding_tx_hash_c, timeout=30)

            payment = opener_a_client.send_payment(
                {
                    "target_pubkey": hub_b_pubkey,
                    "amount": hex(PAYMENT_AMOUNT),
                    "keysend": True,
                }
            )
            self.wait_payment_state(opener_a, payment["payment_hash"], "Success", 120)
            self.wait_channel_tlcs_settled(
                opener_a,
                ready_channel_id,
                timeout=30,
                expected_local_balance=before_a_balance - PAYMENT_AMOUNT,
            )
            self.wait_channel_tlcs_settled(
                hub_b,
                ready_channel_id,
                timeout=30,
                expected_local_balance=before_b_balance + PAYMENT_AMOUNT,
            )

            tx_c_after_payment = self._get_ckb_transaction_within_deadline(
                funding_tx_hash_c, time.monotonic() + 10
            )
            assert tx_c_after_payment["tx_status"]["status"] in (
                "pending",
                "proposed",
            ), tx_c_after_payment
        finally:
            self.node.start_miner()

        # 5. 恢复出块确认 C 的出资交易，验证 C-B 外部出资通道双端达到 ChannelReady。
        self.Miner.miner_until_tx_committed(self.node, funding_tx_hash_c, True)
        self.wait_for_channel_state(
            opener_c_client, hub_b_pubkey, "ChannelReady", 120, channel_id=pending_c_id
        )
        self.wait_for_channel_state(
            hub_b_client, opener_c_pubkey, "ChannelReady", 120, channel_id=pending_c_id
        )

    # TEST-MAP: ABANDON-04
    def test_offline_opener_abandon_and_receiver_manual_cleanup_on_reconnect(self):
        """
        拓扑：opener(CURRENT_DEV) <--出站连接-- receiver(start_new_fiber, CURRENT_DEV)

        1. 启动从未被发起方主动连入的新接收方并由接收方出站连向发起方（双端均设长外部出资超时 3600s），预备 A/B 外部钱包。
        2. 发起方开外部出资通道 A 达 SigningCommitment 并预签旧交易。
        3. 停止接收方并确认发起方观察到对端离线；离线期间发起方调用 abandon_channel，在 30 秒预算内验证不卡死、本地清理落盘 "Channel was abandoned" 且旧交易提交被拒。
        4. 重启接收方并出站重连发起方，验证残留通道 A 仍停在 SigningCommitment 且未误完成；接收方手动调用 abandon_channel 独立清理后，确认双端仍保持连通不断连、不封禁。
        5. 新开外部出资通道 B 签名提交并出块至双端 ChannelReady。
        """
        # 1. 启动新接收方并由接收方以 save=False 出站连向发起方，双端配置长外部出资超时并预备 A/B 外部钱包。
        opener = self.fiber1
        self._restart_with_long_external_funding_timeout(opener)
        receiver = self.start_new_fiber(
            self.generate_account(1000), fiber_version=self.fiber_version
        )
        self._restart_with_long_external_funding_timeout(receiver)
        self._connect_peer_without_save(receiver, opener)

        ext_key_a = self.generate_account(1000)
        ext_key_b = self.generate_account(1000)
        ext_script_a = self.get_account_script(ext_key_a)
        ext_script_b = self.get_account_script(ext_key_b)

        opener_client = opener.get_client()
        receiver_client = receiver.get_client()
        opener_pubkey = opener.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()
        opener_shutdown_script = self.get_account_script(opener.account_private)

        # 2. 开通通道 A 达 SigningCommitment 并预签旧交易。
        open_a = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": receiver_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_a,
                }
            ],
        )
        channel_id_a = open_a["channel_id"]
        signed_tx_a = self._sign_external_funding_tx(
            open_a["unsigned_funding_tx"], ext_key_a
        )
        self.wait_for_channel_state(
            opener_client,
            receiver_pubkey,
            "SigningCommitment",
            30,
            channel_id=channel_id_a,
        )
        self.wait_for_channel_state(
            receiver_client,
            opener_pubkey,
            "SigningCommitment",
            30,
            channel_id=channel_id_a,
        )

        # 3. 停接收方待发起方确认对端离线后，离线放弃通道 A，验证 30 秒内清理落盘且旧交易被拒。
        receiver.stop()
        self._wait_peer_disconnected(opener, receiver_pubkey, timeout=15)

        deadline_opener = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        abandon_resp = self._call_within_deadline(
            opener_client,
            "abandon_channel",
            [{"channel_id": channel_id_a}],
            deadline_opener,
            "opener(offline abandon)",
        )
        assert abandon_resp is None or abandon_resp == {}
        self._assert_abandoned_local_record(
            "opener", opener_client, receiver_pubkey, channel_id_a, deadline_opener
        )
        submit_err_a = self._call_expect_error_within_deadline(
            opener_client,
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_a, "signed_funding_tx": signed_tx_a}],
            deadline_opener,
            "opener(submit A offline)",
        )
        assert (
            f"Channel not found error: Hash256({channel_id_a})" in submit_err_a
        ), submit_err_a

        # 4. 重启接收方并以 save=False 出站重连，核对残留通道仍停 SigningCommitment，手动放弃独立清理后原会话持续不中断。
        receiver.start(fnn_log_level=self.fnn_log_level)
        reconnected_session = self._connect_peer_without_save(receiver, opener)
        self._assert_peer_session_uninterrupted(receiver, opener, reconnected_session)

        residual = self._get_channel_by_id(receiver_client, opener_pubkey, channel_id_a)
        assert residual["state"]["state_name"] == "SigningCommitment", residual
        assert (
            self._find_channel_by_id(
                opener_client, receiver_pubkey, channel_id_a, include_closed=True
            )
            is None
        )

        deadline_receiver = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        receiver_abandon = self._call_within_deadline(
            receiver_client,
            "abandon_channel",
            [{"channel_id": channel_id_a}],
            deadline_receiver,
            "receiver(manual abandon)",
        )
        assert receiver_abandon is None or receiver_abandon == {}
        self._assert_abandoned_local_record(
            "receiver",
            receiver_client,
            opener_pubkey,
            channel_id_a,
            deadline_receiver,
        )
        self._assert_peer_session_uninterrupted(receiver, opener, reconnected_session)

        # 5. 新开外部出资通道 B 签名提交并出块至双端 ChannelReady。
        open_b = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": receiver_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_b,
                }
            ],
        )
        channel_id_b = open_b["channel_id"]
        signed_tx_b = self._sign_external_funding_tx(
            open_b["unsigned_funding_tx"], ext_key_b
        )
        submit_b = opener_client.call(
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_b, "signed_funding_tx": signed_tx_b}],
        )
        self.Miner.miner_until_tx_committed(
            self.node, submit_b["funding_tx_hash"], True
        )
        self.wait_for_channel_state(
            opener_client, receiver_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )
        self.wait_for_channel_state(
            receiver_client, opener_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )

    # TEST-MAP: ABANDON-06
    def test_abandon_rejected_after_external_funding_tx_submitted(self):
        """
        拓扑：opener(CURRENT_DEV) --外部出资公有通道(200 CKB)--> receiver(CURRENT_DEV)

        1. 配置双端长外部出资超时（3600s），开外部出资通道进入 SigningCommitment 并预签出资交易。
        2. 显式暂停后台 CKB miner，提交签名外部出资交易使其停在交易池未确认，等待双端进入 AwaitingChannelReady 并记录双方 state 与 channel_outpoint。
        3. 确认交易仍未上链确认期间，先后在发起方与接收方调用 abandon_channel，断言双端均按各自不可放弃规则报错拒绝，且双方 state 与 channel_outpoint 完全保持不变。
        4. 恢复出块确认出资交易达到确认深度，验证双端通道正常达到 ChannelReady。
        """
        # 1. 配置双端长超时，开通外部出资通道至 SigningCommitment 并预签出资交易。
        opener = self.fiber1
        receiver = self.fiber2
        self._restart_with_long_external_funding_timeout(opener)
        self._restart_with_long_external_funding_timeout(receiver)
        opener.connect_peer(receiver)

        ext_key = self.generate_account(1000)
        ext_script = self.get_account_script(ext_key)
        opener_client = opener.get_client()
        receiver_client = receiver.get_client()
        opener_pubkey = opener.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()

        open_res = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": receiver_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": self.get_account_script(opener.account_private),
                    "funding_lock_script": ext_script,
                }
            ],
        )
        channel_id = open_res["channel_id"]
        signed_tx = self._sign_external_funding_tx(
            open_res["unsigned_funding_tx"], ext_key
        )
        self.wait_for_channel_state(
            opener_client,
            receiver_pubkey,
            "SigningCommitment",
            30,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            receiver_client,
            opener_pubkey,
            "SigningCommitment",
            30,
            channel_id=channel_id,
        )

        # 2. 暂停后台 miner 并提交签名交易停在交易池，等双端进入 AwaitingChannelReady、交易入池未确认并记录双端状态与 channel_outpoint。
        self.node.stop_miner()
        try:
            submit_res = opener_client.call(
                "submit_signed_funding_tx",
                [{"channel_id": channel_id, "signed_funding_tx": signed_tx}],
            )
            funding_tx_hash = submit_res["funding_tx_hash"]

            self.wait_for_channel_state(
                opener_client,
                receiver_pubkey,
                "AwaitingChannelReady",
                30,
                channel_id=channel_id,
            )
            self.wait_for_channel_state(
                receiver_client,
                opener_pubkey,
                "AwaitingChannelReady",
                30,
                channel_id=channel_id,
            )
            self._wait_tx_in_mempool(funding_tx_hash, timeout=30)

            opener_before = self._get_channel_by_id(
                opener_client, receiver_pubkey, channel_id, include_closed=True
            )
            receiver_before = self._get_channel_by_id(
                receiver_client, opener_pubkey, channel_id, include_closed=True
            )
            assert (
                opener_before["state"]["state_name"] == "AwaitingChannelReady"
            ), opener_before
            assert (
                receiver_before["state"]["state_name"] == "AwaitingChannelReady"
            ), receiver_before
            assert opener_before["channel_outpoint"] is not None, opener_before
            assert (
                opener_before["channel_outpoint"] == receiver_before["channel_outpoint"]
            ), (opener_before, receiver_before)

            # 3. 确认出资交易仍未确认，双端分别调用 abandon_channel 均报错拒绝，且双端状态与 channel_outpoint 保持不变。
            with pytest.raises(Exception) as exc_opener:
                opener_client.abandon_channel({"channel_id": channel_id})
            opener_err = exc_opener.value.args[0]
            assert (
                "has released a signed external funding transaction and cannot be abandoned"
                in opener_err
            ), opener_err

            with pytest.raises(Exception) as exc_receiver:
                receiver_client.abandon_channel({"channel_id": channel_id})
            receiver_err = exc_receiver.value.args[0]
            assert "AwaitingChannelReady" in receiver_err, receiver_err
            assert (
                "cannot be abandoned, please shutdown the channel instead"
                in receiver_err
            ), receiver_err

            tx_info_after = self._get_ckb_transaction_within_deadline(
                funding_tx_hash, time.monotonic() + 10
            )
            assert tx_info_after["tx_status"]["status"] in (
                "pending",
                "proposed",
            ), tx_info_after

            opener_after = self._get_channel_by_id(
                opener_client, receiver_pubkey, channel_id, include_closed=True
            )
            receiver_after = self._get_channel_by_id(
                receiver_client, opener_pubkey, channel_id, include_closed=True
            )
            assert opener_after["state"] == opener_before["state"], (
                opener_before,
                opener_after,
            )
            assert (
                opener_after["channel_outpoint"] == opener_before["channel_outpoint"]
            ), (opener_before, opener_after)
            assert receiver_after["state"] == receiver_before["state"], (
                receiver_before,
                receiver_after,
            )
            assert (
                receiver_after["channel_outpoint"]
                == receiver_before["channel_outpoint"]
            ), (receiver_before, receiver_after)
        finally:
            self.node.start_miner()

        # 4. 恢复出块并确认出资交易达到确认深度，验证双端正常达到 ChannelReady。
        self.Miner.miner_until_tx_committed(self.node, funding_tx_hash, True)
        self.wait_for_channel_state(
            opener_client,
            receiver_pubkey,
            "ChannelReady",
            120,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            receiver_client,
            opener_pubkey,
            "ChannelReady",
            120,
            channel_id=channel_id,
        )

    # TEST-MAP: ABANDON-07
    def test_mixed_new_opener_abandon_releases_v0101_single_cell_hub(self):
        """
        拓扑：opener(CURRENT_DEV) --外部出资公有通道(200 CKB)--> hub(v0.10.1, 单枚 180 CKB Cell)

        1. 准备新版发起方与 v0.10.1 单 Cell（180 CKB）接收方（双端均设长超时 3600s），核对版本、唯一 Cell out_point 并预备 A/B/C 外部钱包。
        2. 开通通道 A 达 SigningCommitment（核对占用唯一 Hub Cell）；未放弃 A 即试开通道 B 作负向对照，核对 v0.10.1 Hub 落盘选币不足且 A 仍停在 SigningCommitment。
        3. 新版发起方调用 abandon_channel，在同一 30 秒单调时钟预算内验证双端清理、空 outpoint、落盘原因（新版 "Channel was abandoned"、v0.10.1 "Channel abandoned"）、不断连不封禁、拒绝 A 旧交易提交，并立即复开通道 C 复用同一枚 Hub Cell。
        4. 提交复开通道 C 的签名交易并出块，验证双端达到 ChannelReady。
        """
        # 1. 准备新版发起方与 v0.10.1 单 Cell 接收方，核对精确版本与唯一 out_point 并以 save=False 建立连接。
        opener = self.fiber1
        self._restart_with_long_external_funding_timeout(opener)
        hub, hub_cell_outpoint = self._prepare_single_cell_hub(
            fiber_version=FiberConfigPath.V0101_DEV
        )
        self._assert_mixed_versions(opener, hub)

        ext_key_a = self.generate_account(1000)
        ext_key_b = self.generate_account(1000)
        ext_key_c = self.generate_account(1000)
        ext_script_a = self.get_account_script(ext_key_a)
        ext_script_b = self.get_account_script(ext_key_b)
        ext_script_c = self.get_account_script(ext_key_c)
        peer_session = self._connect_peer_without_save(opener, hub)

        opener_client = opener.get_client()
        hub_client = hub.get_client()
        opener_pubkey = opener.get_pubkey()
        hub_pubkey = hub.get_pubkey()
        opener_shutdown_script = self.get_account_script(opener.account_private)

        # 2. 开通通道 A 达 SigningCommitment，未放弃 A 试开 B 验证单 Cell 占用负向对照。
        open_a = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_a,
                }
            ],
        )
        channel_id_a = open_a["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_a["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_a["unsigned_funding_tx"]["inputs"])
        signed_tx_a = self._sign_external_funding_tx(
            open_a["unsigned_funding_tx"], ext_key_a
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )

        self._assert_single_cell_second_open_rejected(
            opener_client,
            hub_client,
            opener_pubkey,
            hub_pubkey,
            opener_shutdown_script,
            ext_script_b,
            channel_id_a,
            hub_label="v0.10.1 hub(B)",
        )
        assert (
            self._get_channel_by_id(opener_client, hub_pubkey, channel_id_a)["state"][
                "state_name"
            ]
            == "SigningCommitment"
        )
        assert (
            self._get_channel_by_id(hub_client, opener_pubkey, channel_id_a)["state"][
                "state_name"
            ]
            == "SigningCommitment"
        )

        # 3. 新版发起方放弃通道 A，在同一 30 秒预算内验证 v0.10.1 平滑中止、不断连、旧交易被拒并复开 C 复用同一 Cell。
        abandon_resp = opener_client.abandon_channel({"channel_id": channel_id_a})
        deadline = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_resp is None or abandon_resp == {}
        self._assert_abandoned_pair_records(
            "opener(new)",
            opener_client,
            opener_pubkey,
            "hub(v0.10.1)",
            hub_client,
            hub_pubkey,
            channel_id_a,
            deadline,
        )

        submit_err_a = self._call_expect_error_within_deadline(
            opener_client,
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_a, "signed_funding_tx": signed_tx_a}],
            deadline,
            "opener(submit A)",
        )
        assert (
            f"Channel not found error: Hash256({channel_id_a})" in submit_err_a
        ), submit_err_a

        open_c = self._call_within_deadline(
            opener_client,
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_c,
                }
            ],
            deadline,
            "opener(reopen C)",
        )
        self._assert_peer_session_uninterrupted(opener, hub, peer_session)
        channel_id_c = open_c["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_c["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_c["unsigned_funding_tx"]["inputs"])

        # 4. 提交通道 C 的签名交易并出块，验证双端达 ChannelReady。
        signed_tx_c = self._sign_external_funding_tx(
            open_c["unsigned_funding_tx"], ext_key_c
        )
        submit_c = opener_client.call(
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_c, "signed_funding_tx": signed_tx_c}],
        )
        self.Miner.miner_until_tx_committed(
            self.node, submit_c["funding_tx_hash"], True
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "ChannelReady", 120, channel_id=channel_id_c
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "ChannelReady", 120, channel_id=channel_id_c
        )

    # TEST-MAP: ABANDON-08
    def test_mixed_new_receiver_abandon_notifies_v0101_opener(self):
        """
        拓扑：opener(v0.10.1) --外部出资公有通道(200 CKB)--> hub(CURRENT_DEV, 单枚 180 CKB Cell)

        1. 准备 v0.10.1 发起方与新版单 Cell（180 CKB）接收方（双端均设长超时 3600s），核对版本、唯一 Cell out_point 并预备 A/B 外部钱包。
        2. v0.10.1 发起方开通通道 A 达 SigningCommitment（核对占用唯一 Hub Cell）并预签旧交易。
        3. 新版接收方调用 abandon_channel，在同一 30 秒单调时钟预算内验证双端清理、空 outpoint、落盘原因（新版 "Channel was abandoned"、v0.10.1 "Channel abandoned"）、不断连不封禁、v0.10.1 提交旧交易被拒，并立即复开通道 B 复用同一枚 Hub Cell。
        4. v0.10.1 提交复开通道 B 的签名交易并出块，验证双端达到 ChannelReady。
        """
        # 1. 准备 v0.10.1 发起方与新版单 Cell 接收方，核对精确版本与唯一 out_point 并以 save=False 建立连接。
        opener = self.start_new_fiber(
            self.generate_account(1000), fiber_version=FiberConfigPath.V0101_DEV
        )
        self._restart_with_long_external_funding_timeout(opener)
        hub, hub_cell_outpoint = self._prepare_single_cell_hub()
        self._assert_mixed_versions(hub, opener)

        ext_key_a = self.generate_account(1000)
        ext_key_b = self.generate_account(1000)
        ext_script_a = self.get_account_script(ext_key_a)
        ext_script_b = self.get_account_script(ext_key_b)
        peer_session = self._connect_peer_without_save(opener, hub)

        opener_client = opener.get_client()
        hub_client = hub.get_client()
        opener_pubkey = opener.get_pubkey()
        hub_pubkey = hub.get_pubkey()
        opener_shutdown_script = self.get_account_script(opener.account_private)

        # 2. v0.10.1 发起方开通通道 A 达 SigningCommitment 并预签旧交易。
        open_a = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_a,
                }
            ],
        )
        channel_id_a = open_a["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_a["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_a["unsigned_funding_tx"]["inputs"])
        signed_tx_a = self._sign_external_funding_tx(
            open_a["unsigned_funding_tx"], ext_key_a
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )

        # 3. 新版接收方放弃通道 A，在同一 30 秒预算内验证 v0.10.1 平滑退出、不断连、旧交易被拒并复开 B 复用同一 Cell。
        abandon_resp = hub_client.abandon_channel({"channel_id": channel_id_a})
        deadline = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_resp is None or abandon_resp == {}
        self._assert_abandoned_pair_records(
            "hub(new)",
            hub_client,
            hub_pubkey,
            "opener(v0.10.1)",
            opener_client,
            opener_pubkey,
            channel_id_a,
            deadline,
        )

        submit_err_a = self._call_expect_error_within_deadline(
            opener_client,
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_a, "signed_funding_tx": signed_tx_a}],
            deadline,
            "opener(v0.10.1 submit A)",
        )
        assert (
            f"Channel not found error: Hash256({channel_id_a})" in submit_err_a
        ), submit_err_a

        open_b = self._call_within_deadline(
            opener_client,
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_b,
                }
            ],
            deadline,
            "opener(v0.10.1 reopen B)",
        )
        self._assert_peer_session_uninterrupted(opener, hub, peer_session)
        channel_id_b = open_b["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_b["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_b["unsigned_funding_tx"]["inputs"])

        # 4. 提交通道 B 的签名交易并出块，验证双端达 ChannelReady。
        signed_tx_b = self._sign_external_funding_tx(
            open_b["unsigned_funding_tx"], ext_key_b
        )
        submit_b = opener_client.call(
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_b, "signed_funding_tx": signed_tx_b}],
        )
        self.Miner.miner_until_tx_committed(
            self.node, submit_b["funding_tx_hash"], True
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "ChannelReady", 120, channel_id=channel_id_b
        )

    # TEST-MAP: ABANDON-09
    def test_mixed_v0101_opener_abandon_requires_new_receiver_manual_recovery(self):
        """
        拓扑：opener(v0.10.1) --外部出资公有通道(200 CKB)--> hub(CURRENT_DEV, 单枚 180 CKB Cell)

        1. 准备 v0.10.1 发起方与新版单 Cell（180 CKB）接收方（双端均设长超时 3600s），核对版本、唯一 Cell out_point 并预备 A/B/C 外部钱包。
        2. v0.10.1 发起方开通通道 A 达 SigningCommitment（核对占用唯一 Hub Cell）。
        3. v0.10.1 发起方调用 abandon_channel 并等旧版清理落盘；验证双端仍保持连通，新版接收方因旧版未发 TxAbort 仍滞留 SigningCommitment 且单 Cell 仍被占用（试开通道 B 落盘选币不足失败）。
        4. 新版接收方手动调用 abandon_channel，在 30 秒单调时钟预算内验证本地清理、不断连不封禁，并立即复开通道 C 复用同一枚 Hub Cell。
        5. v0.10.1 提交通道 C 的签名交易并出块，验证双端达到 ChannelReady。
        """
        # 1. 准备 v0.10.1 发起方与新版单 Cell 接收方，核对精确版本与唯一 out_point 并以 save=False 建立连接。
        opener = self.start_new_fiber(
            self.generate_account(1000), fiber_version=FiberConfigPath.V0101_DEV
        )
        self._restart_with_long_external_funding_timeout(opener)
        hub, hub_cell_outpoint = self._prepare_single_cell_hub()
        self._assert_mixed_versions(hub, opener)

        ext_key_a = self.generate_account(1000)
        ext_key_b = self.generate_account(1000)
        ext_key_c = self.generate_account(1000)
        ext_script_a = self.get_account_script(ext_key_a)
        ext_script_b = self.get_account_script(ext_key_b)
        ext_script_c = self.get_account_script(ext_key_c)
        peer_session = self._connect_peer_without_save(opener, hub)

        opener_client = opener.get_client()
        hub_client = hub.get_client()
        opener_pubkey = opener.get_pubkey()
        hub_pubkey = hub.get_pubkey()
        opener_shutdown_script = self.get_account_script(opener.account_private)

        # 2. v0.10.1 发起方开通通道 A 达 SigningCommitment（确认占用唯一 Hub Cell）。
        open_a = opener_client.call(
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_a,
                }
            ],
        )
        channel_id_a = open_a["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_a["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_a["unsigned_funding_tx"]["inputs"])
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "SigningCommitment", 30, channel_id=channel_id_a
        )

        # 3. v0.10.1 发起方放弃 A 并完成旧版清理；验证原 TCP 会话持续不中断，新版仍滞留 SigningCommitment 且单 Cell 仍被占用。
        abandon_opener = opener_client.abandon_channel({"channel_id": channel_id_a})
        deadline_opener = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_opener is None or abandon_opener == {}
        self._assert_abandoned_local_record(
            "opener(v0.10.1)", opener_client, hub_pubkey, channel_id_a, deadline_opener
        )
        self._assert_peer_session_uninterrupted(opener, hub, peer_session)

        assert (
            self._get_channel_by_id(hub_client, opener_pubkey, channel_id_a)["state"][
                "state_name"
            ]
            == "SigningCommitment"
        )
        self._assert_single_cell_second_open_rejected(
            opener_client,
            hub_client,
            opener_pubkey,
            hub_pubkey,
            opener_shutdown_script,
            ext_script_b,
            channel_id_a,
            hub_label="hub(new B while v0.10.1 abandoned A)",
        )
        assert (
            self._get_channel_by_id(hub_client, opener_pubkey, channel_id_a)["state"][
                "state_name"
            ]
            == "SigningCommitment"
        )

        # 4. 新版接收方手动放弃通道 A，在 30 秒预算内完成清理并复开 C 复用同一 Hub Cell，确认原会话持续不中断。
        abandon_hub = hub_client.abandon_channel({"channel_id": channel_id_a})
        deadline_hub = time.monotonic() + PEER_ABORT_POLL_TIMEOUT_SECONDS
        assert abandon_hub is None or abandon_hub == {}
        self._assert_abandoned_local_record(
            "hub(new manual)", hub_client, opener_pubkey, channel_id_a, deadline_hub
        )

        open_c = self._call_within_deadline(
            opener_client,
            "open_channel_with_external_funding",
            [
                {
                    "pubkey": hub_pubkey,
                    "funding_amount": hex(ABANDON_EXTERNAL_FUNDING_AMOUNT),
                    "public": True,
                    "shutdown_script": opener_shutdown_script,
                    "funding_lock_script": ext_script_c,
                }
            ],
            deadline_hub,
            "opener(v0.10.1 reopen C)",
        )
        self._assert_peer_session_uninterrupted(opener, hub, peer_session)
        channel_id_c = open_c["channel_id"]
        assert any(
            tx_input["previous_output"] == hub_cell_outpoint
            for tx_input in open_c["unsigned_funding_tx"]["inputs"]
        ), (hub_cell_outpoint, open_c["unsigned_funding_tx"]["inputs"])

        # 5. v0.10.1 提交通道 C 的签名交易并出块，验证双端达 ChannelReady。
        signed_tx_c = self._sign_external_funding_tx(
            open_c["unsigned_funding_tx"], ext_key_c
        )
        submit_c = opener_client.call(
            "submit_signed_funding_tx",
            [{"channel_id": channel_id_c, "signed_funding_tx": signed_tx_c}],
        )
        self.Miner.miner_until_tx_committed(
            self.node, submit_c["funding_tx_hash"], True
        )
        self.wait_for_channel_state(
            opener_client, hub_pubkey, "ChannelReady", 120, channel_id=channel_id_c
        )
        self.wait_for_channel_state(
            hub_client, opener_pubkey, "ChannelReady", 120, channel_id=channel_id_c
        )
