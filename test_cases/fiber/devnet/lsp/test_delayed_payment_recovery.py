"""Hosted LSP delayed payment recovery while SDK signing is held or offline."""

import time

from test_cases.fiber.devnet.lsp._delayed_payment_base import _DelayedPaymentBase


class TestDelayedPaymentRecovery(_DelayedPaymentBase):
    """Topology: P --(public 1000/0 CKB)--> Public T --(private 500/500 CKB)--> Hosted A."""

    # TEST-MAP: LSP-PAYMENT-01
    def test_online_delayed_signature_preserves_real_payment(self):
        """
        Topology: P --(public 1000/0 CKB)--> Public T --(private 500/500 CKB)--> Hosted A.
        1. P pays A's 1,000,000 Shannon invoice; hold CompleteReceivedCommitment while T waits for ACK.
        2. Keep SDK and WS subscription online for >= 35s verifying payment, locked TLCs, and original request.
        3. Submit the held signature once, fulfill via SDK, and verify settlement and >= 5s stability.
        """
        self._checkpoint()
        self._wait_held(self.t_checkpoint)
        self._release_original()
        self._finish_and_stabilize()

    # TEST-MAP: LSP-PAYMENT-02
    def test_offline_sdk_restores_original_payment_without_tenant_queries(self):
        """
        Topology: P --(public 1000/0 CKB)--> Public T --(private 500/500 CKB)--> Hosted A.
        1. Capture CompleteReceivedCommitment on A's 1,000,000 Shannon payment, then stop SDK and close all streams.
        2. Keep SDK offline for >= 35s while observing only public endpoints and zero A HTTP/WS activity.
        3. Restart SDK from the same store, verify replayed request and identical signature, then settle and stabilize.
        """
        self._checkpoint()
        self._take_offline()
        self.previous_sample = None

        self._wait_held(self.t_offline)
        self._restore()
        self._release_original()
        self._finish_and_stabilize()


class TestDelayedPaymentTenantIsolation(_DelayedPaymentBase):
    """Topology: P -> Public T -> Hosted A (1,000,000 Shannon, held) and Hosted B (2,000,000 Shannon, live)."""

    tenant_labels = ("A", "B")

    # TEST-MAP: LSP-PAYMENT-03
    def test_other_tenant_settles_before_held_payment_resumes(self):
        """
        Topology: P --(1000/0 CKB)--> Public T --(500/500 CKB)--> Hosted A & Hosted B.
        1. Hold A's 1,000,000 Shannon payment at CompleteReceivedCommitment.
        2. Within 5s send B's 2,000,000 Shannon payment; verify B settles and stabilizes while A stays pending >= 35s.
        3. Release A's held signature and verify both payments, routing fees, and six-endpoint balances.
        """
        self._checkpoint()

        with self._budget(self.t_checkpoint + 5, 5):
            payment = self.payments["B"]
            assert (
                min(
                    payment["invoice_expiry"],
                    payment["authorization"]["expires_at_ms"],
                )
                - time.time() * 1000
                >= 900_000
            )
            self._send("B", self.t_checkpoint + 5)
        until = self.t_checkpoint + 120
        stable_started = None
        with self._budget(until, 120):
            while True:
                sample = self._sample(until)
                self._assert_waiting(sample)
                if "tlcs" not in self.payments["B"]:
                    if all(
                        any(
                            t["payment_hash"] == payment["hash"]
                            for t in sample["views"][key]["pending_tlcs"]
                        )
                        for key in ("B", "T-B", "P", "T-P")
                    ):
                        self._capture_path("B", sample)
                if "tlcs" in self.payments["B"]:
                    self._authorize("B", sample, until)
                if self._complete(sample, {"B"}):
                    self._funds(sample, {"B"})
                    stable_started = stable_started or sample["finished"]
                    if (
                        sample["finished"] >= stable_started + 5
                        and sample["finished"] >= self.t_checkpoint + 35
                    ):
                        break
                else:
                    assert stable_started is None, "B completed state regressed"
                self._pause(until)
        assert sample["finished"] <= self.t_checkpoint + 125

        self._release_original()
        self._finish_and_stabilize()
