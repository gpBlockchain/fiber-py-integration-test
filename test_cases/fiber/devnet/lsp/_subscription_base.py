"""Shared base helpers for Hosted LSP channel-signing subscription suites."""

import os
import subprocess
import time

from test_cases.fiber.devnet.lsp._lsp_test import (
    DEFERRED_FUNDING_WINDOW,
    ChannelSigningTestBase,
    SharedChannelSigningTestBase,
    stop_agent,
)
from test_cases.fiber.devnet.lsp._subscription_observer import SubscriptionObserver


class _SubscriptionMixin:
    agent_extra_args = ("--ack-held-events",)
    defer_external_funding = True
    fiber_config_extra = {"external_funding_timeout_seconds": DEFERRED_FUNDING_WINDOW}

    def setUp(self):
        self.observers = []
        super().setUp()
        for tenant in self.tenants:
            self._window(tenant, 300)
            self._wait(
                lambda t=tenant: "event: saved signature held by test; subscription stays connected"
                in self._agent_log(t),
                "SDK did not acknowledge the deliberately held event",
            )
            assert not tenant["gate"].forwarded

    def _wait(self, predicate, message, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        raise AssertionError(message)

    def _agent_log(self, tenant):
        return tenant["status_file"].with_name("agent.log").read_text()

    def _state(self, tenant):
        return tenant["client"].call(
            "get_channel_signing_status", [{"channel_id": tenant["channel_id"]}]
        )

    def _window(self, tenant, seconds):
        channel = self._channel(tenant["client"], tenant["channel_id"])
        created = int(channel["created_at"], 16) / 1000
        expires = created + self.opening_window_seconds
        if self.defer_external_funding:
            expires = min(expires, tenant["original_funding_deadline"])
        assert expires - time.time() >= seconds, "insufficient opening budget"

    def _frozen_funding(self, tenant):
        if self.defer_external_funding:
            assert "funding_tx_hash" not in tenant, "wallet submitted before checkpoint"
            return {"funding_proposal_hash": tenant["funding_proposal_hash"]}
        return {"funding": tenant["funding_tx_hash"]}

    def _stop_preparation_sdk(self):
        for tenant in self.tenants:
            stop_agent(tenant["agent"])
            assert tenant["agent"].poll() is not None
            tenant["subscription_proxy"].close_streams()
            assert self._state(tenant) == tenant["before"]

    def _connect(self, tenant=None, headers=None):
        if headers is None:
            headers = dict((tenant or self.tenant)["client"].other_params)
        observer = SubscriptionObserver(self.ws_url, headers)
        self.observers.append(observer)
        self.addCleanup(observer.close)
        return observer

    def _subscribe(self, observer):
        subscription = observer.subscribe("channel_signing")
        assert type(subscription) in (str, int), subscription
        assert not observer.errors, observer.errors
        return subscription

    def _events(self, observer, subscription):
        assert not observer.errors, observer.errors
        return [
            result
            for _, actual, result in observer.frames()
            if type(actual) is type(subscription) and actual == subscription
        ]

    def _wait_data(self, observer, subscription, expected):
        result = observer.wait_event(
            subscription,
            lambda event: event == {"type": "channel_signing", "data": expected},
            timeout=60,
        )
        assert result == {"type": "channel_signing", "data": expected}, result
        return result["data"]

    def _observe(self, check, seconds=5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            check()
            time.sleep(0.1)
        check()

    def _new_event(self, observer, subscription, tenant, previous_id):
        result = observer.wait_event(
            subscription,
            lambda event: (
                event.get("type") == "channel_signing"
                and event["data"]["status"]["type"] == "SignatureRequired"
                and event["data"]["status"]["request_id"] != previous_id
            ),
            timeout=60,
        )
        value = result["data"]
        assert value["channel_id"] == tenant["channel_id"], value
        assert value == self._state(tenant)
        request_id = value["status"]["request_id"]
        self._wait(
            lambda: tenant["gate"].submissions.get(request_id),
            "real SDK did not save the following held signature",
        )
        assert not tenant["gate"].forwarded
        return value

    def _submit_saved(self, tenant, submission=None):
        self._window(tenant, 300)
        submission = submission or tenant["gate"].submission
        result = tenant["client"].call("submit_channel_signature", [submission])
        assert result == {"type": "Applied"}, result

    def _assert_owner(self, observer, subscription, tenant):
        assert not observer.ended.is_set(), "owner connection unexpectedly closed"
        for event in self._events(observer, subscription):
            assert event["type"] == "channel_signing", event
            assert event["data"]["channel_id"] == tenant["channel_id"], event

    def _assert_pending_only(self, observer, subscription, expected):
        self._assert_owner(observer, subscription, self.tenant)
        assert self._events(observer, subscription), "no pending request delivered"
        for event in self._events(observer, subscription):
            assert event == {"type": "channel_signing", "data": expected}, event

    def _finish_channels(self, restart=True):
        for tenant in self.tenants:
            self._window(tenant, 300)
            if restart:
                stop_agent(tenant["agent"])
                tenant["subscription_proxy"].close_streams()
                tenant["gate"].release()
                tenant["agent"] = subprocess.Popen(
                    tenant["command"],
                    stdout=tenant["log"],
                    stderr=subprocess.STDOUT,
                    env={**os.environ, "LSP_NODE_ID": str(self.public_key)},
                )
                self.addCleanup(stop_agent, tenant["agent"])
            deadline = time.monotonic() + 120
            if self.defer_external_funding:
                self._submit_deferred_funding(tenant, deadline)
            local = None
            while time.monotonic() < deadline:
                assert tenant["agent"].poll() is None, self._agent_log(tenant)[-1500:]
                assert not tenant["gate"].errors, tenant["gate"].errors
                local = self._channel(tenant["client"], tenant["channel_id"])
                public = self._channel(self.fiber1.client, tenant["channel_id"])
                if (
                    local["state"]["state_name"]
                    == public["state"]["state_name"]
                    == "ChannelReady"
                    and self._state(tenant)["status"]["type"] == "NoSignatureRequired"
                ):
                    break
                time.sleep(0.2)
            else:
                raise AssertionError(
                    f"original channel did not finish: {local and local['state']}"
                )
            assert len(tenant["client"].list_channels({})["channels"]) == 1
            assert local["channel_outpoint"] == public["channel_outpoint"]
            outpoint = bytes.fromhex(local["channel_outpoint"][2:])
            assert len(outpoint) == 36
            assert "0x" + outpoint[:32].hex() == tenant["funding_tx_hash"]
            tx = self.node.getClient().get_transaction(tenant["funding_tx_hash"])
            assert tx["tx_status"]["status"] == "committed", tx
            if self.defer_external_funding:
                self._assert_original_funding_confirmed(tenant)
                assert time.monotonic() < deadline, "opening confirmed after deadline"
            stable = (local, public)
            for _ in range(5):
                time.sleep(1)
                assert self._state(tenant)["status"]["type"] == "NoSignatureRequired"
                for client, before in zip(
                    (tenant["client"], self.fiber1.client), stable
                ):
                    after = self._channel(client, tenant["channel_id"])
                    for key in (
                        "state",
                        "channel_outpoint",
                        "local_balance",
                        "remote_balance",
                        "pending_tlcs",
                    ):
                        assert after[key] == before[key], (key, before[key], after[key])


class SharedSubscriptionTestBase(_SubscriptionMixin, SharedChannelSigningTestBase):
    """Class-shared CKB/FNN subscription base with per-method tenants."""


class IsolatedSubscriptionTestBase(_SubscriptionMixin, ChannelSigningTestBase):
    """Per-method isolated subscription base (for eviction or multi-tenant host isolation)."""
