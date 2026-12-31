"""Hosted LSP tenant invoice cancellation and cross-tenant isolation."""

import time

from test_cases.fiber.devnet.lsp._cancellation_base import (
    AMOUNT,
    CancellationTestBase,
    SharedCancellationTestBase,
)
from test_cases.fiber.devnet.lsp._delayed_payment_base import _number


class TestHostedInvoiceCancellation(SharedCancellationTestBase):
    """Topology: P --(public 1000/0 CKB)--> Public T --(private 500/500 CKB)--> Hosted A."""

    # TEST-MAP: LSP-INVOICE-CANCEL-01
    def test_open_invoice_cancelled_old_payment_fails_new_payment_succeeds(self):
        """
        Topology: P --(1000/0 CKB)--> Public T --(500/500 CKB)--> Hosted A.
        1. A creates a hash-only Open invoice (1,000,000 Shannon) and cancels it with its tenant token.
        2. P attempts payment to the cancelled invoice; verify Failed, zero new SDK signing, zero fee, unchanged funds.
        3. A creates a fresh invoice and completes payment via SDK safe preimage release; verify balances and fee.
        """
        until = self.business_until
        old = self._new_hold(self.tenant, "old", until)
        self._cancel(self.tenant, old, until)

        with self.tenant["gate"].lock:
            before = set(self.tenant["gate"].submissions)
        self._send_payment(old, until)
        failed = self._wait_terminal(old, "Failed", "Cancelled", until)
        with self.tenant["gate"].lock:
            after = set(self.tenant["gate"].submissions)
        assert after == before, (before, after)
        assert _number(failed["payer"]["fee"]) == 0
        self._assert_settled_funds(failed, None, 0, 0)
        self._no_old_release(old)

        fresh = self._new_hold(self.tenant, "fresh", until)
        self._configure_chain(self.tenant, until)
        self._send_payment(fresh, until)
        self._safe_release(self.tenant, fresh, until)
        settled = self._wait_terminal(fresh, "Success", "Paid", until)
        fee = _number(settled["payer"]["fee"])
        self._assert_settled_funds(settled, "A", AMOUNT, fee)
        self._no_old_release(old)
        self.result = "passed"

    # TEST-MAP: LSP-INVOICE-CANCEL-03
    def test_received_invoice_without_preimage_can_be_cancelled(self):
        """
        Topology: P --(1000/0 CKB)--> Public T --(500/500 CKB)--> Hosted A.
        1. P pays A's hash-only hold invoice (1,000,000 Shannon) until invoice is Received and TLC is held.
        2. A locally authorizes cancellation in SDK and cancels via tenant RPC; verify Failed, TLC cleanup, zero fee.
        3. Observe cancelled/failed state stays terminal for 30s, then complete a new invoice payment on the channel.
        """
        until = self.business_until
        payment = self._new_hold(self.tenant, "received", until)
        self._send_payment(payment, until)
        while True:
            invoice = self._invoice(self.tenant, payment, until)
            payer = self._payment(payment, until)
            views = self._views(until)
            pending = [
                tlc
                for view in views.values()
                for tlc in view["pending_tlcs"]
                if tlc["payment_hash"] == payment["hash"]
            ]
            if (
                invoice["status"] == "Received"
                and payer["status"] == "Inflight"
                and pending
            ):
                break
            assert payer["status"] not in ("Success", "Failed"), (invoice, payer)
            self._pause(until, 0.1)

        self._authorize_cancellation(self.tenant, payment, until)
        self._cancel(self.tenant, payment, until)
        failed = self._wait_terminal(payment, "Failed", "Cancelled", until)
        assert _number(failed["payer"]["fee"]) == 0
        self._assert_settled_funds(failed, None, 0, 0)
        self._no_old_release(payment)

        stable_until = time.monotonic() + 30
        assert stable_until <= until - 60, (
            "insufficient budget for the full 30-second cancellation stability window",
            until - time.monotonic(),
        )
        while time.monotonic() < stable_until:
            assert self._invoice(self.tenant, payment, until)["status"] == "Cancelled"
            assert self._payment(payment, until)["status"] == "Failed"
            self._pause(until, 0.2)

        fresh = self._new_hold(self.tenant, "fresh", until)
        self._configure_chain(self.tenant, until)
        self._send_payment(fresh, until)
        self._safe_release(self.tenant, fresh, until)
        settled = self._wait_terminal(fresh, "Success", "Paid", until)
        self._assert_settled_funds(
            settled, "A", AMOUNT, _number(settled["payer"]["fee"])
        )
        self.result = "passed"


class TestHostedInvoiceCancellationIsolation(CancellationTestBase):
    """Topology: P --(1000/0 CKB)--> Public T --(500/500 CKB)--> Hosted A & Hosted B."""

    tenant_labels = ("A", "B")

    # TEST-MAP: LSP-INVOICE-CANCEL-02
    def test_other_tenant_cannot_cancel_owned_invoice(self):
        """
        Topology: P --(1000/0 CKB)--> Public T --(500/500 CKB)--> Hosted A & Hosted B.
        1. A and B each create an Open hash-only invoice; B cancels its own invoice (positive control).
        2. B attempts to cancel A's invoice; verify rejection and unchanged A invoice/channel state.
        3. P pays A's invoice and A settles via SDK safe preimage release; verify balances and B stays Cancelled.
        """
        until = self.business_until
        a, b = self.tenants
        target = self._new_hold(a, "A", until)
        own = self._new_hold(b, "B", until)
        self._cancel(b, own, until)

        before = self._views(until)
        try:
            self._rpc(
                b["client"], "cancel_invoice", [{"payment_hash": target["hash"]}], until
            )
        except AssertionError as error:
            assert "cancel_invoice" in str(error), error
        else:
            assert False, "B unexpectedly cancelled A's invoice"
        assert self._invoice(a, target, until)["status"] == "Open"
        after = self._views(until)
        for key in ("A", "T-A"):
            for field in (
                "channel_id",
                "channel_outpoint",
                "state",
                "local_balance",
                "remote_balance",
                "offered_tlc_balance",
                "received_tlc_balance",
                "pending_tlcs",
            ):
                assert after[key][field] == before[key][field], (key, field)
        self._assert_settled_funds({"views": before}, None, 0, 0)
        self._assert_settled_funds({"views": after}, None, 0, 0)

        self._configure_chain(a, until)
        self._send_payment(target, until)
        self._safe_release(a, target, until)
        settled = self._wait_terminal(target, "Success", "Paid", until)
        fee = _number(settled["payer"]["fee"])
        self._assert_settled_funds(settled, "A", AMOUNT, fee)
        assert self._invoice(b, own, until)["status"] == "Cancelled"
        self.result = "passed"
