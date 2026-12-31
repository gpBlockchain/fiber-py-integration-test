"""Hosted LSP signing-deadline exits, funding aborts, and no-preimage outcomes.

Traces Fiber PR #1623 (LSP support) on unmodified release fnn.
- TestChannelOpeningDeadline covers LSP-TIMEOUT-01..05 (opening & external funding aborts).
- TestPaymentSigningDeadline covers LSP-TIMEOUT-06..08, 10..13 (post-opening TLC safety
  deadlines, competing force-closes, and loser recovery) using real P -> T -> A payments
  and ClusterClock wall-time advancement.
"""

import copy
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import tempfile
import time

import requests

from framework.cluster_clock import ClusterClock, resolve_faketime_library
from framework.helper.ckb_transaction import (
    raw_transaction_hash as _raw_transaction_hash,
)
from test_cases.fiber.devnet.lsp._aborted_opening import (
    aborted_opening_snapshot,
    replay_activity,
)
from test_cases.fiber.devnet.lsp._commitment_broadcast_gate import (
    CommitmentBroadcastGate,
    REMOTE_ERROR,
)
from test_cases.fiber.devnet.lsp._competing_close_observer import CompetingCloseObserver
from test_cases.fiber.devnet.lsp._funding_spend_gate import (
    FundingSpendGate,
    find_funding_trace_poll,
    require_funding_trace_before_close,
)
from test_cases.fiber.devnet.lsp._lsp_test import (
    ChannelSigningTestBase,
    stop_agent,
)
from test_cases.fiber.devnet.lsp._opening_replay import (
    assert_channel_gone,
    direct_tenant_rpc,
    opening_applied_receipt,
)
from test_cases.fiber.devnet.watch_tower._hosted_wallet import sign_wallet_funding

WALLET_HOLD_TESTS = {
    "test_external_funding_timeout_aborts_opening",
    "test_late_wallet_submission_after_abort",
}
STALE_FUNDING_TIMER_TEST = "test_stale_external_funding_timer_keeps_opening_alive"
FUNDING_SPEND_TESTS = {
    "test_opening_signature_timeout_aborts_before_broadcast",
    "test_late_channel_signature_after_abort",
}
ISOLATED_CLOSE_TESTS = {
    "test_node_protects_without_any_submission",
    "test_force_close_uses_commitment_with_target_tlc",
    "test_remote_side_recovers_after_local_force_close",
}
OBSERVED_CLOSE_TESTS = {
    "test_signature_after_deadline_is_not_applied",
    "test_no_preimage_outcome_after_close",
}
RECOVERY_TEST = "test_checkpoint_b_loser_recovers_remote_close"

FUNDING_TRACING_DEPTH = 4
FUNDING_TRACING_POLL_SECONDS = 4
# Release fnn runs CHECK_CHANNELS_INTERVAL every 60s and CHECK_CHANNELS_SHUTDOWN_INTERVAL
# every 300s. Keep wait windows above one full interval plus scheduling margin.
RELEASE_PROTECTION_WAIT_SECONDS = 90
RELEASE_SHUTDOWN_RECOVERY_SECONDS = 330
DEFAULT_FINAL_EXPIRY_DELTA_MS = 14_400_000
LONGER_FINAL_EXPIRY_DELTA_MS = 79_200_000
DEFAULT_TLC_EXPIRY_LIMIT_MS = 86_400_000
LONGER_TLC_EXPIRY_LIMIT_MS = 172_800_000


class _RecoveryBudgetExpired(BaseException):
    """An absolute test deadline that HTTP libraries cannot silently retry."""


def ckb_hash(preimage):
    """Fiber's default CkbHash: blake2b-256 with the CKB personalization."""
    return (
        "0x"
        + hashlib.blake2b(
            bytes.fromhex(preimage.replace("0x", "")),
            digest_size=32,
            person=b"ckb-default-hash",
        ).hexdigest()
    )


class _DeadlineHelpersMixin:
    """Shared bounded RPC, miner, and channel-inspection helpers for deadline suites."""

    def _init_scratch_dir(self, prefix):
        scratch = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(scratch.cleanup)
        return Path(scratch.name)

    def _remaining(self, until, cap=10):
        remaining = until - time.monotonic()
        assert remaining > 0, "deadline observation budget exhausted"
        return min(cap, remaining)

    def _isolated_rpc(self, client, method, params, until):
        url = client if isinstance(client, str) else client.url
        headers = {} if isinstance(client, str) else client.other_params
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(
                url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 81, "method": method, "params": params},
                timeout=self._remaining(until),
            )
            response.raise_for_status()
            body = response.json()
        self._remaining(until)
        assert "error" not in body and "result" in body, (method, body)
        return body["result"]

    def _isolated_view(self, client, until):
        channels = self._isolated_rpc(
            client, "list_channels", [{"include_closed": True}], until
        )["channels"]
        matches = [c for c in channels if c["channel_id"] == self.channel_id]
        assert len(matches) == 1, channels
        return matches[0]

    def _isolated_status(self, until):
        return self._isolated_rpc(
            self.client,
            "get_channel_signing_status",
            [{"channel_id": self.channel_id}],
            until,
        )["status"]

    def _isolated_records(self, until):
        payload = {"operation": "records", "channel_id": self.channel_id}
        with socket.create_connection(
            ("127.0.0.1", self.tenant["control_port"]),
            timeout=self._remaining(until),
        ) as connection:
            connection.sendall((json.dumps(payload) + "\n").encode())
            data = b""
            while b"\n" not in data:
                connection.settimeout(self._remaining(until))
                part = connection.recv(65536)
                assert part, "SDK records connection closed without a reply"
                data += part
            reply = json.loads(data.split(b"\n", 1)[0])
        self._remaining(until)
        assert "error" not in reply, reply
        return reply["result"]

    def _channel_view(self, client):
        channels = client.list_channels({"include_closed": True})["channels"]
        return next((c for c in channels if c["channel_id"] == self.channel_id), None)

    def _funding_outpoint(self, view):
        raw = bytes.fromhex(view["channel_outpoint"][2:])
        return {
            "tx_hash": "0x" + raw[:32].hex(),
            "index": hex(int.from_bytes(raw[32:], "little")),
        }

    def _commitment_hash(self, client):
        view = self._channel_view(client)
        assert view is not None, "channel disappeared"
        return view["latest_commitment_transaction_hash"]

    def _invoice_status(self, payment_hash):
        return self.client.get_invoice({"payment_hash": payment_hash})["status"]

    def _submit_raw(self, submission, timeout=10):
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(
                self.client.url,
                headers=self.client.other_params,
                json={
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "submit_channel_signature",
                    "params": [submission],
                },
                timeout=timeout,
            )
        response.raise_for_status()
        return response.json()

    def _assert_not_applied(self, body):
        assert body.get("result") is None, body
        assert "error" in body, body

    def _stop_owned_miner(self, until):
        pid = self.node.ckb_miner_pid
        self.node.stop_miner()
        if pid <= 0:
            return pid
        while True:
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    return pid
            except ChildProcessError:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return pid
            time.sleep(min(0.05, self._remaining(until)))

    @contextmanager
    def _recovery_budget(self, until, cap):
        now = time.monotonic()
        previous = signal.getitimer(signal.ITIMER_REAL)
        old_handler = signal.getsignal(signal.SIGALRM)
        depth = getattr(self, "_recovery_alarm_depth", 0)
        assert not previous[0] or depth, "another timer owns SIGALRM"
        old_due = now + previous[0] if previous[0] else None
        due = min(until, now + cap, getattr(self, "recovery_until", float("inf")))
        if old_due is not None:
            due = min(due, old_due)
        if due <= now:
            raise _RecoveryBudgetExpired("absolute recovery deadline exhausted")

        def expired(*_args):
            raise _RecoveryBudgetExpired(f"recovery operation exceeded {due:.6f}")

        self._recovery_alarm_depth = depth + 1
        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, max(0.000001, due - time.monotonic()))
        try:
            yield due
            if time.monotonic() > due:
                raise _RecoveryBudgetExpired("late recovery result is diagnostic only")
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)
            self._recovery_alarm_depth = depth
            if old_due is not None and old_due > time.monotonic():
                signal.setitimer(signal.ITIMER_REAL, old_due - time.monotonic())


