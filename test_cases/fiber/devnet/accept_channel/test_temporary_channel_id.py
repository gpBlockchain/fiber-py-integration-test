import time

import pytest

from framework.basic_fiber import FiberTest


class TestTemporaryChannelId(FiberTest):
    # FiberTest.debug = True
    start_fiber_config = {
        "fiber_open_channel_auto_accept_min_ckb_funding_amount": 10100000000
    }
    # 同一 pytest 进程内串行执行时按方法单调递增端口（32000-32499，低于 32768），
    # 避免 tentacle 0.7.8 在跨方法连跑或换序时撞上 TIME_WAIT（AddrInUse）。
    _port_offset = 0

    def setup_method(self, method):
        type(self)._port_offset += 10
        offset = type(self)._port_offset
        self.fiber1_rpc_port = 32000 + offset
        self.fiber1_p2p_port = 32200 + offset
        self.fiber2_rpc_port = 32001 + offset
        self.fiber2_p2p_port = 32201 + offset
        self.extra_fiber_rpc_port = 32002 + offset
        self.extra_fiber_p2p_port = 32202 + offset
        super().setup_method(method)

    def _call_within_deadline(self, client, method, params, deadline, role):
        """Invoke a Fiber RPC strictly bounded by the remaining monotonic deadline."""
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

    def _snapshot_peer_session(self, fiber_a, fiber_b, call_deadline=None):
        """Capture both peers' live list_peers session addresses with bounded RPC timeout."""
        pubkey_a = fiber_a.get_pubkey()
        pubkey_b = fiber_b.get_pubkey()
        deadline = (
            call_deadline if call_deadline is not None else time.monotonic() + 1.0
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
        self, fiber_a, fiber_b, expected_session, observe_seconds=2.0, interval=0.2
    ):
        """Sample both peers with bounded single-shot RPCs across observe_seconds."""
        end = time.monotonic() + observe_seconds
        samples = 0
        while True:
            sample_deadline = time.monotonic() + 1.0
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

    def test_temporary_channel_id_not_exist(self):
        """
        Test scenario where a temporary channel ID does not exist.

        Steps:
        1. Attempt to accept a channel with a non-existent temporary channel ID.
        2. Verify that the expected error message is raised.
        """

        # Step 1: Attempt to accept a channel with a non-existent temporary channel ID
        with pytest.raises(Exception) as exc_info:
            self.fiber2.get_client().accept_channel(
                {
                    "temporary_channel_id": "0x119fb7f26b72664b5cdfec9269591a6af1c9f111f47534b7bc7993413701599a",
                    "funding_amount": hex(100 * 100000000),
                }
            )

        # Step 2: Verify that the expected error message is raised
        expected_error_message = "No channel with temp id"
        assert expected_error_message in exc_info.value.args[0], (
            f"Expected substring '{expected_error_message}' "
            f"not found in actual string '{exc_info.value.args[0]}'"
        )

    def test_temporary_channel_id_again(self):
        """
        Test scenario where a temporary channel ID is used again.

        Steps:
        1. Get node information.
        2. Open a channel with a funding amount slightly less than the minimum auto-accept amount.
        3. Accept the channel with a specified funding amount.
        4. Verify the channel ID.
        5. Attempt to accept the channel again and verify the expected error message.
        """
        # Step 1: Get node information
        node_info = self.fiber1.get_client().node_info()
        open_channel_auto_accept_min_ckb_funding_amount = node_info[
            "open_channel_auto_accept_min_ckb_funding_amount"
        ]

        # Step 2: Open a channel with a funding amount slightly less than the minimum auto-accept amount
        temporary_channel = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(
                    int(open_channel_auto_accept_min_ckb_funding_amount, 16) - 1
                ),
                "public": True,
            }
        )
        time.sleep(1)

        # Step 3: Accept the channel with a specified funding amount
        accept_channel = self.fiber2.get_client().accept_channel(
            {
                "temporary_channel_id": temporary_channel["temporary_channel_id"],
                "funding_amount": hex(100 * 100000000),
            }
        )
        time.sleep(1)

        # Step 4: Verify the channel ID
        channel = self.fiber1.get_client().list_channels({})
        assert channel["channels"][0]["channel_id"] == accept_channel["channel_id"]

        # Step 5: Attempt to accept the channel again and verify the expected error message
        with pytest.raises(Exception) as exc_info:
            self.fiber2.get_client().accept_channel(
                {
                    "temporary_channel_id": temporary_channel["temporary_channel_id"],
                    "funding_amount": hex(100 * 100000000),
                }
            )

        expected_error_message = "No channel with temp id Hash256"
        assert expected_error_message in exc_info.value.args[0], (
            f"Expected substring '{expected_error_message}' "
            f"not found in actual string '{exc_info.value.args[0]}'"
        )

    # TEST-MAP: ABANDON-05
    def test_abandon_unaccepted_channel_keeps_peer_connected_and_allows_reopen(self):
        """
        拓扑：fiber1(发起方) --常规手动接受通道(100 CKB)--> fiber2(接收方, 自动接受阈值 101 CKB)

        1. 记录当前双端 TCP 会话地址，发起方以低于自动接受阈值的金额开通道，确认发起方进入 NegotiatingFunding 且接收方存在待接受记录。
        2. 接收方尚未接受时，发起方调用 abandon_channel，在严格 30 秒单调时钟预算内验证本地通道从 include_closed 消失并落盘 "Channel was abandoned"。
        3. 在 2 秒有界双端采样窗口内确认原 TCP 会话未中断或重连；接收方对已放弃临时通道调用 accept_channel，兼容校验当前残留处理结果（待确认契约不提前锁死），并再次采样确认原会话未中断且发起方未复活旧通道。
        4. 发起方新开通道并由接收方调用 accept_channel，验证双端顺利达到 ChannelReady。
        """
        # 1. 记录双端当前 TCP 会话地址，以 100 CKB（低于 101 CKB 阈值）开通道进入未接受状态。
        opener_client = self.fiber1.get_client()
        receiver_client = self.fiber2.get_client()
        opener_pubkey = self.fiber1.get_pubkey()
        receiver_pubkey = self.fiber2.get_pubkey()
        manual_funding_amount = 100 * 100000000
        initial_session = self._snapshot_peer_session(self.fiber1, self.fiber2)

        open_res = opener_client.open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(manual_funding_amount),
                "public": True,
            }
        )
        temp_channel_id = open_res["temporary_channel_id"]
        self.wait_for_channel_state(
            opener_client,
            receiver_pubkey,
            "NegotiatingFunding",
            30,
            channel_id=temp_channel_id,
        )
        pending_deadline = time.monotonic() + 30
        while True:
            pending_on_receiver = self._call_within_deadline(
                receiver_client,
                "list_channels",
                [{"pubkey": opener_pubkey, "only_pending": True}],
                pending_deadline,
                "receiver(pending offer)",
            )["channels"]
            if any(ch["channel_id"] == temp_channel_id for ch in pending_on_receiver):
                break
            remaining = pending_deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"pending offer {temp_channel_id} not visible on receiver: "
                    f"{pending_on_receiver}"
                )
            time.sleep(min(0.5, remaining))

        # 2. 发起方在未接受阶段放弃通道，在同一严格 30 秒单调预算内验证本地清理并落盘 "Channel was abandoned"。
        abandon_deadline = time.monotonic() + 30
        abandon_resp = self._call_within_deadline(
            opener_client,
            "abandon_channel",
            [{"channel_id": temp_channel_id}],
            abandon_deadline,
            "opener(abandon)",
        )
        assert abandon_resp is None or abandon_resp == {}
        while True:
            channels = self._call_within_deadline(
                opener_client,
                "list_channels",
                [{"pubkey": receiver_pubkey, "include_closed": True}],
                abandon_deadline,
                "opener(include_closed)",
            )["channels"]
            if all(ch["channel_id"] != temp_channel_id for ch in channels):
                break
            remaining = abandon_deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"opener still lists {temp_channel_id} after 30s: {channels}"
                )
            time.sleep(min(0.5, remaining))

        abandoned_record = None
        while True:
            opener_pending = self._call_within_deadline(
                opener_client,
                "list_channels",
                [{"pubkey": receiver_pubkey, "only_pending": True}],
                abandon_deadline,
                "opener(only_pending)",
            )["channels"]
            abandoned_record = next(
                (
                    ch
                    for ch in opener_pending
                    if ch["channel_id"] == temp_channel_id
                    and ch["state"]["state_name"] == "Closed"
                    and ch.get("failure_detail")
                ),
                None,
            )
            if abandoned_record is not None:
                break
            remaining = abandon_deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"opener abandoned record not found within 30s: {opener_pending}"
                )
            time.sleep(min(0.5, remaining))
        assert abandoned_record["channel_outpoint"] is None, abandoned_record
        assert "FUNDING_ABORTED" in (
            abandoned_record["state"].get("state_flags") or ""
        ), abandoned_record
        assert (
            "Channel was abandoned" in abandoned_record["failure_detail"]
        ), abandoned_record
        assert (
            "Channel abandoned" not in abandoned_record["failure_detail"]
        ), abandoned_record

        # 3. 2 秒有界双端采样确认原会话未中断/重连；单次有界尝试对残留 temp_id 调 accept_channel 并记录结果（不锁死待确认契约），复查原会话未中断且发起方保持空通道。
        self._assert_peer_session_uninterrupted(
            self.fiber1, self.fiber2, initial_session
        )

        stale_accept_resp = None
        stale_accept_error = None
        stale_accept_deadline = time.monotonic() + 30
        try:
            stale_accept_resp = self._call_within_deadline(
                receiver_client,
                "accept_channel",
                [
                    {
                        "temporary_channel_id": temp_channel_id,
                        "funding_amount": hex(manual_funding_amount),
                    }
                ],
                stale_accept_deadline,
                "receiver(stale accept)",
            )
        except Exception as exc:
            assert (
                time.monotonic() <= stale_accept_deadline
            ), f"stale accept_channel failed after deadline: {exc}"
            stale_accept_error = exc.args[0] if exc.args else str(exc)

        self._assert_peer_session_uninterrupted(
            self.fiber1, self.fiber2, initial_session
        )
        opener_channels_after_stale = opener_client.list_channels(
            {"pubkey": receiver_pubkey, "include_closed": True}
        )["channels"]
        assert opener_channels_after_stale == [], opener_channels_after_stale

        receiver_channels_after_stale = receiver_client.list_channels(
            {"pubkey": opener_pubkey, "include_closed": True}
        )["channels"]
        self.logger.info(
            "ABANDON-05 stale accept observation: resp=%s, err=%s, receiver_channels=%s",
            stale_accept_resp,
            stale_accept_error,
            receiver_channels_after_stale,
        )
        if stale_accept_resp is not None:
            stale_channel_id = stale_accept_resp["channel_id"]
            assert (
                stale_channel_id and stale_channel_id != temp_channel_id
            ), stale_accept_resp
            stale_receiver_ch = next(
                (
                    ch
                    for ch in receiver_channels_after_stale
                    if ch["channel_id"] == stale_channel_id
                ),
                None,
            )
            if stale_receiver_ch is not None:
                assert (
                    stale_receiver_ch["state"]["state_name"] != "ChannelReady"
                ), stale_receiver_ch
        else:
            assert stale_accept_error, "expected non-empty error on stale accept reject"

        # 4. 发起方重新开通道并由接收方手动 accept_channel，验证双端达 ChannelReady。
        reopen_res = opener_client.open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(manual_funding_amount),
                "public": True,
            }
        )
        reopen_temp_id = reopen_res["temporary_channel_id"]
        reopen_deadline = time.monotonic() + 30
        while True:
            pending_reopen = self._call_within_deadline(
                receiver_client,
                "list_channels",
                [{"pubkey": opener_pubkey, "only_pending": True}],
                reopen_deadline,
                "receiver(reopen offer)",
            )["channels"]
            if any(ch["channel_id"] == reopen_temp_id for ch in pending_reopen):
                break
            remaining = reopen_deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"reopen offer {reopen_temp_id} not visible on receiver: "
                    f"{pending_reopen}"
                )
            time.sleep(min(0.5, remaining))
        accept_res = receiver_client.accept_channel(
            {
                "temporary_channel_id": reopen_temp_id,
                "funding_amount": hex(manual_funding_amount),
            }
        )
        new_channel_id = accept_res["channel_id"]
        self.wait_for_channel_state(
            opener_client,
            receiver_pubkey,
            "ChannelReady",
            120,
            channel_id=new_channel_id,
        )
        self.wait_for_channel_state(
            receiver_client,
            opener_pubkey,
            "ChannelReady",
            120,
            channel_id=new_channel_id,
        )

    @pytest.mark.skip("repeat")
    def test_ckb_temporary_channel_id_exist(self):
        """
        channel is ckb
        Returns:
        """
        # test_funding_amount.test_ckb_funding_amount_eq_auto_accept_channel_ckb_funding_amount

    @pytest.mark.skip("repeat")
    def test_udt_temporary_channel_id_exist(self):
        """
        channel is udt
        Returns:
        """
        # test_funding_amount.test_udt_funding_amount_zero
