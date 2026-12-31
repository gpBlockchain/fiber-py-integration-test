"""Hosted LSP payment query isolation across tenants and operator scope."""

from contextlib import contextmanager
import json
import time

import requests

from test_cases.fiber.devnet.lsp._delayed_payment_base import (
    _PaymentBudgetExpired,
    _number,
)
from test_cases.fiber.devnet.lsp._hosted_outbound import (
    SharedHostedOutboundFixture,
    _active_target_tlcs,
)


def _payment_snapshot(payment, expected):
    """Bind a fresh result to the intended real payment, not only Success."""
    required = {
        "payment_hash",
        "payment_preimage",
        "status",
        "fee",
        "created_at",
        "last_updated_at",
        "failed_error",
        "custom_records",
    }
    if not isinstance(payment, dict) or not required <= payment.keys():
        raise ValueError("payment response is incomplete")
    assert payment["payment_hash"] == expected["hash"], payment
    assert payment["status"] == "Success", payment
    assert payment["payment_preimage"] == expected["preimage"], payment
    assert _number(payment["fee"]) == expected["fee"], payment
    assert payment["failed_error"] is None, payment
    return {
        "payment_hash": payment["payment_hash"],
        "payment_preimage": payment["payment_preimage"],
        "status": payment["status"],
        "fee": _number(payment["fee"]),
        "created_at": _number(payment["created_at"]),
        "last_updated_at": _number(payment["last_updated_at"]),
        "failed_error": payment["failed_error"],
        "custom_records": payment["custom_records"],
    }


def _query_error(body):
    error = body.get("error")
    if (
        not isinstance(error, dict)
        or type(error.get("code")) is not int
        or not isinstance(error.get("message"), str)
    ):
        raise ValueError("payment error response is incomplete")
    return error


def _assert_payment_error(body, protected, reason):
    assert "result" not in body, body
    error = _query_error(body)
    assert reason in error["message"].lower(), body
    encoded = json.dumps(error).lower()
    for payment in protected.values():
        assert payment["preimage"].removeprefix("0x").lower() not in encoded, body

    private_fields = {
        "payment_preimage",
        "status",
        "fee",
        "created_at",
        "last_updated_at",
        "failed_error",
        "custom_records",
        "routers",
    }

    def has_record(value):
        if isinstance(value, dict):
            return bool(private_fields & value.keys()) or any(
                has_record(v) for v in value.values()
            )
        if isinstance(value, list):
            return any(has_record(v) for v in value)
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except ValueError:
                return False
            return decoded != value and has_record(decoded)
        return False

    assert not has_record(error), body


def _assert_payment_missing(body, protected):
    _assert_payment_error(body, protected, "payment session not found")


def _assert_tenant_target_rejected(body, protected):
    _assert_payment_error(
        body, protected, "tenant token cannot query another tenant's state"
    )
    assert "payment session not found" not in body["error"]["message"].lower(), body


def _assert_query_funds(before, after, payments):
    """Check each tenant leg and the shared P leg, including idle tenants."""
    assert set(before) == set(after) == {"A", "T-A", "B", "T-B", "P", "T-P"}
    deltas = {key: 0 for key in before}
    for label, payment in payments.items():
        amount, upstream, fee = (
            payment["amount"],
            payment["upstream"],
            payment["fee"],
        )
        assert amount == 1_000_000 and upstream == amount + fee and fee == 5_000
        deltas[label] -= upstream
        deltas["T-" + label] += upstream
        deltas["P"] += amount
        deltas["T-P"] -= amount
    for key, delta in deltas.items():
        old, new = before[key], after[key]
        assert new["state"]["state_name"] == "ChannelReady", (key, new)
        assert new["channel_id"] == old["channel_id"], key
        assert new["channel_outpoint"] == old["channel_outpoint"], key
        assert not new["shutdown_transaction_hash"], (key, new)
        assert (
            _number(new["local_balance"]) - _number(old["local_balance"]) == delta
        ), key
        assert (
            _number(new["remote_balance"]) - _number(old["remote_balance"]) == -delta
        ), key
        assert (
            _number(new["offered_tlc_balance"])
            == _number(new["received_tlc_balance"])
            == 0
        ), key
        for payment in payments.values():
            assert not _active_target_tlcs(new, payment["hash"]), (key, new)
    for left, right in (("A", "T-A"), ("B", "T-B"), ("P", "T-P")):
        assert _number(after[left]["local_balance"]) == _number(
            after[right]["remote_balance"]
        )
        assert _number(after[left]["remote_balance"]) == _number(
            after[right]["local_balance"]
        )


