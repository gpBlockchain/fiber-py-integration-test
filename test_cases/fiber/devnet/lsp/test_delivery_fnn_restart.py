"""Pure black-box Hosted LSP delivery persistence across a full FNN restart.

Traces Fiber PR #1623 (LSP support) on unmodified release fnn.
Verifies LSP-DELIVERY-07 via public RPCs and normal process stop/start without any
modified FNN binary or internal actor hooks.
"""

from pathlib import Path
import time

import requests

from test_cases.fiber.devnet.lsp._delayed_payment_base import (
    _DelayedPaymentBase,
    _number,
)


class TestDeliveryFnnRestart(_DelayedPaymentBase):
    """Verify an InFlight hosted payment delivery survives full Public T restart."""

    tenant_labels = ("A",)

    def _delivery(self, payment_hash, until):
        return self._rpc(
            self.fiber1.client,
            "lsp_get_payment_delivery",
            [{"payment_hash": payment_hash}],
            until,
        )

    def _assert_eviction_blocked_by_pending_delivery(self, tenant_id, until):
        with self._budget(until, 5) as due:
            with requests.Session() as session:
                session.trust_env = False
                response = session.post(
                    self.fiber1.client.url,
                    headers=self.fiber1.client.other_params,
                    json={
                        "jsonrpc": "2.0",
                        "id": 95,
                        "method": "lsp_evict_tenant",
                        "params": [{"tenant_id": tenant_id}],
                    },
                    timeout=max(0.001, due - time.monotonic()),
                )
                response.raise_for_status()
                body = response.json()
        assert body.get("result") is None and "error" in body, body

    def _restart_public_t(self, until):
        old_process = self.fiber1.process
        assert old_process is not None and old_process.poll() is None
        old_pid = old_process.pid
        self.holding = False
        self.fiber1.stop()
        assert old_process.poll() is not None, "old Public T process did not exit"

        self.fiber1.start(fnn_log_level=self.fnn_log_level, wait=True)
        assert self.fiber1.process.pid != old_pid
        try:
            self.fiber1.connect_peer(self.fiber2)
        except Exception:
            pass

        while True:
            try:
                views = self._views(until)
            except Exception:
                assert (
                    time.monotonic() < until
                ), "channels did not recover after restart"
                self._pause(until, 0.3)
                continue
            if all(
                view["state"]["state_name"] == "ChannelReady" for view in views.values()
            ):
                break
            assert time.monotonic() < until, views
            self._pause(until, 0.3)

        self.node_log_offsets = [
            (
                Path(fiber.tmp_path) / "node.log",
                (Path(fiber.tmp_path) / "node.log").stat().st_size,
            )
            for fiber in self.fibers
        ]
        self.previous_sample = None

    # TEST-MAP: LSP-DELIVERY-07
    def test_inflight_delivery_survives_full_fnn_restart(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        1. Send a real P -> T -> A payment (1_000_000 Shannon) and hold A's
           CompleteReceivedCommitment signature so the hosted delivery stays InFlight.
        2. Record the public lsp_get_payment_delivery identity, upstream P-T TLC, and
           channel views, then stop and restart the full unmodified Public T process.
        3. Verify delivery identity/timestamps/deadline/attempt_count, upstream TLC, and
           eviction protection survive restart without duplicating execution.
        4. Release A's held signature and verify single end-to-end settlement, exact
           4-endpoint balance conservation, zero pending TLCs, and 5s stability.
        """
        before_sample = self._checkpoint()
        payment = self.payments["A"]
        payment_hash = payment["hash"]
        tenant_id = self.tenant["status"]["tenant_id"]

        before_delivery = self._delivery(payment_hash, self.business_until)
        assert before_delivery["payment_hash"] == payment_hash, before_delivery
        assert before_delivery["tenant_id"] == tenant_id, before_delivery
        assert before_delivery["private_channel_id"] == self.channel_id, before_delivery
        assert (
            before_delivery["incoming_channel_id"] == self.public_channel
        ), before_delivery
        assert str(before_delivery["status"]).lower() in {
            "in_flight",
            "inflight",
        }, before_delivery
        assert _number(before_delivery["attempt_count"]) >= 1, before_delivery
        before_tlcs = self._path_tlcs("A", before_sample)
        self._assert_eviction_blocked_by_pending_delivery(
            tenant_id, self.business_until
        )

        # Full stop/start of unmodified release Public T on the same data directory.
        self._restart_public_t(self.business_until)

        after_delivery = self._delivery(payment_hash, self.business_until)
        for field in (
            "payment_hash",
            "incoming_channel_id",
            "incoming_tlc_id",
            "tenant_id",
            "private_channel_id",
            "created_at",
            "buffer_deadline",
        ):
            assert after_delivery[field] == before_delivery[field], (
                field,
                before_delivery,
                after_delivery,
            )
        assert str(after_delivery["status"]).lower() in {
            "in_flight",
            "inflight",
        }, after_delivery
        assert _number(after_delivery["attempt_count"]) == _number(
            before_delivery["attempt_count"]
        ), (before_delivery, after_delivery)

        after_sample = self._sample(self.business_until)
        assert after_sample["payments"]["A"]["status"] not in (
            "Success",
            "Failed",
        ), after_sample["payments"]["A"]
        assert after_sample["invoices"]["A"]["status"] in (
            "Open",
            "Received",
        ), after_sample["invoices"]["A"]
        after_tlcs = self._path_tlcs("A", after_sample)
        assert after_tlcs["P"] == before_tlcs["P"]
        assert after_tlcs["T-P"] == before_tlcs["T-P"]
        assert after_tlcs["A"] == before_tlcs["A"]
        assert after_tlcs["T-A"] == before_tlcs["T-A"]
        self._assert_eviction_blocked_by_pending_delivery(
            tenant_id, self.business_until
        )

        # Release A's held signature, authorize SDK preimage fulfillment, and confirm
        # clean single settlement, 4-endpoint balance conservation, and 5s stability.
        self._release_original()
        self._finish_and_stabilize()

        final_delivery = self._delivery(payment_hash, self.business_until)
        assert str(final_delivery["status"]).lower() == "succeeded", final_delivery
        for field in (
            "payment_hash",
            "incoming_channel_id",
            "incoming_tlc_id",
            "tenant_id",
            "private_channel_id",
            "created_at",
        ):
            assert final_delivery[field] == before_delivery[field], (
                field,
                before_delivery,
                final_delivery,
            )
