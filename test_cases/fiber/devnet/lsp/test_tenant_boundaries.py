"""Hosted LSP tenant invoice query isolation and operator/admin RPC authorization boundaries."""

import requests

from test_cases.fiber.devnet.lsp._cancellation_base import SharedCancellationTestBase
from test_cases.fiber.devnet.lsp._delayed_payment_base import _number


class TestTenantQueryIsolation(SharedCancellationTestBase):
    """Topology: Hosted A and B each hold a ready 500/500 CKB private channel to Public T."""

    tenant_labels = ("A", "B")

    def _rpc_error(self, client, method, params):
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(
                client.url,
                headers=client.other_params,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": method,
                    "params": params,
                },
                timeout=10,
            )
            response.raise_for_status()
            body = response.json()
        assert "error" in body, (method, body)
        return body["error"]

    @staticmethod
    def _tenant_id(tenant):
        return tenant["status"]["tenant_id"]

    def _assert_tenants_active_and_ready(self):
        listed = self._rpc(
            self.fiber1.client, "lsp_list_tenants", [], self.business_until
        )
        by_id = {t["tenant_id"]: t for t in listed["tenants"]}
        for tenant in self.tenants:
            tid = self._tenant_id(tenant)
            assert by_id[tid]["runtime_status"] == "active", by_id[tid]
        views = self._views(self.business_until)
        for key, view in views.items():
            assert view["state"]["state_name"] == "ChannelReady", (key, view)
            assert _number(view["offered_tlc_balance"]) == 0, (key, view)
            assert _number(view["received_tlc_balance"]) == 0, (key, view)

    # TEST-MAP: LSP-TENANT-QUERY-01
    def test_default_namespace_invoice_query_is_isolated(self):
        """
        Topology: Hosted A & B --(500/500 CKB each)--> Public T.
        1. A and B each create a real Open hold invoice.
        2. B calls get_invoice with A's payment hash (no tenant_id) and receives invoice not found.
        3. Both B and A read their own invoices cleanly.
        """
        a, b = self.tenants
        a_payment = self._new_hold(a, "a", self.business_until)
        b_payment = self._new_hold(b, "b", self.business_until)

        error = self._rpc_error(
            b["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
        )
        assert "invoice not found" in error.get("message", "").lower(), error

        own_b = self._rpc(
            b["client"],
            "get_invoice",
            [{"payment_hash": b_payment["hash"]}],
            self.business_until,
        )
        own_a = self._rpc(
            a["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
            self.business_until,
        )
        assert own_b["status"] == "Open", own_b
        assert own_a["status"] == "Open", own_a
        assert own_a["invoice_address"] == a_payment["invoice"], own_a
        assert own_b["invoice_address"] == b_payment["invoice"], own_b
        self.result = "passed"

    # TEST-MAP: LSP-TENANT-QUERY-02
    def test_explicit_tenant_target_is_rejected(self):
        """
        Topology: Hosted A & B --(500/500 CKB each)--> Public T.
        1. A and B each create a real Open hold invoice.
        2. B queries A's invoice with explicit tenant_id=A (rejected), while operator succeeds with tenant_id=A.
        3. A reads its own invoice unchanged.
        """
        a, b = self.tenants
        a_payment = self._new_hold(a, "a", self.business_until)
        b_payment = self._new_hold(b, "b", self.business_until)
        a_id = self._tenant_id(a)

        own_b = self._rpc(
            b["client"],
            "get_invoice",
            [{"payment_hash": b_payment["hash"]}],
            self.business_until,
        )
        assert own_b["status"] == "Open", own_b

        error = self._rpc_error(
            b["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"], "tenant_id": a_id}],
        )
        assert "cannot query another tenant" in error.get("message", "").lower(), error

        operator_view = self._rpc(
            self.fiber1.client,
            "get_invoice",
            [{"payment_hash": a_payment["hash"], "tenant_id": a_id}],
            self.business_until,
        )
        own_a = self._rpc(
            a["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
            self.business_until,
        )
        assert operator_view["status"] == "Open", operator_view
        assert operator_view["invoice_address"] == a_payment["invoice"], operator_view
        assert own_a["status"] == "Open", own_a
        assert own_a["invoice_address"] == a_payment["invoice"], own_a
        self.result = "passed"

    # TEST-MAP: LSP-ADMIN-AUTH-01
    def test_tenant_token_cannot_list_tenants(self):
        """
        Topology: Hosted A & B --(500/500 CKB each)--> Public T.
        1. Verify A's tenant token works for get_invoice, then call lsp_list_tenants (rejected).
        2. Confirm via operator that A/B runtimes and channels remain active, then re-read A's invoice.
        """
        a, b = self.tenants
        a_payment = self._new_hold(a, "a", self.business_until)

        own_a = self._rpc(
            a["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
            self.business_until,
        )
        assert own_a["status"] == "Open", own_a

        error = self._rpc_error(a["client"], "lsp_list_tenants", [])
        assert error, error

        listed = self._rpc(
            self.fiber1.client, "lsp_list_tenants", [], self.business_until
        )
        ids = {tenant["tenant_id"] for tenant in listed["tenants"]}
        assert {self._tenant_id(a), self._tenant_id(b)} <= ids, listed
        self._assert_tenants_active_and_ready()
        after = self._rpc(
            a["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
            self.business_until,
        )
        assert after["status"] == "Open", after
        assert after["invoice_address"] == a_payment["invoice"], after
        self.result = "passed"

    # TEST-MAP: LSP-ADMIN-AUTH-02
    def test_tenant_token_cannot_evict_tenants(self):
        """
        Topology: Hosted A & B --(500/500 CKB each)--> Public T.
        1. Verify A's token works and snapshot operator lsp_get_status and lsp_list_tenants.
        2. A calls lsp_evict_tenant on B and on itself; both must be rejected.
        3. Operator confirms active_tenants, registered_tenants, runtime_status, and channel sets are unchanged.
        """
        a, b = self.tenants
        a_payment = self._new_hold(a, "a", self.business_until)
        own_a = self._rpc(
            a["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
            self.business_until,
        )
        assert own_a["status"] == "Open", own_a

        before_status = self._rpc(
            self.fiber1.client, "lsp_get_status", [], self.business_until
        )
        before_tenants = self._rpc(
            self.fiber1.client, "lsp_list_tenants", [], self.business_until
        )
        before_by_id = {
            tenant["tenant_id"]: tenant for tenant in before_tenants["tenants"]
        }
        before_channels = {
            key: {channel["channel_id"] for channel in value["channels"]}
            for key, value in before_by_id.items()
        }
        assert before_by_id[self._tenant_id(a)]["runtime_status"] == "active"
        assert before_by_id[self._tenant_id(b)]["runtime_status"] == "active"

        for target in (b, a):
            error = self._rpc_error(
                a["client"],
                "lsp_evict_tenant",
                [{"tenant_id": self._tenant_id(target)}],
            )
            assert error, error

        after_status = self._rpc(
            self.fiber1.client, "lsp_get_status", [], self.business_until
        )
        after_tenants = self._rpc(
            self.fiber1.client, "lsp_list_tenants", [], self.business_until
        )
        after_by_id = {
            tenant["tenant_id"]: tenant for tenant in after_tenants["tenants"]
        }
        after_channels = {
            key: {channel["channel_id"] for channel in value["channels"]}
            for key, value in after_by_id.items()
        }
        assert after_status["active_tenants"] == before_status["active_tenants"]
        assert after_status["registered_tenants"] == before_status["registered_tenants"]
        for key in (self._tenant_id(a), self._tenant_id(b)):
            assert after_by_id[key]["runtime_status"] == "active", after_by_id[key]
            assert after_channels[key] == before_channels[key], key
        self.result = "passed"

    # TEST-MAP: LSP-ADMIN-AUTH-03
    def test_tenant_token_cannot_parse_invoice(self):
        """
        Topology: Hosted A & B --(500/500 CKB each)--> Public T.
        1. A creates and reads its own invoice, then calls operator-only parse_invoice (rejected).
        2. Re-read A's invoice and confirm it remains Open and unchanged.
        """
        a, _ = self.tenants
        a_payment = self._new_hold(a, "a", self.business_until)
        own = self._rpc(
            a["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
            self.business_until,
        )
        assert own["status"] == "Open", own

        error = self._rpc_error(
            a["client"],
            "parse_invoice",
            [{"invoice": a_payment["invoice"]}],
        )
        assert error, error

        after = self._rpc(
            a["client"],
            "get_invoice",
            [{"payment_hash": a_payment["hash"]}],
            self.business_until,
        )
        assert after["status"] == "Open", after
        assert after["invoice_address"] == own["invoice_address"], after
        self.result = "passed"