class TestChannelOpeningDeadline(_DeadlineHelpersMixin, ChannelSigningTestBase):
    """Opening and external-funding abort boundaries on unmodified release fnn."""

    agent_extra_args = ("--ack-held-events",)
    opening_window_seconds = 180
    opening_window_margin = 60
    fiber_config_extra = {
        "funding_timeout_seconds": 180,
        "external_funding_timeout_seconds": 60,
    }

    def setup_method(self, method):
        self.funding_spend_gate = None
        self.complete_opening_before_wallet = False
        self.submit_external_funding = True
        self.start_fiber_config = dict(ChannelSigningTestBase.start_fiber_config)
        if method.__name__ in FUNDING_SPEND_TESTS:
            self.funding_spend_evidence = self._init_scratch_dir(
                f"lsp-{method.__name__}-"
            )
            self.funding_spend_gate = FundingSpendGate(
                self.node.rpcUrl,
                self.funding_spend_evidence / "ckb-proxy.jsonl",
                _raw_transaction_hash,
            )
            self.addCleanup(self.funding_spend_gate.close)
            self.funding_spend_setup_until = time.monotonic() + 240
            self.complete_opening_before_wallet = True
            self.submit_external_funding = False
            self.start_fiber_config = {
                **self.start_fiber_config,
                "ckb_rpc_url": self.funding_spend_gate.url,
            }
        try:
            super().setup_method(method)
        except BaseException:
            if self.funding_spend_gate is not None:
                self.doCleanups()
            raise

    def setUp(self):
        if self._testMethodName in WALLET_HOLD_TESTS:
            self.submit_external_funding = False
        elif self._testMethodName == STALE_FUNDING_TIMER_TEST:
            self.complete_opening_before_wallet = True
            self.submit_external_funding = False
        super().setUp()

    def _abort_entry(self, client):
        """The synthesized failure entry only, never the in-progress opening."""
        channels = client.list_channels({"only_pending": True})["channels"]
        entry = next((c for c in channels if c["channel_id"] == self.channel_id), None)
        if entry is None:
            return None
        state = entry["state"]
        if (
            state["state_name"] == "Closed"
            and "FUNDING_ABORTED" in state["state_flags"]
        ):
            return entry
        return None

    def _wait_abort(self, timeout):
        deadline = time.monotonic() + timeout
        entry = None
        while time.monotonic() < deadline:
            if self._channel_view(self.client) is None:
                entry = self._abort_entry(self.client)
                if entry is not None:
                    return entry
            time.sleep(1)
        assert False, f"opening was not aborted within {timeout}s: {entry}"

    def _assert_funding_aborted(self, entry):
        assert entry is not None
        assert entry["state"]["state_name"] == "Closed", entry
        assert "FUNDING_ABORTED" in entry["state"]["state_flags"], entry
        assert entry.get("failure_detail"), entry
        assert entry.get("channel_outpoint") is None, entry

    def _assert_inputs_unspent(self, unsigned_tx):
        ckb = self.node.getClient()
        for cell_input in unsigned_tx["inputs"]:
            previous = cell_input["previous_output"]
            cell = ckb.get_live_cell(previous["index"], previous["tx_hash"])
            assert cell["status"] == "live", (previous, cell)

    def _assert_funding_opening_pending(self, sample):
        channel = sample["channel"]
        assert channel["state"]["state_name"] in {
            "NegotiatingFunding",
            "CollaboratingFundingTx",
            "SigningCommitment",
            "AwaitingTxSignatures",
            "AwaitingChannelReady",
        }, channel
        assert not channel["failure_detail"], channel

    def _funding_spend_sample(self, funding_hash, inputs, until):
        started = time.monotonic()
        ckb = self.node.rpcUrl
        pending = self._isolated_rpc(
            self.client, "list_channels", [{"only_pending": True}], until
        )["channels"]
        channel_observed_at = time.monotonic()
        matches = [row for row in pending if row["channel_id"] == self.channel_id]
        assert len(matches) == 1, ("missing or duplicate opening record", pending)
        original = self._isolated_rpc(ckb, "get_transaction", [funding_hash], until)
        assert original is None or original["tx_status"]["status"] == "unknown", (
            "original funding reached real CKB",
            original,
        )
        cells = [
            self._isolated_rpc(ckb, "get_live_cell", [point, False], until)
            for point in inputs
        ]
        tip = self._isolated_rpc(ckb, "get_tip_block_number", [], until)
        assert self.tenant["agent"].poll() is None
        assert not self.funding_spend_gate.errors, self.funding_spend_gate.errors
        return {
            "started": started,
            "channel_observed_at": channel_observed_at,
            "channel": matches[0],
            "original": original,
            "cells": cells,
            "tip": tip,
        }

    def _wait_funding_trace_poll(self, funding_hash, point, tip, spent, until):
        since = time.monotonic()
        while time.monotonic() < until:
            reads = find_funding_trace_poll(
                self.funding_spend_gate.read_events(),
                funding_hash,
                point,
                tip,
                spent=spent,
                since=since,
            )
            if reads:
                return
            time.sleep(max(0, min(0.15, until - time.monotonic())))
        raise AssertionError(
            f"funding tracer did not complete its poll at {tip}, spent={spent}"
        )

    def _funding_conflict(self, unsigned, point, wallet_output):
        """Build and sign a competing wallet tx spending the exact funding UTXO."""
        capacity = int(wallet_output["capacity"], 16)
        return sign_wallet_funding(
            self,
            {
                "version": "0x0",
                "cell_deps": unsigned["cell_deps"],
                "header_deps": [],
                "inputs": [{"since": "0x0", "previous_output": point}],
                "outputs": [{**wallet_output, "capacity": hex(capacity - 10_000)}],
                "outputs_data": ["0x"],
                "witnesses": ["0x10000000100000001000000010000000"],
            },
            self.tenant["private_key"],
        )

    def _prepare_traceable_opening(self):
        unsigned = self.tenant["opened"]["unsigned_funding_tx"]
        funding_hash = _raw_transaction_hash(unsigned)
        self.funding_spend_gate.arm(funding_hash)
        self._wait_for_opening_commitment(self.tenant)
        return unsigned, funding_hash

    def _abort_opening_on_confirmed_spend(self, unsigned, funding_hash):
        ckb = self.node.rpcUrl
        until = self.funding_spend_setup_until
        inputs = [entry["previous_output"] for entry in unsigned["inputs"]]
        opening = self._channel(self.client)
        created_at = int(opening["created_at"], 16) / 1000
        created = time.monotonic() + created_at - time.time()
        signed_funding = sign_wallet_funding(self, unsigned, self.tenant["private_key"])
        funded = self._isolated_rpc(
            self.client,
            "submit_signed_funding_tx",
            [{"channel_id": self.channel_id, "signed_funding_tx": signed_funding}],
            until,
        )
        submitted = time.monotonic()
        assert (
            submitted
            < created + self.fiber_config_extra["external_funding_timeout_seconds"]
        )
        assert submitted < created + self.opening_window_seconds
        assert funded["funding_tx_hash"] == funding_hash, funded
        assert funded["channel_id"] == self.channel_id, funded
        while not self.funding_spend_gate.blocked:
            time.sleep(min(0.1, self._remaining(until)))
        complete = self.funding_spend_gate.blocked[0]
        assert _raw_transaction_hash(complete) == funding_hash
        pool_check = self._isolated_rpc(ckb, "test_tx_pool_accept", [complete], until)
        assert pool_check is not None

        first = self._funding_spend_sample(funding_hash, inputs, until)
        assert time.monotonic() < created + self.opening_window_seconds
        wallets = [
            (point, cell["cell"]["output"])
            for point, cell in zip(inputs, first["cells"])
            if cell["status"] == "live"
            and cell["cell"]["output"]["lock"] == self.tenant["shutdown_script"]
            and cell["cell"]["output"]["type"] is None
        ]
        assert wallets, first
        point, output = wallets[0]
        parent = self._isolated_rpc(ckb, "get_transaction", [point["tx_hash"]], until)
        assert parent["tx_status"]["status"] == "committed", parent
        conflict = self._funding_conflict(unsigned, point, output)
        conflict_hash = _raw_transaction_hash(conflict)
        assert conflict_hash != funding_hash

        # Cross the 180s opening window and verify live inputs keep opening pending.
        across = created + self.opening_window_seconds + 10
        sample = first
        while True:
            self._assert_funding_opening_pending(sample)
            assert all(cell["status"] == "live" for cell in sample["cells"]), sample
            if time.monotonic() >= across:
                break
            time.sleep(max(0, min(0.75, across - time.monotonic())))
            sample = self._funding_spend_sample(funding_hash, inputs, across + 5)
        sample = self._funding_spend_sample(funding_hash, inputs, across + 5)
        assert sample["started"] >= across
        self._assert_funding_opening_pending(sample)
        assert all(cell["status"] == "live" for cell in sample["cells"]), sample
        assert int(sample["tip"], 16) > int(first["tip"], 16), (first, sample)

        # Commit a competing spend of the same wallet UTXO and mine to tracing depth.
        commit_until = time.monotonic() + 60
        self._stop_owned_miner(commit_until)
        assert (
            self._isolated_rpc(ckb, "send_transaction", [conflict], commit_until)
            == conflict_hash
        )
        pool_tx = self._isolated_rpc(
            ckb, "get_transaction", [conflict_hash], commit_until
        )
        assert pool_tx["tx_status"]["status"] in {"pending", "proposed"}, pool_tx
        pool = self._funding_spend_sample(funding_hash, inputs, commit_until)
        self._wait_funding_trace_poll(
            funding_hash,
            point,
            pool["tip"],
            False,
            min(commit_until, time.monotonic() + 3 * FUNDING_TRACING_POLL_SECONDS),
        )
        pool = self._funding_spend_sample(funding_hash, inputs, commit_until)
        self._assert_funding_opening_pending(pool)
        assert all(cell["status"] == "live" for cell in pool["cells"]), pool

        while pool_tx["tx_status"]["status"] != "committed":
            with self._recovery_budget(commit_until, 12):
                self.Miner.miner_with_version(self.node, "0x0")
            pool_tx = self._isolated_rpc(
                ckb, "get_transaction", [conflict_hash], commit_until
            )
            assert pool_tx["tx_status"]["status"] in {
                "pending",
                "proposed",
                "committed",
            }, pool_tx
        confirmed = time.monotonic()
        until = confirmed + 60
        status = pool_tx["tx_status"]
        height = int(status["block_number"], 16)
        block = self._isolated_rpc(ckb, "get_block_by_number", [hex(height)], until)
        assert block["header"]["hash"] == status["block_hash"]
        chain_txs = [tx for tx in block["transactions"] if tx["hash"] == conflict_hash]
        assert len(chain_txs) == 1, chain_txs
        assert [entry["previous_output"] for entry in chain_txs[0]["inputs"]] == [point]

        anchored = self._funding_spend_sample(funding_hash, inputs, until)
        assert int(anchored["tip"], 16) == height, anchored
        self._assert_funding_opening_pending(anchored)
        spent = anchored["cells"][inputs.index(point)]
        assert spent["status"] != "live" and spent["cell"] is None, spent
        self._wait_funding_trace_poll(
            funding_hash,
            point,
            anchored["tip"],
            True,
            min(until, confirmed + 3 * FUNDING_TRACING_POLL_SECONDS),
        )
        for depth in range(1, FUNDING_TRACING_DEPTH):
            with self._recovery_budget(until, 12):
                self.Miner.miner_with_version(self.node, "0x0")
            sample = self._funding_spend_sample(funding_hash, inputs, until)
            assert int(sample["tip"], 16) == height + depth, sample
            self._assert_funding_opening_pending(sample)
        self._wait_funding_trace_poll(
            funding_hash,
            point,
            sample["tip"],
            True,
            min(until, time.monotonic() + 3 * FUNDING_TRACING_POLL_SECONDS),
        )
        self._assert_funding_opening_pending(
            self._funding_spend_sample(funding_hash, inputs, until)
        )

        final_tip = hex(height + FUNDING_TRACING_DEPTH)
        final_mining_started = time.monotonic()
        with self._recovery_budget(until, 12):
            self.Miner.miner_with_version(self.node, "0x0")
        while True:
            sample = self._funding_spend_sample(funding_hash, inputs, until)
            assert sample["tip"] == final_tip, sample
            if sample["channel"]["state"]["state_name"] == "Closed":
                break
            self._assert_funding_opening_pending(sample)
            time.sleep(min(0.25, self._remaining(until)))

        require_funding_trace_before_close(
            self.funding_spend_gate.read_events(),
            funding_hash,
            point,
            final_tip,
            since=final_mining_started,
            closed_at=sample["channel_observed_at"],
        )
        entry = sample["channel"]
        self._assert_funding_aborted(entry)
        assert (
            "funding input spent by another committed transaction"
            in entry["failure_detail"].lower()
        ), entry
        active = self._isolated_rpc(self.client, "list_channels", [{}], until)[
            "channels"
        ]
        assert all(row["channel_id"] != self.channel_id for row in active), active
        assert entry["shutdown_transaction_hash"] is None, entry
        funding_cell = self._isolated_rpc(
            ckb,
            "get_live_cell",
            [{"tx_hash": funding_hash, "index": "0x0"}, False],
            until,
        )
        assert (
            funding_cell["status"] != "live" and funding_cell["cell"] is None
        ), funding_cell
        final_input = sample["cells"][inputs.index(point)]
        assert (
            final_input["status"] != "live" and final_input["cell"] is None
        ), final_input
        final_conflict = self._isolated_rpc(
            ckb, "get_transaction", [conflict_hash], until
        )
        assert final_conflict["tx_status"] == status, final_conflict
        assert (
            self._isolated_rpc(ckb, "get_block_hash", [hex(height)], until)
            == status["block_hash"]
        ), final_conflict
        return point, conflict_hash, status, entry

    # TEST-MAP: LSP-TIMEOUT-01
    def test_external_funding_timeout_aborts_opening(self):
        """Topology: A --(private 500 CKB external funding)--> T.

        Withhold the wallet funding signature past external_funding_timeout_seconds (60s)
        and verify both A and T abort the opening cleanly while wallet UTXOs stay live.
        """
        unsigned = self.tenant["opened"]["unsigned_funding_tx"]
        view = self._channel(self.client)
        created = int(view["created_at"], 16) / 1000
        assert view["state"]["state_name"] in {
            "NegotiatingFunding",
            "SigningCommitment",
        }, view
        entry = self._wait_abort(timeout=150)
        aborted_at = time.time()
        self._assert_funding_aborted(entry)
        assert created + 58 <= aborted_at <= created + 120, (created, aborted_at)
        self._assert_inputs_unspent(unsigned)
        self._assert_funding_aborted(self._abort_entry(self.fiber1.client))

    # TEST-MAP: LSP-TIMEOUT-02
    def test_late_wallet_submission_after_abort(self):
        """Topology: A --(private 500 CKB external funding)--> T.

        After external funding times out and aborts, submit the signed funding tx late
        and verify rejection, no revived channel, and unspent wallet inputs.
        """
        self._wait_abort(timeout=150)
        before_tenant = self.client.list_channels({})["channels"]
        unsigned = self.tenant["opened"]["unsigned_funding_tx"]
        signed = sign_wallet_funding(self, unsigned, self.tenant["private_key"])
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(
                self.client.url,
                headers=self.client.other_params,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "submit_signed_funding_tx",
                    "params": [
                        {
                            "channel_id": self.channel_id,
                            "signed_funding_tx": signed,
                        }
                    ],
                },
                timeout=10,
            )
            response.raise_for_status()
            body = response.json()
        assert body.get("result") is None, body
        assert "error" in body, body
        self._assert_funding_aborted(self._abort_entry(self.client))
        assert self.client.list_channels({})["channels"] == before_tenant
        self._assert_inputs_unspent(unsigned)

    # TEST-MAP: LSP-TIMEOUT-03
    def test_stale_external_funding_timer_keeps_opening_alive(self):
        """Topology: A --(private 500 CKB external funding)--> T.

        Complete initial commitment, submit signed funding tx before 60s with miner
        paused, hold unconfirmed > 65s past the external-funding deadline, then resume
        mining and verify the original funding tx confirms to ChannelReady.
        """
        ckb = self.node.rpcUrl
        unsigned = self.tenant["opened"]["unsigned_funding_tx"]
        funding_hash = _raw_transaction_hash(unsigned)
        opening = self._channel(self.client)
        created_at = int(opening["created_at"], 16) / 1000
        created = time.monotonic() + created_at - time.time()
        wallet_deadline = (
            created + self.fiber_config_extra["external_funding_timeout_seconds"]
        )
        opening_deadline = created + self.opening_window_seconds

        self._wait_for_opening_commitment(self.tenant)
        miner_pid = self._stop_owned_miner(min(wallet_deadline, time.monotonic() + 5))
        assert miner_pid > 0, "expected this test's active CKB miner"
        frozen_tip = self._isolated_rpc(
            ckb, "get_tip_block_number", [], wallet_deadline
        )
        signed = sign_wallet_funding(self, unsigned, self.tenant["private_key"])
        funded = self._isolated_rpc(
            self.client,
            "submit_signed_funding_tx",
            [{"channel_id": self.channel_id, "signed_funding_tx": signed}],
            wallet_deadline,
        )
        submitted = time.monotonic()
        assert submitted < wallet_deadline
        assert funded["channel_id"] == self.channel_id, funded
        assert funded["funding_tx_hash"] == funding_hash, funded
        self.tenant["funding_tx_hash"] = funding_hash

        pool_deadline = min(submitted + 30, opening_deadline)
        pool_states = {"pending", "proposed"}
        while True:
            transaction = self._isolated_rpc(
                ckb, "get_transaction", [funding_hash], pool_deadline
            )
            if transaction is not None:
                status = transaction["tx_status"]["status"]
                if status in pool_states:
                    break
                assert status == "unknown", transaction
            time.sleep(min(0.2, self._remaining(pool_deadline)))

        observe_until = submitted + 65
        while True:
            started = time.monotonic()
            transaction = self._isolated_rpc(
                ckb, "get_transaction", [funding_hash], opening_deadline
            )
            assert transaction and transaction["tx_status"]["status"] in pool_states, (
                "original funding must remain in the pool without confirmation",
                transaction,
            )
            assert (
                self._isolated_rpc(ckb, "get_tip_block_number", [], opening_deadline)
                == frozen_tip
            ), "isolated miner did not stay paused"
            for client in (self.client, self.fiber1.client):
                open_rows = self._isolated_rpc(
                    client, "list_channels", [{"only_pending": True}], opening_deadline
                )["channels"]
                assert len(open_rows) == 1, open_rows
                assert open_rows[0]["channel_id"] == self.channel_id, open_rows
                self._assert_funding_opening_pending({"channel": open_rows[0]})
            if started >= observe_until:
                break
            time.sleep(max(0, min(1, observe_until - time.monotonic())))

        assert self._remaining(opening_deadline) > 3, "no budget to resume miner"
        confirmation_deadline = time.monotonic() + 120
        self.node.start_miner()
        self._remaining(opening_deadline)
        self._finish_opening()
        assert self._funding_outpoint(self._channel(self.client)) == {
            "tx_hash": funding_hash,
            "index": "0x0",
        }
        assert len(self.fiber1.client.list_channels({})["channels"]) == 1
        assert (
            time.monotonic() < confirmation_deadline
        ), "original funding was not verified within 120s of resuming mining"

    # TEST-MAP: LSP-TIMEOUT-04
    def test_opening_signature_timeout_aborts_before_broadcast(self):
        """Topology: A --(private 500 CKB external funding)--> T.

        Isolate the original funding broadcast, cross 180s with live inputs still
        pending, then commit a conflicting spend of the same wallet input and verify
        automatic FUNDING_ABORTED once tracing depth (4 blocks) is reached.
        """
        opening = self._prepare_traceable_opening()
        self._abort_opening_on_confirmed_spend(*opening)

    # TEST-MAP: LSP-TIMEOUT-05
    def test_late_channel_signature_after_abort(self):
        """Topology: A --(private 500 CKB external funding)--> T.

        Capture A's Applied opening signature, trigger confirmed-spend abort, then
        replay the exact original signature directly to FNN and verify rejection plus
        5s post-rejection stability across channels, chain, and signing stream.
        """
        unsigned, funding_hash = self._prepare_traceable_opening()
        applied = opening_applied_receipt(
            self.gate.audit_snapshot(),
            self.channel_id,
            self.client.other_params["Authorization"],
            time.monotonic(),
        )
        point, conflict_hash, conflict_status, aborted = (
            self._abort_opening_on_confirmed_spend(unsigned, funding_hash)
        )
        request_id = applied["params"]["request_id"]

        def snapshot(until):
            status = direct_tenant_rpc(
                self.client,
                {
                    "jsonrpc": "2.0",
                    "id": 81,
                    "method": "get_channel_signing_status",
                    "params": [{"channel_id": self.channel_id}],
                },
                self._remaining(until),
            )
            assert_channel_gone(status, self.channel_id)
            return {
                "state": aborted_opening_snapshot(
                    self, funding_hash, point, conflict_hash, conflict_status, until
                ),
                "activity": replay_activity(
                    self, self.channel_id, request_id, funding_hash
                ),
            }

        until = time.monotonic() + 15
        baseline = snapshot(until)
        assert baseline["state"]["pending"] == [aborted], baseline
        attempt = direct_tenant_rpc(
            self.client, applied["payload"], self._remaining(until)
        )
        assert attempt["request"] == applied["payload"], attempt
        assert (
            attempt["authorization_sha256"]
            == applied["headers"]["authorization_sha256"]
        )
        assert_channel_gone(attempt, self.channel_id)

        rejected_at = attempt["finished"]
        previous = rejected_at
        while True:
            started = time.monotonic()
            current = snapshot(until)
            finished = time.monotonic()
            assert finished - previous <= 1, (
                "replay sampling gap",
                finished - previous,
            )
            assert current == baseline, (baseline, current)
            if started >= rejected_at + 5:
                break
            previous = finished
            time.sleep(min(0.2, self._remaining(until)))


