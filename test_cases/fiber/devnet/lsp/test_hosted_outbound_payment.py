"""Hosted LSP outbound payment: Hosted A -> Public T -> ordinary node P."""

from test_cases.fiber.devnet.lsp._hosted_outbound import HostedOutboundFixture


class TestHostedOutboundPayment(HostedOutboundFixture):
    """Topology: Hosted A --(private 500/500 CKB)--> Public T --(public 1000/0 CKB)--> P."""

    # TEST-MAP: LSP-PAYMENT-05
    def test_hosted_tenant_pays_ordinary_node(self):
        """
        Topology: Hosted A --(private 500/500 CKB)--> Public T --(public 1000/0 CKB)--> P.
        1. P creates a 1,000,000 Shannon invoice; A authorizes outbound TLC (1,005,000) via SDK.
        2. A sends trampoline payment via Public T, receives preimage via get_payment, and authorizes fulfillment.
        3. Verify two-leg TLCs, exact four-endpoint balance deltas (fee=5,000), TLC cleanup, and >= 5s stability.
        """
        tenant_a = self.tenants[0]
        payment = self._complete_outbound_payment(tenant_a, amount=1_000_000, fee=5_000)
        assert payment["snapshot"]["status"] == "Success", payment
        assert payment["fee"] == 5_000, payment
        self.result = "passed"