class TestTenantPaymentQueries(SharedHostedOutboundFixture):
    """Topology: Hosted A & B --(500/500 CKB each)--> Public T --(1000/0 CKB)--> P."""

    tenant_labels = ("A", "B")

    def _fail_query(self, kind, message, **evidence):
        self.result = kind
        raise AssertionError(f"{kind}: {message} ({evidence})")

    def _query_payment(self, tenant, payment_hash, until, tenant_id=None):
        """Make one fresh HTTP get_payment request, returning JSON-RPC errors as data."""
        self._query_id = getattr(self, "_query_id", 0) + 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._query_id,
            "method": "get_payment",
            "params": [{"payment_hash": payment_hash}],
        }
        if tenant_id is not None:
            payload["params"][0]["tenant_id"] = tenant_id
        try:
            with self._budget(until, 2) as due:
                with requests.Session() as session:
                    session.trust_env = False
                    response = session.post(
                        tenant["client"].url,
                        headers=tenant["client"].other_params,
                        json=payload,
                        timeout=max(0.001, due - time.monotonic()),
                    )
                    body = response.json()
                if response.status_code != 200 or not isinstance(body, dict):
                    self._fail_query(
                        "observation_limit", "invalid HTTP/JSON-RPC response"
                    )
                if body.get("jsonrpc") != "2.0" or body.get("id") != payload["id"]:
                    self._fail_query("observation_limit", "unmatched JSON-RPC response")
                if ("result" in body) == ("error" in body):
                    self._fail_query(
                        "observation_limit",
                        "invalid JSON-RPC result/error envelope",
                        caller=tenant["label"],
                        response=body,
                    )
                return body
        except (requests.RequestException, ValueError) as error:
            self._fail_query(
                "observation_limit", f"query transport unavailable: {error!r}"
            )

    def _read_owned_payment(self, tenant, payment, until, tenant_id=None):
        body = self._query_payment(tenant, payment["hash"], until, tenant_id=tenant_id)
        if "error" in body:
            _query_error(body)
            self._fail_query(
                "assertion_failure",
                "owned payment query returned a business error",
                caller=tenant["label"],
                payment_hash=payment["hash"],
                response=body,
            )
        return _payment_snapshot(body["result"], payment)

    def _query_snapshot(self, payments, expected, before, until):
        with self._budget(until, 5):
            histories, invoices, signing = {}, {}, {}
            for tenant in self.tenants:
                label = tenant["label"]
                histories[label] = self._read_owned_payment(
                    tenant, payments[label], until
                )
                assert histories[label] == expected[label], (
                    label,
                    histories[label],
                    expected[label],
                )
                invoices[label] = self._rpc(
                    self.fiber2.client,
                    "get_invoice",
                    [{"payment_hash": payments[label]["hash"]}],
                    until,
                )
                assert invoices[label]["status"] == "Paid", invoices[label]
                signing[label] = self._signing(tenant, until)
                assert signing[label]["type"] == "NoSignatureRequired", signing[label]
            views = self._views(until)
            _assert_query_funds(before, views, payments)
            return {
                "histories": histories,
                "invoices": invoices,
                "signing": signing,
                "views": views,
                "finished": time.monotonic(),
            }

    def _prepare_query_payments(self):
        """Create two fresh outbound payments (A -> P and B -> P) on the shared topology."""
        self.result = "preparation_failure"
        payments = {}
        before = self._views(self.business_until)
        _assert_query_funds(before, before, payments)
        assert all(not view["pending_tlcs"] for view in before.values()), before
        for tenant in self.tenants:
            payments[tenant["label"]] = self._complete_outbound_payment(tenant)
            _assert_query_funds(before, self._views(self.business_until), payments)
        assert len({p["hash"] for p in payments.values()}) == 2
        expected = {
            label: _payment_snapshot(p["snapshot"], p) for label, p in payments.items()
        }
        self.result = "assertion_failure"
        until = min(
            self.business_until,
            time.monotonic() + 30,
            *(p["until"] for p in payments.values()),
        )
        return payments, expected, before, until

    @contextmanager
    def _query_observation(self):
        try:
            yield
        except (
            _PaymentBudgetExpired,
            requests.RequestException,
            OSError,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            self._fail_query(
                "observation_limit", f"query evidence unavailable: {error!r}"
            )

    def _assert_query_stability(self, payments, expected, before, until):
        first = previous = None
        count = 0
        while time.monotonic() < until:
            sample = self._query_snapshot(payments, expected, before, until)
            finished = sample["finished"]
            if previous is not None and finished - previous > 2:
                self._fail_query(
                    "observation_limit",
                    "complete sample interval exceeded 2 seconds",
                )
            if first is None:
                first = finished
            previous = finished
            count += 1
            if finished - first >= 5 and count >= 3:
                audit = [
                    json.loads(line)
                    for line in (self.evidence_dir / "observations.jsonl")
                    .read_text()
                    .splitlines()
                ]
                for method in ("new_invoice", "send_payment"):
                    assert (
                        sum(
                            row.get("stage") == "rpc" and row.get("method") == method
                            for row in audit
                        )
                        == 2
                    )
                self.result = "passed"
                return
            self._pause(until, 1)
        self._fail_query("observation_limit", "query stability evidence incomplete")

    # TEST-MAP: LSP-TENANT-QUERY-04
    def test_default_payment_namespace_is_isolated(self):
        """
        Topology: Hosted A & B --(500/500 CKB)--> Public T --(1000/0 CKB)--> P.
        1. A and B each complete a 1,000,000 Shannon outbound payment to P (fee=5,000).
        2. Each tenant reads its own payment, gets payment session not found for the other, and re-reads its own.
        3. Verify payment history, Paid invoices, six-endpoint funds, and zero locks stay stable >= 5s.
        """
        payments, expected, before, until = self._prepare_query_payments()
        with self._query_observation():
            self._query_snapshot(payments, expected, before, until)
            for tenant in self.tenants:
                label = tenant["label"]
                other = "B" if label == "A" else "A"
                assert self._read_owned_payment(tenant, payments[label], until) == (
                    expected[label]
                )
                missing = self._query_payment(tenant, payments[other]["hash"], until)
                _assert_payment_missing(missing, payments)
                assert self._read_owned_payment(tenant, payments[label], until) == (
                    expected[label]
                )
            self._assert_query_stability(payments, expected, before, until)

    # TEST-MAP: LSP-TENANT-QUERY-05
    def test_explicit_payment_target_rejects_other_tenant(self):
        """
        Topology: Hosted A & B --(500/500 CKB)--> Public T --(1000/0 CKB)--> P.
        1. A and B each complete a 1,000,000 Shannon outbound payment to P.
        2. Each tenant queries with explicit own tenant_id (succeeds) and other tenant_id (rejected).
        3. Verify history, Paid invoices, and six-endpoint funds stay stable >= 5s.
        """
        payments, expected, before, until = self._prepare_query_payments()
        with self._query_observation():
            self._query_snapshot(payments, expected, before, until)
            by_label = {tenant["label"]: tenant for tenant in self.tenants}
            for label, tenant in by_label.items():
                other = "B" if label == "A" else "A"
                own_id = tenant["status"]["tenant_id"]
                assert (
                    self._read_owned_payment(
                        tenant, payments[label], until, tenant_id=own_id
                    )
                    == expected[label]
                )
                denied = self._query_payment(
                    tenant,
                    payments[other]["hash"],
                    until,
                    tenant_id=by_label[other]["status"]["tenant_id"],
                )
                _assert_tenant_target_rejected(denied, payments)
                assert (
                    self._read_owned_payment(
                        tenant, payments[label], until, tenant_id=own_id
                    )
                    == expected[label]
                )
            self._assert_query_stability(payments, expected, before, until)

    # TEST-MAP: LSP-TENANT-QUERY-06
    def test_operator_payment_query_selects_explicit_tenant(self):
        """
        Topology: Hosted A & B --(500/500 CKB)--> Public T --(1000/0 CKB)--> P.
        1. A and B each complete a 1,000,000 Shannon outbound payment to P.
        2. Operator queries each payment with owner tenant_id (succeeds) and other tenant_id (missing).
        3. Operator re-reads owner record and verifies >= 5s stability across all six endpoints.
        """
        payments, expected, before, until = self._prepare_query_payments()
        with self._query_observation():
            self._query_snapshot(payments, expected, before, until)
            operator = {"label": "operator", "client": self.fiber1.client}
            assert all(
                operator["client"].other_params["Authorization"]
                != tenant["client"].other_params["Authorization"]
                for tenant in self.tenants
            )
            by_label = {tenant["label"]: tenant for tenant in self.tenants}
            for label, tenant in by_label.items():
                own_id = tenant["status"]["tenant_id"]
                other = "B" if label == "A" else "A"
                assert (
                    self._read_owned_payment(
                        operator, payments[label], until, tenant_id=own_id
                    )
                    == expected[label]
                )
                missing = self._query_payment(
                    operator,
                    payments[label]["hash"],
                    until,
                    tenant_id=by_label[other]["status"]["tenant_id"],
                )
                _assert_payment_missing(missing, payments)
                assert (
                    self._read_owned_payment(
                        operator, payments[label], until, tenant_id=own_id
                    )
                    == expected[label]
                )
            self._assert_query_stability(payments, expected, before, until)