class TestPaymentSigningDeadline(_DeadlineHelpersMixin, ChannelSigningTestBase):
    """Post-opening TLC signing safety deadlines on unmodified release fnn + ClusterClock."""

    agent_extra_args = ("--ack-held-events",)
    complete_opening_before_wallet = True
    opening_window_seconds = 86400
    opening_window_margin = 180
    tlc_amount = 1_000_000
    tmp_path_name = "tmp/lsp-signing-deadline"

    @classmethod
    def setup_class(cls):
        super().setup_class()
        cls.cluster_clock = ClusterClock(resolve_faketime_library())

    @classmethod
    def teardown_class(cls):
        try:
            super().teardown_class()
        finally:
            if getattr(cls, "cluster_clock", None) is not None:
                cls.cluster_clock.close()
                cls.cluster_clock = None

    def setup_method(self, method):
        self.broadcast_gate = None
        self.recovery_observer = None
        self.start_fiber_config = dict(ChannelSigningTestBase.start_fiber_config)
        if method.__name__ == RECOVERY_TEST:
            self.recovery_directory = self._init_scratch_dir("lsp-loser-recovery-")
            self.recovery_observer = CompetingCloseObserver(
                self.node.rpcUrl,
                self.recovery_directory,
                wall_ms_fn=self.cluster_clock.now_ms,
            )
            self.start_fiber_config = {
                **self.start_fiber_config,
                "ckb_rpc_url": self.recovery_observer.url,
            }
            self.addCleanup(self._recovery_cleanup)
        elif method.__name__ in ISOLATED_CLOSE_TESTS | OBSERVED_CLOSE_TESTS:
            self.broadcast_gate = CommitmentBroadcastGate(
                self.node.rpcUrl,
                self.driver_bin,
                wall_ms_fn=self.cluster_clock.now_ms,
            )
            self.start_fiber_config = {
                **self.start_fiber_config,
                "ckb_rpc_url": self.broadcast_gate.url,
            }
            self.addCleanup(self._close_broadcast_gate)
        try:
            super().setup_method(method)
        except BaseException:
            if self.broadcast_gate is not None or self.recovery_observer is not None:
                self.doCleanups()
            raise

    def setUp(self):
        super().setUp()
        self._finish_opening()
        self.public_channel = self.open_channel(
            self.fiber2,
            self.fiber1,
            1000 * 100000000,
            0,
            other_config={"commitment_delay_epoch": "0x10000000001"},
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            nodes = self.fiber2.client.graph_nodes({})["nodes"]
            if any(
                n["pubkey"] == self.public_key
                and "TRAMPOLINE_ROUTING_REQUIRED" in n["features"]
                for n in nodes
            ):
                break
            time.sleep(0.2)
        else:
            raise AssertionError("public LSP trampoline feature not visible to P")

    def _close_broadcast_gate(self):
        try:
            for fiber in getattr(self, "fibers", []):
                process = getattr(fiber, "process", None)
                if process is not None:
                    stop_agent(process)
            self._stop_owned_miner(time.monotonic() + 5)
        finally:
            self.broadcast_gate.stop()
            errors = self.broadcast_gate.snapshot()["errors"]
            assert not errors, errors

    def _recovery_cleanup(self):
        if getattr(self, "recovery_cleaned", False):
            return
        self.recovery_cleaned = True
        until = time.monotonic() + 60
        errors = []
        try:
            processes = [
                f.process for f in getattr(self, "fibers", []) if hasattr(f, "process")
            ]
            processes += [t["agent"] for t in getattr(self, "tenants", [])]
            for process in processes:
                if process.poll() is None:
                    process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=max(0.001, min(5, until - time.monotonic())))
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=max(0.001, min(5, until - time.monotonic())))
            self.recovery_observer.stop(until=until)
            if (
                "CKB observer did not stop within cleanup budget"
                in self.recovery_observer.snapshot()["errors"]
            ):
                errors.append("CKB observer did not stop within cleanup budget")
            self._stop_owned_miner(min(until, time.monotonic() + 5))
        except BaseException as error:
            errors.append(f"{type(error).__name__}: {error}")
        assert not errors, errors

    def _safety_reserve_ms(self):
        return (self._epoch_duration_ms() * 2) // 3

    def _arm_signature_gate(self):
        with self.gate.lock:
            self.gate.passthrough = False
        assert self._status()["type"] == "NoSignatureRequired"

    def _new_hold_invoice(
        self,
        *,
        expiry_seconds=86400,
        final_expiry_delta_ms=DEFAULT_FINAL_EXPIRY_DELTA_MS,
    ):
        preimage = self.generate_random_preimage()
        payment_hash = ckb_hash(preimage)
        invoice = self.client.new_invoice(
            {
                "amount": hex(self.tlc_amount),
                "currency": "Fibd",
                "expiry": hex(expiry_seconds),
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "final_expiry_delta": hex(final_expiry_delta_ms),
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        assert invoice["invoice"]["data"]["payment_hash"] == payment_hash, invoice
        timestamp = invoice["invoice"]["data"]["timestamp"]
        created_ms = int(timestamp, 16) if isinstance(timestamp, str) else timestamp
        now_ms = self.cluster_clock.now_ms()
        self.signer_control(
            self.tenant,
            "invoice",
            {
                "authorization": {
                    "payment_hash": payment_hash,
                    "hash_algorithm": "ckb_hash",
                    "inbound": True,
                    "amount": self.tlc_amount,
                    "expires_at_ms": now_ms + max(expiry_seconds * 1000, 86_400_000),
                    "min_tlc_expiry_delta_ms": 900_000,
                    "max_tlc_expiry_ms": now_ms + 172_800_000,
                },
                "preimage": preimage,
            },
        )
        return payment_hash, preimage, invoice["invoice_address"], created_ms

    def _send_trampoline_payment(
        self,
        invoice_address,
        payment_hash,
        *,
        tlc_expiry_limit_ms=DEFAULT_TLC_EXPIRY_LIMIT_MS,
    ):
        result = self.fiber2.client.call(
            "send_payment",
            [
                {
                    "invoice": invoice_address,
                    "max_fee_amount": hex(10_000),
                    "tlc_expiry_limit": hex(tlc_expiry_limit_ms),
                    "timeout": hex(1200),
                }
            ],
        )
        assert result["payment_hash"] == payment_hash, result

    def _wait_tlc(self, payment_hash, timeout=30):
        deadline = time.monotonic() + timeout
        tlcs = []
        while time.monotonic() < deadline:
            tlcs = self._channel(self.client)["pending_tlcs"]
            if any(t["payment_hash"] == payment_hash for t in tlcs):
                return
            time.sleep(0.2)
        assert False, f"payment TLC did not reach the tenant: {tlcs}"

    def _tlc_expiry(self, payment_hash):
        tlcs = self._channel(self.client)["pending_tlcs"]
        found = [
            int(t["expiry"], 16) for t in tlcs if t["payment_hash"] == payment_hash
        ]
        assert len(found) == 1, tlcs
        return found[0]

    def _prepare_payment(
        self,
        *,
        expiry_seconds=86400,
        final_expiry_delta_ms=DEFAULT_FINAL_EXPIRY_DELTA_MS,
        tlc_expiry_limit_ms=DEFAULT_TLC_EXPIRY_LIMIT_MS,
    ):
        """Checkpoint A: real P -> T -> A TLC visible with A's signing gate held."""
        payment_hash, preimage, invoice_address, created_ms = self._new_hold_invoice(
            expiry_seconds=expiry_seconds,
            final_expiry_delta_ms=final_expiry_delta_ms,
        )
        commitment_before = self._commitment_hash(self.client)
        self._send_trampoline_payment(
            invoice_address,
            payment_hash,
            tlc_expiry_limit_ms=tlc_expiry_limit_ms,
        )
        self._wait_tlc(payment_hash)
        status, submission = self._pending()
        assert self._invoice_status(payment_hash) == "Open"
        expiry = self._tlc_expiry(payment_hash)
        deadline_ms = expiry - self._safety_reserve_ms()
        return {
            "hash": payment_hash,
            "preimage": preimage,
            "expiry": expiry,
            "deadline_ms": deadline_ms,
            "invoice_expires_at_ms": created_ms + expiry_seconds * 1000,
            "commitment_before": commitment_before,
            "request": status,
            "submission": submission,
        }

    def _to_checkpoint_b(self, payment):
        """Apply the TLC commitment signature and hold the revocation request."""
        previous = payment["request"]["request_id"]
        self._submit(payment["submission"])
        status, submission = self._pending(previous=previous)
        assert status["transition"] == "SendRevokeAndAck", status
        payment["b_request"] = status
        payment["b_submission"] = submission
        records = self.signer_control(self.tenant, "records")
        assert self._commitment_hash(self.client) != payment["commitment_before"]
        signed = [
            record
            for record in records
            if record["complete"]
            and not record["for_remote"]
            and record["transaction_hash"] == self._commitment_hash(self.client)
        ]
        assert len(signed) == 1, records
        assert any(
            t["payment_hash"] == payment["hash"] and t["expiry"] == payment["expiry"]
            for t in signed[0]["tlcs"]
        ), signed
        assert self._invoice_status(payment["hash"]) == "Open"
        return payment

    def _next_or_done(self, previous, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self._status()
            if status["type"] == "NoSignatureRequired":
                return None
            if (
                status["type"] == "SignatureRequired"
                and status["request_id"] != previous
            ):
                with self.gate.lock:
                    submission = copy.deepcopy(
                        self.gate.submissions.get(status["request_id"])
                    )
                if submission is not None:
                    return status, submission
            time.sleep(0.2)
        return None

    def _drive_to_received(self, payment):
        """Apply remaining signing requests until the hold invoice turns Received."""
        if "b_submission" in payment:
            previous = payment["b_request"]["request_id"]
            self._submit(payment["b_submission"])
        else:
            previous = payment["request"]["request_id"]
            self._submit(payment["submission"])
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if (
                self._invoice_status(payment["hash"]) == "Received"
                and self._status()["type"] == "NoSignatureRequired"
            ):
                return
            following = self._next_or_done(previous, timeout=10)
            if following is not None:
                previous = following[0]["request_id"]
                self._submit(following[1])
        assert False, (
            f"invoice did not turn Received: {self._invoice_status(payment['hash'])}, "
            f"{self._status()['type']}"
        )

    def _advance_past_deadline(self, deadline_ms, extra_ms=2_000):
        target_ms = deadline_ms + extra_ms
        if self.cluster_clock.now_ms() < target_ms:
            self.cluster_clock.advance_to_ms(target_ms)
        return time.monotonic()

    def _isolation_health(self, until):
        self._remaining(until)
        assert self.tenant["agent"].poll() is None, "SDK exited"
        assert self.fiber1.process.poll() is None, "hosting FNN exited"
        assert not self.gate.errors, self.gate.errors
        audit = self.broadcast_gate.snapshot()
        assert not audit["errors"], audit["errors"]
        return audit

    def _pause_isolated_miner(self):
        until = time.monotonic() + 15
        view = self._isolated_view(self.client, until)
        assert view["state"]["state_name"] == "ChannelReady", view
        funding = self._funding_outpoint(view)
        tx = self._isolated_rpc(
            self.node.rpcUrl, "get_transaction", [funding["tx_hash"]], until
        )
        assert tx["tx_status"]["status"] == "committed", tx
        while True:
            indexer = self._isolated_rpc(self.node.rpcUrl, "get_indexer_tip", [], until)
            if indexer and int(indexer["block_number"], 16) >= int(
                tx["tx_status"]["block_number"], 16
            ):
                break
            time.sleep(min(0.1, self._remaining(until)))
        pid = self._stop_owned_miner(time.monotonic() + 5)
        assert pid > 0, "expected this test's background miner"
        stable_since, last_tip = None, None
        until = time.monotonic() + 10
        while True:
            self._remaining(until)
            tip = self._isolated_rpc(
                self.node.rpcUrl, "get_tip_block_number", [], until
            )
            if tip != last_tip:
                stable_since = time.monotonic()
            last_tip = tip
            if stable_since is not None and time.monotonic() - stable_since >= 1:
                return funding
            time.sleep(min(0.1, self._remaining(until)))

    def _prepare_isolated_close(self, checkpoint):
        self._arm_signature_gate()
        funding = self._pause_isolated_miner()
        payment = self._prepare_payment(expiry_seconds=86400)
        if checkpoint == "B":
            payment = self._to_checkpoint_b(payment)
            status = payment["b_request"]
            submission = payment["b_submission"]
        else:
            status = payment["request"]
            submission = payment["submission"]

        until = time.monotonic() + 15
        local = self._isolated_view(self.client, until)
        remote = self._isolated_view(self.fiber1.client, until)
        records = self._isolated_records(until)
        local_hash = local["latest_commitment_transaction_hash"]
        remote_hash = remote["latest_commitment_transaction_hash"]
        local_records = [
            r
            for r in records
            if r["complete"]
            and not r["for_remote"]
            and r["transaction_hash"] == local_hash
        ]
        remote_records = [
            r
            for r in records
            if r["for_remote"] and r["transaction_hash"] == remote_hash
        ]
        assert len(local_records) == len(remote_records) == 1, records
        signed, peer_signed = local_records[0], remote_records[0]
        assert signed["signing_message"] != peer_signed["signing_message"]
        target_tlcs = [
            t for t in signed["tlcs"] if t["payment_hash"] == payment["hash"]
        ]
        if checkpoint == "A":
            assert (
                local_hash == payment["commitment_before"] and not target_tlcs
            ), signed
        else:
            assert (
                local_hash != payment["commitment_before"] and len(target_tlcs) == 1
            ), signed
            assert target_tlcs[0]["expiry"] == payment["expiry"], signed
        assert self._invoice_status(payment["hash"]) == "Open"
        assert local["state"]["state_name"] == "ChannelReady", local
        assert self._isolated_status(until) == status
        assert (
            self._isolated_rpc(
                self.node.rpcUrl, "get_live_cell", [funding, False], until
            )["status"]
            == "live"
        )
        self.broadcast_gate.arm(
            funding,
            signed["signing_message"],
            peer_signed["signing_message"],
            payment["deadline_ms"],
        )
        with self.gate.lock:
            forwarded = copy.deepcopy(self.gate.forwarded)
        return {
            **payment,
            "funding": funding,
            "local": signed,
            "remote": peer_signed,
            "active_request": status,
            "active_submission": submission,
            "forwarded": forwarded,
        }

    def _confirm_isolated_close(self, payment):
        self._advance_past_deadline(payment["deadline_ms"])
        until = time.monotonic() + RELEASE_PROTECTION_WAIT_SECONDS
        while True:
            audit = self._isolation_health(until)
            local = [
                e
                for e in audit["events"]
                if e["classification"] == "local" and e.get("actual_hash")
            ]
            remote = [
                e
                for e in audit["events"]
                if e["classification"] == "remote"
                and e["outcome"] == "blocked"
                and e["response"].get("error") == REMOTE_ERROR
            ]
            if local and remote:
                view = self._isolated_view(self.client, until)
                if view["state"]["state_name"] == "ShuttingDown":
                    assert (
                        "WAITING_COMMITMENT_CONFIRMATION"
                        in view["state"]["state_flags"]
                    ), view
                    break
            time.sleep(min(0.5, self._remaining(until)))
        for event in local + remote:
            assert (
                payment["deadline_ms"]
                <= event["received_wall_ms"]
                <= payment["deadline_ms"] + RELEASE_PROTECTION_WAIT_SECONDS * 1000
            ), event

        confirm_until = time.monotonic() + 60
        self.node.start_miner()
        tx_hash = local[0]["actual_hash"]
        while True:
            self._isolation_health(confirm_until)
            tx = self._isolated_rpc(
                self.node.rpcUrl, "get_transaction", [tx_hash], confirm_until
            )
            assert tx["tx_status"]["status"] != "rejected", tx
            if tx["tx_status"]["status"] == "committed":
                committed_at = time.monotonic()
                break
            time.sleep(min(0.2, self._remaining(confirm_until)))
        transaction = copy.deepcopy(tx["transaction"])
        transaction.pop("hash", None)
        assert any(
            i["previous_output"] == payment["funding"] for i in transaction["inputs"]
        ), transaction
        cell = self._isolated_rpc(
            self.node.rpcUrl,
            "get_live_cell",
            [payment["funding"], False],
            confirm_until,
        )
        assert cell["status"] in ("dead", "unknown") and cell["cell"] is None, cell
        message = subprocess.check_output(
            [str(self.driver_bin), "commitment-message"],
            input=json.dumps(transaction),
            text=True,
            timeout=self._remaining(confirm_until),
        ).strip()
        assert message == payment["local"]["signing_message"]
        assert message != payment["remote"]["signing_message"]

        close_until = committed_at + 30
        while True:
            self._isolation_health(close_until)
            view = self._isolated_view(self.client, close_until)
            if view["state"]["state_name"] == "Closed":
                closed_at = time.monotonic()
                break
            time.sleep(min(0.2, self._remaining(close_until)))
        assert "UNCOOPERATIVE_LOCAL" in view["state"]["state_flags"], view
        assert view["shutdown_transaction_hash"] == tx_hash, view
        assert (
            view["latest_commitment_transaction_hash"]
            == payment["local"]["transaction_hash"]
        ), view
        with self.gate.lock:
            assert (
                self.gate.forwarded == payment["forwarded"]
            ), "SDK forwarded a held signature"
        assert not any(op == "fulfill" for op, _ in self.tenant["control_calls"])
        return view, close_until + 30, closed_at

    def _closed_snapshot(self, until):
        view = self._isolated_view(self.client, until)
        return {
            "view": {
                k: v
                for k, v in view.items()
                if k
                in (
                    "state",
                    "shutdown_transaction_hash",
                    "latest_commitment_transaction_hash",
                    "local_commitment_number",
                    "remote_commitment_number",
                )
            },
            "complete_records": [
                r for r in self._isolated_records(until) if r["complete"]
            ],
            "signing_status": self._isolated_status(until),
        }

    def _confirm_late_signature_close(self, payment, funding, sides):
        """Bind each real close attempt to its saved commitment and verify the winner."""
        until = time.monotonic() + RELEASE_PROTECTION_WAIT_SECONDS
        messages = {}
        local_rejected = False
        while time.monotonic() < until:
            audit = self._isolation_health(until)
            assert audit["armed"] is None, audit
            attempts = [e for e in audit["events"] if funding in e["inputs"]]
            accepted = {}
            for event in attempts:
                assert event["received_wall_ms"] >= payment["deadline_ms"], event
                if event["response"] is None:
                    continue
                assert event["outcome"] == "forwarded" and event["http_status"] == 200
                tx_hash = _raw_transaction_hash(event["transaction"])
                if tx_hash not in messages:
                    messages[tx_hash] = subprocess.check_output(
                        [str(self.driver_bin), "commitment-message"],
                        input=json.dumps(event["transaction"]),
                        text=True,
                        timeout=self._remaining(until),
                    ).strip()
                side = sides.get(messages[tx_hash])
                assert side, ("unexpected commitment for original funding", event)
                if side == "A":
                    error = event["response"].get("error") or {}
                    local_rejected |= error.get("code") == -1111 and (
                        "RBFRejected" in str(error.get("data"))
                    )
                if event["actual_hash"]:
                    assert event["actual_hash"] == tx_hash, event
                    accepted[tx_hash] = side

            for tx_hash, side in accepted.items():
                tx = self._isolated_rpc(
                    self.node.rpcUrl, "get_transaction", [tx_hash], until
                )
                if not tx or tx["tx_status"]["status"] != "committed":
                    continue
                assert tx["transaction"]["hash"] == tx_hash, tx
                assert [
                    item["previous_output"] for item in tx["transaction"]["inputs"]
                ] == [funding], tx
                if side == "A":
                    view = self._isolated_view(self.client, until)
                    if view["state"]["state_name"] != "Closed":
                        continue
                    assert "UNCOOPERATIVE_LOCAL" in view["state"]["state_flags"], view
                    assert view["shutdown_transaction_hash"] == tx_hash, view
                elif not local_rejected:
                    continue
                return
            time.sleep(min(0.25, self._remaining(until)))
        raise AssertionError("no verified close winner after A attempted protection")

    def _confirm_natural_close_with_tlc(
        self, funding, commitment_after, records, first, second
    ):
        """Confirm the real A/T winner without changing their broadcast race."""
        deadline = time.monotonic() + RELEASE_PROTECTION_WAIT_SECONDS
        view = None
        while time.monotonic() < deadline:
            view = self._channel_view(self.client)
            if view and view["state"]["state_name"] in {"ShuttingDown", "Closed"}:
                break
            time.sleep(0.5)
        assert view and view["state"]["state_name"] in {"ShuttingDown", "Closed"}, view
        assert view["latest_commitment_transaction_hash"] == commitment_after, view

        until = time.monotonic() + 60
        winner = None
        candidates = []
        while time.monotonic() < until:
            audit = self.broadcast_gate.snapshot()
            assert audit["armed"] is None and not audit["errors"], audit
            candidates = [
                event for event in audit["events"] if funding in event["inputs"]
            ]
            for event in candidates:
                if not event["actual_hash"]:
                    continue
                tx = self.node.getClient().get_transaction(event["actual_hash"])
                if tx is None:
                    continue
                if tx["tx_status"]["status"] == "committed":
                    winner = event, tx
                    break
            if winner is not None:
                break
            self.Miner.miner_with_version(self.node, "0x0")
            time.sleep(1)
        assert winner is not None, (
            "neither naturally broadcast closing transaction confirmed",
            candidates,
        )
        event, tx = winner
        assert second["deadline_ms"] <= event["received_wall_ms"], event
        transaction = tx["transaction"].copy()
        assert any(
            item["previous_output"] == funding for item in transaction["inputs"]
        ), transaction
        transaction.pop("hash", None)
        message = subprocess.check_output(
            [str(self.driver_bin), "commitment-message"],
            input=json.dumps(transaction),
            text=True,
            timeout=10,
        ).strip()
        matching = [
            record
            for record in records
            if record["signing_message"] == message
            and any(
                tlc["payment_hash"] == first["hash"]
                and tlc["expiry"] == first["expiry"]
                for tlc in record["tlcs"]
            )
        ]
        assert len(matching) == 1, (message, records)
        signed = matching[0]
        if not signed["for_remote"]:
            assert signed["complete"], signed
            while time.monotonic() < until:
                local = self._channel_view(self.client)
                if (
                    local["state"]["state_name"] == "Closed"
                    and local["shutdown_transaction_hash"] == event["actual_hash"]
                ):
                    break
                self.Miner.miner_with_version(self.node, "0x0")
                time.sleep(1)
            else:
                raise AssertionError("confirmed A close did not reach local Closed")
        return tx

    # ----------------------------------------------------------- loser recovery helpers

    def _recovery_rpc(self, client, method, params, until):
        url = client if isinstance(client, str) else client.url
        headers = {} if isinstance(client, str) else client.other_params
        with self._recovery_budget(until, 2) as due:
            with requests.Session() as session:
                session.trust_env = False
                response = session.post(
                    url,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 91,
                        "method": method,
                        "params": params,
                    },
                    timeout=max(0.001, due - time.monotonic()),
                )
                response.raise_for_status()
                body = response.json()
                assert "error" not in body and "result" in body, (method, body)
                return body["result"]

    def _recovery_view(self, client, until):
        channels = self._recovery_rpc(
            client, "list_channels", [{"include_closed": True}], until
        )["channels"]
        found = [c for c in channels if c["channel_id"] == self.channel_id]
        assert len(found) == 1, ("channel missing or ambiguous", channels)
        return found[0]

    def _recovery_status(self, until):
        return self._recovery_rpc(
            self.client,
            "get_channel_signing_status",
            [{"channel_id": self.channel_id}],
            until,
        )["status"]

    def _recovery_health(self, *, expect_miner=True):
        for fiber in self.fibers:
            assert fiber.process.poll() is None, "FNN exited"
        assert self.tenant["agent"].poll() is None, "SDK exited"
        assert int(self.node.ckb_pid) > 0
        os.kill(int(self.node.ckb_pid), 0)
        if expect_miner:
            assert int(self.node.ckb_miner_pid) > 0
            os.kill(int(self.node.ckb_miner_pid), 0)
        with self.gate.lock:
            assert not self.gate.errors, self.gate.errors
            if hasattr(self, "recovery_forwarded"):
                assert (
                    self.gate.forwarded == self.recovery_forwarded
                ), "new signature forwarded"
        assert not self.recovery_observer.snapshot()[
            "errors"
        ], self.recovery_observer.snapshot()["errors"]

    def _recovery_decode(self, tx, until):
        transaction = {key: value for key, value in tx.items() if key != "hash"}
        with self._recovery_budget(until, 2) as due:
            return subprocess.check_output(
                [str(self.driver_bin), "commitment-message"],
                input=json.dumps(transaction),
                text=True,
                timeout=max(0.001, due - time.monotonic()),
            ).strip()

    def _recovery_broadcasts(self, payment, until):
        events = self.recovery_observer.snapshot()["events"]
        found = {"A": [], "T": []}
        for event in events:
            if payment["funding"] not in event["inputs"]:
                continue
            assert (
                event["received_wall_ms"] >= payment["deadline_ms"]
            ), "early funding spend"
            if not event.get("response"):
                continue
            key = event["raw_request"]
            if key not in self.recovery_decoded:
                message = self._recovery_decode(event["transaction"], until)
                roles = [
                    side
                    for side in ("A", "T")
                    if payment[side]["signing_message"] == message
                ]
                assert len(roles) == 1, ("unknown target funding spend", event)
                self.recovery_decoded[key] = roles[0]
            found[self.recovery_decoded[key]].append(event)
        return found

    def _recovery_sample(self, payment, winner_hash, until):
        started = time.monotonic()
        with self._recovery_budget(until, 4) as due:
            self._recovery_health()
            sample = {
                "started": started,
                "local": self._recovery_view(self.client, due),
                "signing": self._recovery_status(due),
            }
            sample["tip"] = self._recovery_rpc(
                self.node.rpcUrl, "get_tip_block_number", [], due
            )
            sample["indexer_tip"] = self._recovery_rpc(
                self.node.rpcUrl, "get_indexer_tip", [], due
            )
            sample["transaction"] = (
                self._recovery_rpc(
                    self.node.rpcUrl, "get_transaction", [winner_hash], due
                )
                if winner_hash
                else None
            )
            sample["tx_observed"] = time.monotonic()
            sample["indexed_input"] = None
            tx = sample["transaction"]
            if tx and tx["tx_status"]["status"] == "committed":
                assert tx["transaction"]["hash"] == winner_hash
                assert payment["funding"] in [
                    i["previous_output"] for i in tx["transaction"]["inputs"]
                ]
                cursor = None
                for _ in range(3):
                    params = [
                        {
                            "script": payment["funding_lock"],
                            "script_type": "lock",
                            "script_search_mode": "exact",
                            "group_by_transaction": False,
                        },
                        "desc",
                        "0x64",
                    ]
                    if cursor is not None:
                        params.append(cursor)
                    page = self._recovery_rpc(
                        self.node.rpcUrl, "get_transactions", params, due
                    )
                    for entry in page["objects"]:
                        if (
                            entry["tx_hash"] == winner_hash
                            and entry["io_type"] == "input"
                        ):
                            index = int(entry["io_index"], 16)
                            assert index < len(tx["transaction"]["inputs"]), entry
                            if (
                                tx["transaction"]["inputs"][index]["previous_output"]
                                == payment["funding"]
                            ):
                                sample["indexed_input"] = entry
                    if sample["indexed_input"] or not page["objects"]:
                        break
                    assert (
                        page["last_cursor"] != cursor
                    ), "indexer cursor did not advance"
                    cursor = page["last_cursor"]
            sample["finished"] = time.monotonic()
        return sample

    @staticmethod
    def _recovery_ready(sample):
        tx, tip = sample["transaction"], sample["indexer_tip"]
        return bool(
            tx
            and tx["tx_status"]["status"] == "committed"
            and tip
            and int(tip["block_number"], 16) >= int(tx["tx_status"]["block_number"], 16)
            and sample["indexed_input"]
        )

    @staticmethod
    def _recovery_complete(sample, winner_hash):
        local = sample["local"]
        flags = local["state"].get("state_flags", "")
        return (
            local["state"]["state_name"] == "Closed"
            and "UNCOOPERATIVE_REMOTE" in flags
            and "UNCOOPERATIVE_LOCAL" not in flags
            and local["shutdown_transaction_hash"] == winner_hash
            and sample["signing"]["type"] == "NoSignatureRequired"
        )

    def _recovery_logs(self, payment):
        text = (Path(self.fiber1.tmp_path) / "node.log").read_text(errors="replace")
        text = re.sub(r"\x1b\[[0-9;]*m", "", text)
        blocks = list(re.finditer(r"(?m)^  \d{4}-[^\n]+(?:\n(?!\s*$)[^\n]*)*", text))
        actor_pattern = (
            r'in ractor::actor::Actor with id: "([^"]+)", name: "HostedTenant 0x'
            + re.escape(payment["a_pubkey"].removeprefix("0x"))
            + '"'
        )
        recognition = None
        for block in blocks:
            value = block.group(0)
            actor = re.search(actor_pattern, value)
            if not actor:
                continue
            if f"channel Hash256({self.channel_id}) is shutdown by remote" in value:
                recognition = (actor.group(1), block.start(), value)
            elif (
                recognition
                and actor.group(1) == recognition[0]
                and "Updating channel state from" in value
                and "to Closed(CloseFlags(UNCOOPERATIVE_REMOTE" in value
            ):
                return {
                    "actor_id": actor.group(1),
                    "recognition": recognition[2],
                    "transition": value,
                }
        return None

    def _align_tick_for_t_first(self):
        """Ensure T's next 60s CheckChannels tick fires before A's tick."""
        t_origin = self.fiber1_started_at
        a_origin = self.tenant["ensured_at"]
        interval = 60.0
        now = time.monotonic()
        next_t = t_origin + (int((now - t_origin) // interval) + 1) * interval
        next_a = a_origin + (int((now - a_origin) // interval) + 1) * interval
        if next_a <= next_t + 3.0:
            wait = max(0.0, next_a - now + 1.5)
            if wait > 0:
                time.sleep(wait)

    # ------------------------------------------------------------- payment tests

    # TEST-MAP: LSP-TIMEOUT-06
    def test_short_expiry_fixture_reaches_checkpoints(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        Drive a real hold-invoice payment through Checkpoint A (TLC offered, Open),
        Checkpoint B (complete commitment with TLC, SendRevokeAndAck held, Open),
        and full completion to Received + NoSignatureRequired.
        """
        self._arm_signature_gate()
        payment = self._prepare_payment()
        self._to_checkpoint_b(payment)
        self._drive_to_received(payment)
        assert self._status()["type"] == "NoSignatureRequired"
        assert self._invoice_status(payment["hash"]) == "Received"

    # TEST-MAP: LSP-TIMEOUT-07
    def test_signature_after_deadline_is_not_applied(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        Reach Checkpoint B, advance ClusterClock past A-T's signing safety deadline D,
        submit the held revocation signature directly, and verify rejection, unchanged
        commitment, confirmed on-chain close spending funding, and cleared signing status.
        """
        self._arm_signature_gate()
        payment = self._to_checkpoint_b(self._prepare_payment())
        funding = self._funding_outpoint(self._channel(self.client))
        local_hash = self._commitment_hash(self.client)
        peer_hash = self._commitment_hash(self.fiber1.client)
        records = self.signer_control(self.tenant, "records")
        local = [
            r
            for r in records
            if r["complete"]
            and not r["for_remote"]
            and r["transaction_hash"] == local_hash
        ]
        peer = [
            r for r in records if r["for_remote"] and r["transaction_hash"] == peer_hash
        ]
        assert len(local) == len(peer) == 1, records
        sides = {local[0]["signing_message"]: "A", peer[0]["signing_message"]: "T"}
        assert len(sides) == 2, (local, peer)

        self._advance_past_deadline(payment["deadline_ms"])
        body = self._submit_raw(payment["b_submission"])
        self._assert_not_applied(body)
        assert self._commitment_hash(self.client) == local_hash

        self._confirm_late_signature_close(payment, funding, sides)
        deadline = time.monotonic() + 30
        while self._isolated_status(deadline)["type"] != "NoSignatureRequired":
            time.sleep(min(0.2, self._remaining(deadline)))
        assert (
            self._isolated_view(self.client, deadline)[
                "latest_commitment_transaction_hash"
            ]
            == local_hash
        )

    # TEST-MAP: LSP-TIMEOUT-08
    def test_node_protects_without_any_submission(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        Pause miner at Checkpoint A, isolate T's competing broadcast, advance past D
        without submitting any signature, confirm A broadcasts its pre-TLC commitment
        and reaches Closed(UNCOOPERATIVE_LOCAL), then verify late submission rejection
        and 5s closed-state stability.
        """
        payment = self._prepare_isolated_close("A")
        _, cleanup_until, _ = self._confirm_isolated_close(payment)
        while self._isolated_status(cleanup_until)["type"] != "NoSignatureRequired":
            self._isolation_health(cleanup_until)
            time.sleep(min(0.2, self._remaining(cleanup_until)))

        before = self._closed_snapshot(cleanup_until)
        assert before["signing_status"]["type"] == "NoSignatureRequired", before
        body = self._submit_raw(
            payment["active_submission"], timeout=self._remaining(cleanup_until)
        )
        self._assert_not_applied(body)
        stable_until = time.monotonic() + 5
        while True:
            self._isolation_health(cleanup_until)
            after = self._closed_snapshot(cleanup_until)
            assert after == before, (before, after)
            if time.monotonic() >= stable_until:
                break
            time.sleep(max(0, min(0.2, stable_until - time.monotonic())))

    # TEST-MAP: LSP-TIMEOUT-13
    def test_remote_side_recovers_after_local_force_close(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        Let A win the isolated Checkpoint A force close while T's competing broadcast
        is blocked; once A's close confirms, verify Public T converges to
        Closed(UNCOOPERATIVE_REMOTE) referencing A's shutdown tx hash.
        """
        payment = self._prepare_isolated_close("A")
        a_view, _, closed_at = self._confirm_isolated_close(payment)
        a_hash = a_view["shutdown_transaction_hash"]
        until = closed_at + RELEASE_SHUTDOWN_RECOVERY_SECONDS
        while True:
            self._isolation_health(until)
            t_view = self._isolated_view(self.fiber1.client, until)
            if t_view["state"]["state_name"] == "Closed":
                break
            time.sleep(min(0.5, self._remaining(until)))
        assert "UNCOOPERATIVE_REMOTE" in t_view["state"]["state_flags"], t_view
        assert "UNCOOPERATIVE_LOCAL" not in t_view["state"]["state_flags"], t_view
        assert t_view["shutdown_transaction_hash"] == a_hash, t_view
        a_after = self._isolated_view(self.client, until)
        assert a_after["state"]["state_name"] == "Closed", a_after
        assert "UNCOOPERATIVE_LOCAL" in a_after["state"]["state_flags"], a_after
        assert "UNCOOPERATIVE_REMOTE" not in a_after["state"]["state_flags"], a_after
        assert a_after["shutdown_transaction_hash"] == a_hash, a_after

    # TEST-MAP: LSP-TIMEOUT-10
    def test_force_close_uses_commitment_with_target_tlc(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        Pause miner at Checkpoint B (complete commitment containing target TLC),
        isolate T's competing broadcast, advance past D, verify A force-closes with
        the commitment carrying the TLC and the hold invoice remains Open before expiry.
        """
        payment = self._prepare_isolated_close("B")
        _, _, closed_at = self._confirm_isolated_close(payment)
        until = closed_at + 15
        records = self._isolated_records(until)
        assert payment["local"] in records, records
        invoice = self._isolated_rpc(
            self.client, "get_invoice", [{"payment_hash": payment["hash"]}], until
        )
        assert (
            self.cluster_clock.now_ms() < payment["invoice_expires_at_ms"]
        ), "invoice observation was too late"
        assert invoice["status"] == "Open", invoice
        self._isolation_health(until)

    # TEST-MAP: LSP-TIMEOUT-11
    def test_no_preimage_outcome_after_close(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        Drive TLC-A (longer expiry) to Received without settling, pause independent
        TLC-B (shorter expiry) at Checkpoint B, advance past TLC-B's deadline so the
        channel force-closes with both TLCs, then advance past TLC-A's invoice expiry
        and verify TLC-A stays Received (not Paid) and channel balance is unchanged.
        """
        self._arm_signature_gate()
        balance_before = int(self._channel(self.client)["local_balance"], 16)
        first = self._prepare_payment(
            expiry_seconds=108_000,
            final_expiry_delta_ms=LONGER_FINAL_EXPIRY_DELTA_MS,
            tlc_expiry_limit_ms=LONGER_TLC_EXPIRY_LIMIT_MS,
        )
        self._drive_to_received(first)
        assert self._invoice_status(first["hash"]) == "Received"

        second = self._to_checkpoint_b(
            self._prepare_payment(
                expiry_seconds=86_400,
                final_expiry_delta_ms=DEFAULT_FINAL_EXPIRY_DELTA_MS,
            )
        )
        assert second["expiry"] < first["expiry"]
        assert first["expiry"] - second["expiry"] > 60_000
        funding = self._funding_outpoint(self._channel(self.client))
        expected = self._commitment_hash(self.client)
        records = self.signer_control(self.tenant, "records")
        signed = [
            r
            for r in records
            if r["complete"]
            and not r["for_remote"]
            and r["transaction_hash"] == expected
        ]
        assert len(signed) == 1, records
        assert all(
            any(
                t["payment_hash"] == p["hash"] and t["expiry"] == p["expiry"]
                for t in signed[0]["tlcs"]
            )
            for p in (first, second)
        ), signed

        self._advance_past_deadline(second["deadline_ms"])
        self._confirm_natural_close_with_tlc(funding, expected, records, first, second)
        assert self._invoice_status(first["hash"]) == "Received"
        assert self._invoice_status(first["hash"]) != "Paid"
        assert self._invoice_status(second["hash"]) != "Paid"
        after = self._channel_view(self.client)
        assert int(after["local_balance"], 16) == balance_before, after
        assert self.cluster_clock.now_ms() < first["invoice_expires_at_ms"]

        self.cluster_clock.advance_to_ms(first["invoice_expires_at_ms"] + 60_000)
        for _ in range(2):
            self.Miner.miner_with_version(self.node, "0x0")
        time.sleep(3)
        assert self._invoice_status(first["hash"]) == "Received"
        assert (
            int(self._channel_view(self.client)["local_balance"], 16) == balance_before
        )

    # TEST-MAP: LSP-TIMEOUT-12
    def test_checkpoint_b_loser_recovers_remote_close(self):
        """Topology: P --(public 1000 CKB)--> T --(private 500 CKB)--> A.

        Reach Checkpoint B with pass-through CKB observation, let T's closing tx enter
        the real CKB pool first while A's competing tx receives genuine RBFRejected,
        confirm T's close on chain, and verify Hosted A converges to
        Closed(UNCOOPERATIVE_REMOTE) with NoSignatureRequired and 10s stability.
        """
        self.recovery_decoded = {}
        self.recovery_until = time.monotonic() + 700
        try:
            self._arm_signature_gate()
            funding = self._pause_isolated_miner()
            until = time.monotonic() + 20
            live = self._recovery_rpc(
                self.node.rpcUrl, "get_live_cell", [funding, False], until
            )
            assert live["status"] == "live" and live["cell"]
            payment = self._to_checkpoint_b(self._prepare_payment(expiry_seconds=86400))

            local = self._recovery_view(self.client, time.monotonic() + 10)
            remote = self._recovery_view(self.fiber1.client, time.monotonic() + 10)
            records = self._isolated_records(time.monotonic() + 10)
            a_records = [
                r
                for r in records
                if r["complete"]
                and not r["for_remote"]
                and r["transaction_hash"] == local["latest_commitment_transaction_hash"]
            ]
            t_records = [
                r
                for r in records
                if r["for_remote"]
                and r["transaction_hash"]
                == remote["latest_commitment_transaction_hash"]
            ]
            assert len(a_records) == len(t_records) == 1, records
            a_rec, t_rec = a_records[0], t_records[0]
            assert a_rec["signing_message"] != t_rec["signing_message"]
            with self.gate.lock:
                self.recovery_forwarded = copy.deepcopy(self.gate.forwarded)
            recovery_payment = {
                **payment,
                "funding": funding,
                "funding_lock": live["cell"]["output"]["lock"],
                "A": a_rec,
                "T": t_rec,
                "a_pubkey": remote["pubkey"],
                "t_pubkey": local["pubkey"],
            }

            # Align to T's 60s CheckChannels phase while miner is paused so T enters
            # CKB's real tx pool first and A's competing broadcast hits RBFRejected.
            self._align_tick_for_t_first()
            self._advance_past_deadline(recovery_payment["deadline_ms"])

            accepted = rejected = None
            acquisition_until = time.monotonic() + RELEASE_PROTECTION_WAIT_SECONDS + 30
            while time.monotonic() < acquisition_until:
                self._recovery_health(expect_miner=False)
                events = self._recovery_broadcasts(recovery_payment, acquisition_until)
                accepted = next((e for e in events["T"] if e.get("actual_hash")), None)
                rejected = next(
                    (
                        e
                        for e in events["A"]
                        if (e["response"].get("error") or {}).get("code") == -1111
                        and "RBFRejected"
                        in str((e["response"].get("error") or {}).get("data", ""))
                    ),
                    None,
                )
                if accepted and rejected:
                    break
                time.sleep(min(0.25, self._remaining(acquisition_until)))
            assert accepted and rejected, (
                "did not obtain real T acceptance and A RBFRejected",
                self.recovery_observer.snapshot()["events"],
            )
            winner_hash = accepted["actual_hash"]
            assert (
                _raw_transaction_hash(accepted["transaction"]) == winner_hash
            ), accepted
            a_rejected_hash = _raw_transaction_hash(rejected["transaction"])
            assert a_rejected_hash != winner_hash

            # Resume mining and confirm T's closing tx on chain + exact indexer visibility.
            self.node.start_miner()
            confirm_until = time.monotonic() + 60
            t_commit = None
            while t_commit is None:
                sample = self._recovery_sample(
                    recovery_payment, winner_hash, confirm_until
                )
                tx = sample["transaction"]
                if tx and tx["tx_status"]["status"] == "committed":
                    t_commit = sample["tx_observed"]
                    break
                time.sleep(min(0.25, self._remaining(confirm_until)))
            assert (
                self._recovery_decode(
                    sample["transaction"]["transaction"], confirm_until
                )
                == t_rec["signing_message"]
            )
            a_tx = self._recovery_rpc(
                self.node.rpcUrl, "get_transaction", [a_rejected_hash], confirm_until
            )
            assert not a_tx or a_tx["tx_status"]["status"] != "committed", a_tx
            spent = self._recovery_rpc(
                self.node.rpcUrl, "get_live_cell", [funding, False], confirm_until
            )
            assert (
                spent["status"] in ("dead", "unknown") and spent["cell"] is None
            ), spent

            ready_until = t_commit + 30
            while not self._recovery_ready(sample):
                sample = self._recovery_sample(
                    recovery_payment, winner_hash, ready_until
                )
                if not self._recovery_ready(sample):
                    time.sleep(min(0.25, self._remaining(ready_until)))
            t_ready = sample["finished"]

            # Observe Hosted A remote-close recovery across the 300s shutdown scan
            # window, plus at least 10s of post-recovery stability.
            recovery_due = t_ready + RELEASE_SHUTDOWN_RECOVERY_SECONDS
            hard_due = recovery_due + 20
            recovered = None
            while True:
                now = sample["finished"]
                complete = self._recovery_complete(sample, winner_hash)
                if recovered is not None:
                    assert complete, "A regressed after complete remote recovery"
                assert self._recovery_ready(
                    sample
                ), "confirmed funding input lost index visibility"
                if complete and recovered is None:
                    assert now <= recovery_due, "A recovered later than 330s"
                    recovered = now
                if recovered is not None and now >= recovered + 10:
                    logs = self._recovery_logs(recovery_payment)
                    assert (
                        logs
                    ), "correct business state lacks Hosted A recovery attribution logs"
                    self._recovery_health()
                    self._recovery_broadcasts(recovery_payment, hard_due)
                    break
                if recovered is None:
                    assert (
                        time.monotonic() < recovery_due
                    ), "A failed to recover within 330s scan window"
                time.sleep(
                    max(
                        0,
                        min(
                            2.0,
                            (hard_due if recovered else recovery_due)
                            - time.monotonic(),
                        ),
                    )
                )
                sample = self._recovery_sample(
                    recovery_payment,
                    winner_hash,
                    hard_due if recovered else recovery_due,
                )
        except _RecoveryBudgetExpired as error:
            raise AssertionError(str(error)) from error
        finally:
            self._recovery_cleanup()
