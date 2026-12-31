"""Hosted LSP tenant isolation for real SDK channel-signature requests."""

import time

import requests

from test_cases.fiber.devnet.lsp._lsp_test import (
    DEFERRED_FUNDING_WINDOW,
    SharedLspTestBase,
)


class TestChannelSigningIsolation(SharedLspTestBase):
    """Topology: Hosted tenants A and B each open a private 500/500 CKB channel to Public T."""

    defer_external_funding = True
    fiber_config_extra = {
        "external_funding_timeout_seconds": DEFERRED_FUNDING_WINDOW,
    }

    def _assert_unchanged(self, tenant):
        assert (
            tenant["client"].call(
                "get_channel_signing_status", [{"channel_id": tenant["channel_id"]}]
            )
            == tenant["before"]
        )
        assert (
            self._channel_state(tenant["client"], tenant["channel_id"])
            == tenant["state"]
        )

    def _assert_not_found(self, client, method, params):
        # Bypass the test gate so rejection comes directly from the real FNN.
        response = requests.post(
            client.url,
            headers=client.other_params,
            json={
                "jsonrpc": "2.0",
                "id": 42,
                "method": method,
                "params": [params],
            },
            timeout=10,
        )
        response.raise_for_status()
        body = response.json()
        assert "result" not in body, body
        assert body.get("error", {}).get("code") == -32000, body
        assert "not found" in body["error"]["message"], body
        assert not body["error"].get("data"), body

    def _finish_opening(self, tenant):
        deadline = time.monotonic() + 120
        tenant["gate"].apply_and_release(tenant["client"])
        self._submit_deferred_funding(tenant, deadline)
        local = public = None
        while time.monotonic() < deadline:
            assert tenant["agent"].poll() is None, f"SDK {tenant['label']} exited"
            local = self._channel_state(tenant["client"], tenant["channel_id"])
            public = self._channel_state(self.fiber1.client, tenant["channel_id"])
            if local["state_name"] == public["state_name"] == "ChannelReady":
                self._assert_original_funding_confirmed(tenant)
                assert time.monotonic() < deadline, "opening confirmed after deadline"
                return
            time.sleep(1)
        raise AssertionError(
            f"{tenant['label']} channel did not become ready: tenant={local}, public={public}"
        )

    # TEST-MAP: LSP-SIGN-01
    def test_pending_tenant_does_not_block_another_tenant(self):
        """
        Topology: Hosted A --(private 500/500 CKB)--> Public T <--(private 500/500 CKB)-- Hosted B.
        1. Hold both A and B at opening SignatureRequired with disjoint funding proposals.
        2. Release and fund A to ChannelReady while B stays paused and unchanged.
        3. Release and fund B to ChannelReady on its original funding transaction.
        """
        a, b = self.tenants

        self._finish_opening(a)
        self._assert_unchanged(b)
        assert not b["gate"].released and "funding_tx_hash" not in b

        self._finish_opening(b)

    # TEST-MAP: LSP-SIGN-02
    def test_tenant_cannot_read_another_tenants_signing_request(self):
        """
        Topology: Hosted A --(private 500/500 CKB)--> Public T <--(private 500/500 CKB)-- Hosted B.
        1. Cross-query get_channel_signing_status between A and B; both must return not found.
        2. Confirm neither tenant's pending request or state changed, then finish both openings.
        """
        a, b = self.tenants
        for caller, owner in ((a, b), (b, a)):
            self._assert_not_found(
                caller["client"],
                "get_channel_signing_status",
                {"channel_id": owner["channel_id"]},
            )
        for tenant in self.tenants:
            self._assert_unchanged(tenant)
        for tenant in self.tenants:
            self._finish_opening(tenant)

    # TEST-MAP: LSP-SIGN-03
    def test_tenant_cannot_submit_another_tenants_valid_signature(self):
        """
        Topology: Hosted A --(private 500/500 CKB)--> Public T <--(private 500/500 CKB)-- Hosted B.
        1. Cross-submit each tenant's captured valid signature using the other tenant's token.
        2. Confirm rejection and unchanged state, then let each owner finish opening.
        """
        a, b = self.tenants
        for caller, owner in ((a, b), (b, a)):
            self._assert_not_found(
                caller["client"], "submit_channel_signature", owner["gate"].submission
            )
        for tenant in self.tenants:
            self._assert_unchanged(tenant)
        for tenant in self.tenants:
            self._finish_opening(tenant)
