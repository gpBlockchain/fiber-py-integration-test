"""Shared helpers for Hosted invoice cancellation and tenant query isolation."""

import hashlib
import json
from pathlib import Path
import socket
import time

import yaml

from framework.util import get_project_root
from test_cases.fiber.devnet.lsp._delayed_payment_base import _number, _outpoint
from test_cases.fiber.devnet.lsp._hosted_tenant_fixture import (
    HostedTenantFixture,
    SharedHostedTenantFixture,
)

AMOUNT = 1_000_000
FEE_CAP = 10_000


def _ckb_hash(preimage):
    return (
        "0x"
        + hashlib.blake2b(
            bytes.fromhex(preimage.removeprefix("0x")),
            digest_size=32,
            person=b"ckb-default-hash",
        ).hexdigest()
    )


class _CancellationMixin:
    tenant_labels = ("A",)

    def _new_hold(self, tenant, label, until):
        preimage = self.generate_random_preimage()
        payment_hash = _ckb_hash(preimage)
        params = {
            "amount": hex(AMOUNT),
            "currency": "Fibd",
            "expiry": hex(3600),
            "final_expiry_delta": hex(14_400_000),
            "payment_hash": payment_hash,
            "hash_algorithm": "ckb_hash",
            "allow_trampoline_routing": True,
            "allow_mpp": False,
        }
        assert "payment_preimage" not in params
        invoice = self._rpc(tenant["client"], "new_invoice", [params], until)
        assert invoice["invoice"]["data"]["payment_hash"] == payment_hash
        assert self._invoice(tenant, {"hash": payment_hash}, until)["status"] == "Open"
        now_ms = int(time.time() * 1000)
        authorization = {
            "payment_hash": payment_hash,
            "hash_algorithm": "ckb_hash",
            "inbound": True,
            "amount": AMOUNT,
            "expires_at_ms": now_ms + 3_600_000,
            "min_tlc_expiry_delta_ms": 900_000,
            "max_tlc_expiry_ms": now_ms + 172_800_000,
        }
        self._control(
            tenant,
            "invoice",
            until,
            {"authorization": authorization, "preimage": preimage},
        )
        payment = {
            "tenant": tenant,
            "hash": payment_hash,
            "preimage": preimage,
            "invoice": invoice["invoice_address"],
            "amount": AMOUNT,
            "invoice_expiry": _number(invoice["invoice"]["data"]["timestamp"])
            + 3_600_000,
            "authorization": authorization,
        }
        self.payments[label] = payment
        return payment

    def _invoice(self, tenant, payment, until):
        return self._rpc(
            tenant["client"], "get_invoice", [{"payment_hash": payment["hash"]}], until
        )

    def _cancel(self, tenant, payment, until):
        token = tenant["client"].other_params["Authorization"]
        assert (
            token.startswith("Bearer ")
            and token != self.fiber1.client.other_params["Authorization"]
        )
        result = self._rpc(
            tenant["client"],
            "cancel_invoice",
            [{"payment_hash": payment["hash"]}],
            until,
        )
        assert result["status"] == "Cancelled", result
        assert self._invoice(tenant, payment, until)["status"] == "Cancelled"
        return result

    def _authorize_cancellation(self, tenant, payment, until):
        self._control(
            tenant,
            "cancel",
            until,
            {"payment_hash": payment["hash"]},
        )

    def _payment(self, payment, until):
        return self._rpc(
            self.fiber2.client,
            "get_payment",
            [{"payment_hash": payment["hash"]}],
            until,
        )

    def _send_payment(self, payment, until):
        result = self._rpc(
            self.fiber2.client,
            "send_payment",
            [
                {
                    "invoice": payment["invoice"],
                    "max_fee_amount": hex(FEE_CAP),
                    "tlc_expiry_limit": hex(86_400_000),
                    "timeout": hex(120),
                }
            ],
            until,
        )
        assert result["payment_hash"] == payment["hash"], result
        payment["sent"] = time.monotonic()
        return result

    def _observe(self, payment, until):
        views = self._views(until)
        payer = self._payment(payment, until)
        invoice = self._invoice(payment["tenant"], payment, until)
        tip = _number(self._rpc(self.node.rpcUrl, "get_tip_block_number", [], until))
        self._health(tip)
        for key, view in views.items():
            assert view["state"]["state_name"] == "ChannelReady", (key, view)
            assert view["channel_outpoint"] == self.baseline[key]["channel_outpoint"]
            assert not view["shutdown_transaction_hash"]
        for key in ("P",) + tuple("T-" + t["label"] for t in self.tenants):
            cell = self._rpc(
                self.node.rpcUrl,
                "get_live_cell",
                [_outpoint(self.baseline[key]["channel_outpoint"]), False],
                until,
            )
            assert cell["status"] == "live", (key, cell)
        return self._record(
            "cancel_sample",
            hash=payment["hash"],
            views=views,
            payer=payer,
            invoice=invoice,
            tip=tip,
        )

    @staticmethod
    def _active_tlcs(view):
        active = []
        for tlc in view["pending_tlcs"]:
            status = tlc.get("status")
            if isinstance(status, dict):
                state = next(iter(status.values()), None)
            else:
                state = status
            if state != "RemoveAckConfirmed":
                active.append(tlc)
        return active

    def _assert_settled_funds(self, sample, recipient, amount, fee):
        assert 0 <= fee <= FEE_CAP
        expected = {key: 0 for key in self.baseline}
        if recipient is not None:
            expected.update(
                {
                    "P": -(amount + fee),
                    "T-P": amount + fee,
                    "T-" + recipient: -amount,
                    recipient: amount,
                }
            )
        views = sample["views"]
        for key, view in views.items():
            original = self.baseline[key]
            assert (
                _number(view["local_balance"]) - _number(original["local_balance"])
                == expected[key]
            ), key
            assert (
                _number(view["remote_balance"]) - _number(original["remote_balance"])
                == -expected[key]
            ), key
            assert _number(view["offered_tlc_balance"]) == 0, key
            assert _number(view["received_tlc_balance"]) == 0, key
            assert not self._active_tlcs(view), key
        for key in ("A", "B"):
            if key in views:
                assert (
                    views[key]["local_balance"] == views["T-" + key]["remote_balance"]
                )
                assert (
                    views[key]["remote_balance"] == views["T-" + key]["local_balance"]
                )
        assert views["P"]["local_balance"] == views["T-P"]["remote_balance"]
        assert views["P"]["remote_balance"] == views["T-P"]["local_balance"]
        lsp_income = sum(expected[k] for k in expected if k.startswith("T-"))
        assert lsp_income == fee

    def _no_old_release(self, payment):
        for tenant in self.tenants:
            audit = tenant["gate"].audit_snapshot()["requests"]
            assert not any(
                r["method"] in ("settle_invoice", "create_preimage")
                and payment["hash"] in json.dumps(r["params"])
                for r in audit
            ), audit

    def _wait_new_payment_settles(self, payment, until):
        tenant = payment["tenant"]
        config = yaml.load(
            Path(self.fiber1.fiber_config_path).read_text(), Loader=yaml.BaseLoader
        )
        scripts = {item["name"]: item for item in config["fiber"]["scripts"]}
        configured = self._control(
            tenant,
            "preimage-configure-deployed",
            until,
            {
                "config": {
                    "url": self.node.rpcUrl,
                    "scripts": scripts,
                    "contracts": str(
                        Path(get_project_root()) / "source/contract/fiber"
                    ),
                    "audit": str(
                        self.evidence_dir / f"{tenant['label']}-preimage-chain.jsonl"
                    ),
                }
            },
        )
        assert configured["configured"] is True, configured
        self._send_payment(payment, until)
        while True:
            sample = self._observe(payment, until)
            assert sample["payer"]["status"] != "Failed", sample
            if sample["invoice"]["status"] == "Received":
                records = self._control(tenant, "records", until)
                if any(
                    r["complete"]
                    and not r["for_remote"]
                    and any(t["payment_hash"] == payment["hash"] for t in r["tlcs"])
                    for r in records
                ):
                    break
            self._pause(until, 0.2)
        released = self._control(
            tenant,
            "release-preimage-deployed",
            until,
            {"payment_hash": payment["hash"], "preimage": payment["preimage"]},
        )
        assert released == {"released": True}, released
        while True:
            sample = self._observe(payment, until)
            assert sample["payer"]["status"] != "Failed", sample
            if (
                sample["payer"]["status"] == "Success"
                and sample["invoice"]["status"] == "Paid"
                and all(not self._active_tlcs(v) for v in sample["views"].values())
            ):
                break
            self._pause(until, 0.2)
        fee = _number(sample["payer"]["fee"])
        self._assert_settled_funds(sample, tenant["label"], payment["amount"], fee)
        stable_start = time.monotonic()
        while time.monotonic() < stable_start + 5:
            self._pause(until, 1)
            stable = self._observe(payment, until)
            assert stable["payer"]["status"] == "Success"
            assert stable["invoice"]["status"] == "Paid"
            self._assert_settled_funds(stable, tenant["label"], payment["amount"], fee)
        return sample

    def _sdk_control(self, tenant, operation, until, values):
        payload = {"operation": operation, "channel_id": tenant["channel_id"], **values}
        with self._budget(until, 10) as due:
            with socket.create_connection(
                ("127.0.0.1", tenant["control_port"]),
                timeout=max(0.001, due - time.monotonic()),
            ) as conn:
                conn.sendall((json.dumps(payload) + "\n").encode())
                data = b""
                while b"\n" not in data:
                    conn.settimeout(max(0.001, due - time.monotonic()))
                    part = conn.recv(65536)
                    assert part, "SDK control closed without reply"
                    data += part
        body = json.loads(data.split(b"\n", 1)[0])
        tenant["control_calls"].append((operation, time.monotonic()))
        self._record("control", label=tenant["label"], payload=payload, response=body)
        assert "error" not in body, body
        return body["result"]

    def _configure_chain(self, tenant, until):
        config = yaml.load(
            Path(self.fiber1.fiber_config_path).read_text(), Loader=yaml.BaseLoader
        )
        scripts = {item["name"]: item for item in config["fiber"]["scripts"]}
        result = self._sdk_control(
            tenant,
            "preimage-configure-deployed",
            until,
            {
                "config": {
                    "url": self.node.rpcUrl,
                    "scripts": scripts,
                    "contracts": str(
                        Path(get_project_root()) / "source/contract/fiber"
                    ),
                    "audit": str(
                        self.evidence_dir / f"{tenant['label']}-independent-chain.jsonl"
                    ),
                }
            },
        )
        assert result["configured"] is True

    def _safe_release(self, tenant, payment, until):
        while True:
            records = self._control(tenant, "records", until)
            latest = next(
                (r for r in reversed(records) if r["complete"] and not r["for_remote"]),
                None,
            )
            if latest is not None and any(
                t["payment_hash"] == payment["hash"] for t in latest["tlcs"]
            ):
                break
            self._pause(until, 0.1)
        while True:
            invoice = self._invoice(tenant, payment, until)
            if invoice["status"] == "Received":
                break
            self._pause(until, 0.1)
        result = self._sdk_control(
            tenant,
            "release-preimage-deployed",
            until,
            {
                "payment_hash": payment["hash"],
                "preimage": payment["preimage"],
            },
        )
        assert result["released"] is True

    def _wait_terminal(self, payment, expected_payment, expected_invoice, until):
        while True:
            sample = self._observe(payment, until)
            if (
                sample["payer"]["status"] == expected_payment
                and sample["invoice"]["status"] == expected_invoice
            ):
                if all(
                    not self._active_tlcs(v)
                    and _number(v["offered_tlc_balance"]) == 0
                    and _number(v["received_tlc_balance"]) == 0
                    for v in sample["views"].values()
                ):
                    return sample
            self._pause(until, 0.1)


class CancellationTestBase(_CancellationMixin, HostedTenantFixture):
    """Per-method isolated Hosted invoice cancellation base."""


class SharedCancellationTestBase(_CancellationMixin, SharedHostedTenantFixture):
    """Class-shared Hosted invoice cancellation & tenant query base."""
