"""Reconciled Hosted Watchtower authorization, isolation, and payout-lock regressions.

Traces Fiber PR #1623 (LSP support) reconciled with Fiber PR #1783 (wallet-funded
Watchtower ExternalFundingRequired settlement) on unmodified release fnn.
Covers LSP-WATCHTOWER-01..04 and LSP-WATCHTOWER-08 without colliding with merged
LSP-WATCHTOWER-05..07 in test_hosted_watchtower_settlement*.py.
"""

from copy import deepcopy
import time

import requests

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.channel_upgrade import pool_spend
from framework.helper.fiber_ops import wait_for_result
from framework.helper.settlement_witness import CKB
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    HostedWallet,
    fund_self_funded_claim,
    rpc,
    sign_wallet_funding,
    start_hosted_public_node,
)
from test_cases.fiber.devnet.watch_tower._hosted_watchtower import (
    HostedWatchtowerTestBase,
)

MAX_WATCHTOWER_FEE = 10_000
SELF_FUNDED_FEE = 2_000


def _raw_rpc(url, method, params, token):
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params},
            timeout=10,
        )
        response.raise_for_status()
        return response.json()


class TestHostedWatchtowerAuthorization(HostedWatchtowerTestBase):
    """Hosted no-TLC Watchtower payout, approval, isolation, and destination checks."""

    tmp_path_name = "tmp/hosted-watchtower-authorization"
    ckb_rpc_port = 27901
    ckb_p2p_port = 27902
    fiber1_rpc_port = 27903
    fiber1_p2p_port = 27904
    fiber2_rpc_port = 27905
    fiber2_p2p_port = 27906
    extra_fiber_rpc_port = 27920
    extra_fiber_p2p_port = 27930

    def _open_private_channel(self, public_t, wallet, wallet_key, lock):
        public_pubkey = public_t.get_pubkey()
        opened = wallet.call(
            "open",
            timeout=120,
            params={
                "pubkey": public_pubkey,
                "public": False,
                "funding_amount": hex(500 * CKB),
                "commitment_fee_rate": hex(1000),
                "commitment_delay_epoch": "0x10000000001",
                "tlc_expiry_delta": hex(4 * 60 * 60 * 1000),
                "shutdown_script": lock,
                "funding_lock_script": lock,
                "external_channel_signer": wallet.status[
                    "channel_open_signer_material"
                ],
            },
        )
        channel_id = opened["channel_id"]
        signed_funding = sign_wallet_funding(
            self, opened["unsigned_funding_tx"], wallet_key
        )
        funding_hash = wallet.tenant_rpc(
            "submit_signed_funding_tx",
            {"channel_id": channel_id, "signed_funding_tx": signed_funding},
        )["funding_tx_hash"]
        channel, funding = self._wait_for_hosted_channel(
            wallet, channel_id, funding_hash
        )
        assert not channel["pending_tlcs"], channel
        assert int(channel["local_balance"], 16) > 0, channel
        assert int(channel["remote_balance"], 16) > 0, channel
        return channel_id, funding

    def _force_close_to_full_maturity(
        self, ckb, public_t, operator_token, channel_id, funding
    ):
        self.node.stop_miner()
        rpc(
            public_t.get_client().url,
            "shutdown_channel",
            [{"channel_id": channel_id, "force": True}],
            token=operator_token,
        )
        commitment_hash = self._wait_for_pending_commitment(ckb, funding)
        commitment = self.Miner.miner_until_tx_committed(self.node, commitment_hash)
        commitment_outpoint = {"tx_hash": commitment_hash, "index": "0x0"}
        tx = commitment["transaction"]
        assert tx["outputs"][0]["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
        origin = self._epoch(
            ckb.get_block(commitment["tx_status"]["block_hash"])["header"]
        )
        target_epoch = origin + 1
        deadline = time.monotonic() + 180
        while self._epoch(ckb.get_tip_header()) < target_epoch:
            assert time.monotonic() < deadline, "180s 内未推进到完整承诺延迟"
            ckb.generate_block()
        return commitment_outpoint, tx

    @staticmethod
    def _wait_settlement_request(wallet, channel_id, timeout=90):
        def ready():
            status = wallet.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_id}
            )["status"]
            if (
                status["type"] == "ExternalFundingRequired"
                and status["content"]["key_purpose"]["type"] == "Settlement"
            ):
                return status
            return None

        return wait_for_result(
            "Watchtower 发出 Settlement ExternalFundingRequired",
            ready,
            timeout=timeout,
        )

    def _walk_settlement_chain(self, ckb, commitment_outpoint, timeout=120):
        """Wait for all commitment descendants to confirm and return the ordered chain."""
        settlement = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
        matured_descendants = set()

        def fully_settled():
            chain = []
            current = commitment_outpoint
            for _ in range(4):
                spend = settlement.find_spending_transaction(current)
                if spend is None:
                    if (
                        current != commitment_outpoint
                        and current["tx_hash"] not in matured_descendants
                        and pool_spend(ckb, current) is None
                    ):
                        cell_tx = ckb.get_transaction(current["tx_hash"])
                        cell_epoch = self._epoch(
                            ckb.get_block(cell_tx["tx_status"]["block_hash"])["header"]
                        )
                        if self._epoch(ckb.get_tip_header()) < cell_epoch + 1:
                            ckb.generate_epochs("0x1", 0)
                        matured_descendants.add(current["tx_hash"])
                    self.Miner.miner_with_version(self.node, "0x0")
                    return None
                chain.append((current, spend))
                next_commitment = next(
                    (
                        {"tx_hash": spend["hash"], "index": hex(idx)}
                        for idx, output in enumerate(spend["outputs"])
                        if output["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
                    ),
                    None,
                )
                if next_commitment is None:
                    return chain
                current = next_commitment
            raise AssertionError(f"unexpected commitment chain length: {chain}")

        return wait_for_result(
            "双方链上结算完成至无剩余承诺", fully_settled, timeout=timeout
        )

    def _assert_two_party_conservation(
        self,
        ckb,
        funding,
        commitment_outpoint,
        commitment_tx,
        tenant_lock,
        operator_reserve,
        tenant_tx_hash,
    ):
        funding_tx = ckb.get_transaction(funding["tx_hash"])["transaction"]
        c_fund = int(funding_tx["outputs"][int(funding["index"], 16)]["capacity"], 16)
        c0 = int(commitment_tx["outputs"][0]["capacity"], 16)
        f_close = c_fund - c0
        assert f_close >= 0, (c_fund, c0)

        chain = self._walk_settlement_chain(ckb, commitment_outpoint)
        assert len(chain) == 2, chain
        settlement_helper = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)

        tenant_txs = [tx for _, tx in chain if tx["hash"] == tenant_tx_hash]
        assert len(tenant_txs) == 1, (tenant_tx_hash, [tx["hash"] for _, tx in chain])
        tenant_tx = tenant_txs[0]
        tenant_inputs = [item["previous_output"] for item in tenant_tx["inputs"]]
        assert len(tenant_inputs) == 1, tenant_tx
        assert operator_reserve not in tenant_inputs, tenant_tx

        total_extracted = 0
        total_fees = 0
        tenant_net_total = 0
        other_net_total = 0
        for spent_outpoint, tx in chain:
            in_cap = sum(
                int(
                    ckb.get_transaction(item["previous_output"]["tx_hash"])[
                        "transaction"
                    ]["outputs"][int(item["previous_output"]["index"], 16)]["capacity"],
                    16,
                )
                for item in tx["inputs"]
            )
            out_cap = sum(int(output["capacity"], 16) for output in tx["outputs"])
            fee = in_cap - out_cap
            assert fee > 0, (tx["hash"], fee)
            if tx["hash"] == tenant_tx_hash:
                assert fee <= MAX_WATCHTOWER_FEE, fee
            c_in = int(
                ckb.get_transaction(spent_outpoint["tx_hash"])["transaction"][
                    "outputs"
                ][int(spent_outpoint["index"], 16)]["capacity"],
                16,
            )
            c_rem = sum(
                int(output["capacity"], 16)
                for output in tx["outputs"]
                if output["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
            )
            total_extracted += c_in - c_rem
            total_fees += fee
            non_commit_outs = [
                output
                for output in tx["outputs"]
                if output["lock"]["code_hash"] != COMMIT_LOCK_CODE_HASH
            ]
            aux_in = in_cap - c_in
            net_non_commit = (
                sum(int(output["capacity"], 16) for output in non_commit_outs) - aux_in
            )
            if tx["hash"] == tenant_tx_hash:
                assert len(tx["inputs"]) == 1, tx
                assert all(o["lock"] == tenant_lock for o in non_commit_outs), tx
                tenant_net_total += net_non_commit
            else:
                other_net_total += net_non_commit

        assert total_extracted == c0, (total_extracted, c0)
        assert tenant_net_total > 0 and other_net_total > 0, (
            tenant_net_total,
            other_net_total,
        )
        assert tenant_net_total + other_net_total + total_fees + f_close == c_fund, (
            tenant_net_total,
            other_net_total,
            total_fees,
            f_close,
            c_fund,
        )
        # Tenant settlement itself must not spend the operator reserve cell.
        tenant_tx = next(tx for _, tx in chain if tx["hash"] == tenant_tx_hash)
        assert all(
            item["previous_output"] != operator_reserve for item in tenant_tx["inputs"]
        ), tenant_tx
        # Verify post-settlement stability across at least two 3s Watchtower scan cycles.
        for _ in range(2):
            ckb.generate_block()
            time.sleep(3)
        assert (
            settlement_helper.find_spending_transaction(commitment_outpoint)["hash"]
            == chain[0][1]["hash"]
        )
        return chain

    def _submit_self_funded_settlement(
        self, ckb, wallet, channel_id, tenant_lock, *, max_attempts=3
    ):
        """Handle self-funded ExternalFundingRequired, retrying if T settled first."""
        for _ in range(max_attempts):
            request = self._wait_settlement_request(wallet, channel_id)
            template = request["content"]["transaction"]
            commit_input = template["inputs"][0]["previous_output"]
            competing = pool_spend(ckb, commit_input)
            if competing is not None:
                self.Miner.miner_until_tx_committed(self.node, competing)
                time.sleep(2)
                continue
            if (
                ckb.get_live_cell(commit_input["index"], commit_input["tx_hash"])[
                    "status"
                ]
                != "live"
            ):
                ckb.generate_block()
                time.sleep(3)
                continue
            funded = fund_self_funded_claim(template, tenant_lock, SELF_FUNDED_FEE)
            try:
                accepted = wallet.call(
                    "claim",
                    channel_id=channel_id,
                    request_id=request["request_id"],
                    transaction=funded,
                    destination=tenant_lock,
                    funding_input=None,
                    max_fee=MAX_WATCHTOWER_FEE,
                )
            except AssertionError:
                if (
                    ckb.get_live_cell(commit_input["index"], commit_input["tx_hash"])[
                        "status"
                    ]
                    != "live"
                ):
                    ckb.generate_block()
                    time.sleep(3)
                    continue
                raise
            assert accepted["status"]["type"] == "Applied", accepted
            tx_hash = accepted["tx_hash"]
            settlement_helper = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)

            def _broadcast_or_competing(h=tx_hash, inp=commit_input):
                if self._pending_transaction(ckb, h):
                    return ("mine_a", h)
                other = pool_spend(ckb, inp)
                if other is not None and other != h:
                    return ("competing_pool", other)
                spent = settlement_helper.find_spending_transaction(inp)
                if spent is not None and spent["hash"] != h:
                    return ("competing_committed", spent["hash"])
                return None

            outcome, target_hash = wait_for_result(
                "Watchtower 广播租户结算交易或 T 并发消费承诺",
                _broadcast_or_competing,
            )
            if outcome == "mine_a":
                self.Miner.miner_until_tx_committed(self.node, target_hash)
                return accepted
            if outcome == "competing_pool":
                self.Miner.miner_until_tx_committed(self.node, target_hash)
            time.sleep(2)
        raise AssertionError("未能在有限重试内完成租户结算提交")

    # TEST-MAP: LSP-WATCHTOWER-01
    def test_independent_payout_settlement_and_conservation(self):
        """Topology: Hosted A --(private 500/500 CKB, no TLC)--> Public T.

        A uses independent payout lock D_A != operator_lock S. After T force-closes and
        matures, A settles to D_A via ExternalFundingRequired without spending operator
        reserves, both parties settle to zero remaining commitment, and capacities conserve.
        """
        ckb = self.node.getClient()
        public_t, operator_token = start_hosted_public_node(
            self, self.generate_account(2500), max_active_tenants=2
        )
        alice_key = self.generate_account(900)
        alice_lock = self._wallet_lock(
            self.Ckb_cli.util_key_info_by_private_key(alice_key)
        )
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        assert alice_lock != operator_lock

        reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, operator["address"]["testnet"], 100, ckb.url
        )
        operator_reserve = self._confirmed_wallet_output(
            reserve_hash, operator_lock, 100 * CKB
        )

        with HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-w01",
        ) as wallet_a:
            wallet_a.configure_chain(self)
            channel_id, funding = self._open_private_channel(
                public_t, wallet_a, alice_key, alice_lock
            )
            commitment_outpoint, commitment_tx = self._force_close_to_full_maturity(
                ckb, public_t, operator_token, channel_id, funding
            )
            accepted = self._submit_self_funded_settlement(
                ckb, wallet_a, channel_id, alice_lock
            )
            self._assert_two_party_conservation(
                ckb,
                funding,
                commitment_outpoint,
                commitment_tx,
                alice_lock,
                operator_reserve,
                accepted["tx_hash"],
            )

    # TEST-MAP: LSP-WATCHTOWER-02
    def test_missing_approval_refuses_then_explicit_approval_settles(self):
        """Topology: Hosted A --(private 500/500 CKB, no TLC)--> Public T.

        Without local watchtower approval, real Agent.handle_event rejects the mature
        ExternalFundingRequired request; across multiple scan cycles A submits nothing
        and A's share stays unsettled on-chain; after explicit approval/signing, A
        settles cleanly (including from a descendant commitment if T settled first).
        """
        ckb = self.node.getClient()
        public_t, operator_token = start_hosted_public_node(
            self, self.generate_account(2500), max_active_tenants=2
        )
        alice_key = self.generate_account(900)
        alice_lock = self._wallet_lock(
            self.Ckb_cli.util_key_info_by_private_key(alice_key)
        )
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, operator["address"]["testnet"], 100, ckb.url
        )
        operator_reserve = self._confirmed_wallet_output(
            reserve_hash, operator_lock, 100 * CKB
        )

        with HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-w02",
        ) as wallet_a:
            wallet_a.configure_chain(self)
            channel_id, funding = self._open_private_channel(
                public_t, wallet_a, alice_key, alice_lock
            )
            commitment_outpoint, commitment_tx = self._force_close_to_full_maturity(
                ckb, public_t, operator_token, channel_id, funding
            )
            self._wait_settlement_request(wallet_a, channel_id)
            refusal = wallet_a.call(
                "handle_unapproved_watchtower", channel_id=channel_id
            )
            assert refusal["handled"] is False, refusal
            assert (
                "watchtower request requires local authorization" in refusal["error"]
            ), refusal

            # Observe across >= 5 watchtower 3s scan cycles: A must never settle unapproved
            # (T may settle T's own share, leaving Alice's share in a live descendant cell).
            settlement = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
            start = time.monotonic()
            while time.monotonic() - start < 16:
                ckb.generate_block()
                status = wallet_a.tenant_rpc(
                    "get_watchtower_signing_status", {"channel_id": channel_id}
                )["status"]
                assert status["type"] == "ExternalFundingRequired", status
                current = commitment_outpoint
                for _ in range(4):
                    spend = settlement.find_spending_transaction(current)
                    if spend is None:
                        break
                    assert not any(
                        out["lock"] == alice_lock for out in spend["outputs"]
                    ), spend
                    next_commit = next(
                        (
                            {"tx_hash": spend["hash"], "index": hex(idx)}
                            for idx, out in enumerate(spend["outputs"])
                            if out["lock"]["code_hash"] == COMMIT_LOCK_CODE_HASH
                        ),
                        None,
                    )
                    assert next_commit is not None, spend
                    current = next_commit
                assert (
                    ckb.get_live_cell(current["index"], current["tx_hash"])["status"]
                    == "live"
                )
                time.sleep(3)

            def _request_targets_live_commitment():
                status = wallet_a.tenant_rpc(
                    "get_watchtower_signing_status", {"channel_id": channel_id}
                )["status"]
                if status.get("type") != "ExternalFundingRequired":
                    return None
                commit_input = status["content"]["transaction"]["inputs"][0][
                    "previous_output"
                ]
                if (
                    ckb.get_live_cell(commit_input["index"], commit_input["tx_hash"])[
                        "status"
                    ]
                    == "live"
                ):
                    return status
                return None

            wait_for_result(
                "未授权观察期结束后 A 的结算请求仍指向链上存活承诺",
                _request_targets_live_commitment,
                timeout=30,
            )

            accepted = self._submit_self_funded_settlement(
                ckb, wallet_a, channel_id, alice_lock
            )
            self._assert_two_party_conservation(
                ckb,
                funding,
                commitment_outpoint,
                commitment_tx,
                alice_lock,
                operator_reserve,
                accepted["tx_hash"],
            )

    # TEST-MAP: LSP-WATCHTOWER-03
    def test_cross_tenant_watchtower_read_isolation(self):
        """Topology: Hosted A & Hosted B --(private 500/500 CKB each)--> Public T.

        B reads its own watchtower status cleanly; T force-closes A and matures; B
        queries A's channel_id and gets an RPC error leaking zero request details while
        A's live request stays untouched; A then settles and B's channel stays ready.
        """
        ckb = self.node.getClient()
        public_t, operator_token = start_hosted_public_node(
            self, self.generate_account(4000), max_active_tenants=4
        )
        alice_key = self.generate_account(900)
        alice_lock = self._wallet_lock(
            self.Ckb_cli.util_key_info_by_private_key(alice_key)
        )
        bob_key = self.generate_account(900)
        bob_lock = self._wallet_lock(self.Ckb_cli.util_key_info_by_private_key(bob_key))
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, operator["address"]["testnet"], 100, ckb.url
        )
        operator_reserve = self._confirmed_wallet_output(
            reserve_hash, operator_lock, 100 * CKB
        )

        with HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-w03-a",
        ) as wallet_a, HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-w03-b",
        ) as wallet_b:
            wallet_a.configure_chain(self)
            wallet_b.configure_chain(self)
            channel_a, funding_a = self._open_private_channel(
                public_t, wallet_a, alice_key, alice_lock
            )
            channel_b, _ = self._open_private_channel(
                public_t, wallet_b, bob_key, bob_lock
            )
            # Positive control: B can query its own watchtower status.
            own_b = wallet_b.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_b}
            )
            assert own_b["status"]["type"] == "NoSignatureRequired", own_b

            commitment_outpoint, commitment_tx = self._force_close_to_full_maturity(
                ckb, public_t, operator_token, channel_a, funding_a
            )
            request_a = self._wait_settlement_request(wallet_a, channel_a)

            cross = _raw_rpc(
                public_t.get_client().url,
                "get_watchtower_signing_status",
                [{"channel_id": channel_a}],
                wallet_b.tenant_token,
            )
            assert "error" in cross and "result" not in cross, cross
            assert request_a["request_id"] not in str(cross), cross

            after_a = wallet_a.tenant_rpc(
                "get_watchtower_signing_status", {"channel_id": channel_a}
            )["status"]
            assert after_a["request_id"] == request_a["request_id"], (
                request_a,
                after_a,
            )

            accepted = self._submit_self_funded_settlement(
                ckb, wallet_a, channel_a, alice_lock
            )
            self._assert_two_party_conservation(
                ckb,
                funding_a,
                commitment_outpoint,
                commitment_tx,
                alice_lock,
                operator_reserve,
                accepted["tx_hash"],
            )
            assert (
                self._hosted_channel(wallet_b, channel_b)["state"]["state_name"]
                == "ChannelReady"
            )

    # TEST-MAP: LSP-WATCHTOWER-04
    def test_cross_tenant_watchtower_submit_isolation(self):
        """Topology: Hosted A & Hosted B --(private 500/500 CKB each)--> Public T.

        First prove B has real watchtower write permission by settling B's own channel
        end-to-end. Then force-close A, prepare A's valid signed submission, submit it
        using B's token (must fail without consuming A's request), and finally submit
        the exact same signed params with A's token and verify Applied + conservation.
        """
        ckb = self.node.getClient()
        public_t, operator_token = start_hosted_public_node(
            self, self.generate_account(4000), max_active_tenants=4
        )
        alice_key = self.generate_account(900)
        alice_lock = self._wallet_lock(
            self.Ckb_cli.util_key_info_by_private_key(alice_key)
        )
        bob_key = self.generate_account(900)
        bob_lock = self._wallet_lock(self.Ckb_cli.util_key_info_by_private_key(bob_key))
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, operator["address"]["testnet"], 100, ckb.url
        )
        operator_reserve = self._confirmed_wallet_output(
            reserve_hash, operator_lock, 100 * CKB
        )

        with HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-w04-a",
        ) as wallet_a, HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-w04-b",
        ) as wallet_b:
            wallet_a.configure_chain(self)
            wallet_b.configure_chain(self)
            channel_a, funding_a = self._open_private_channel(
                public_t, wallet_a, alice_key, alice_lock
            )
            channel_b, funding_b = self._open_private_channel(
                public_t, wallet_b, bob_key, bob_lock
            )

            # Positive write control: B settles its own channel end-to-end.
            commit_b, commit_tx_b = self._force_close_to_full_maturity(
                ckb, public_t, operator_token, channel_b, funding_b
            )
            accepted_b = self._submit_self_funded_settlement(
                ckb, wallet_b, channel_b, bob_lock
            )
            self._assert_two_party_conservation(
                ckb,
                funding_b,
                commit_b,
                commit_tx_b,
                bob_lock,
                operator_reserve,
                accepted_b["tx_hash"],
            )

            # Force-close A and prepare A's real signed Watchtower submission.
            commit_a, commit_tx_a = self._force_close_to_full_maturity(
                ckb, public_t, operator_token, channel_a, funding_a
            )
            for _ in range(3):
                request_a = self._wait_settlement_request(wallet_a, channel_a)
                template = request_a["content"]["transaction"]
                commit_input = template["inputs"][0]["previous_output"]
                competing = pool_spend(ckb, commit_input)
                if competing is not None:
                    self.Miner.miner_until_tx_committed(self.node, competing)
                    time.sleep(2)
                    continue
                if (
                    ckb.get_live_cell(commit_input["index"], commit_input["tx_hash"])[
                        "status"
                    ]
                    != "live"
                ):
                    ckb.generate_block()
                    time.sleep(3)
                    continue
                funded = fund_self_funded_claim(template, alice_lock, SELF_FUNDED_FEE)
                prepared = wallet_a.call(
                    "prepare_claim",
                    channel_id=channel_a,
                    request_id=request_a["request_id"],
                    transaction=funded,
                    destination=alice_lock,
                    funding_input=None,
                    max_fee=MAX_WATCHTOWER_FEE,
                )
                submit_params = prepared["submit_params"]
                # Cross-tenant write attempt by B using A's valid signed submission.
                cross = _raw_rpc(
                    public_t.get_client().url,
                    "submit_watchtower_signature",
                    [submit_params],
                    wallet_b.tenant_token,
                )
                assert "error" in cross and "result" not in cross, cross
                if (
                    ckb.get_live_cell(commit_input["index"], commit_input["tx_hash"])[
                        "status"
                    ]
                    != "live"
                ):
                    ckb.generate_block()
                    time.sleep(3)
                    continue
                # Owner submits the exact same signed params and receives Applied.
                owner_reply = wallet_a.tenant_rpc(
                    "submit_watchtower_signature", submit_params
                )
                assert owner_reply == {"type": "Applied"}, owner_reply
                tx_hash = prepared["tx_hash"]
                wait_for_result(
                    "Watchtower 广播租户 A 结算交易",
                    lambda: self._pending_transaction(ckb, tx_hash),
                )
                self.Miner.miner_until_tx_committed(self.node, tx_hash)
                self._assert_two_party_conservation(
                    ckb,
                    funding_a,
                    commit_a,
                    commit_tx_a,
                    alice_lock,
                    operator_reserve,
                    tx_hash,
                )
                return
            raise AssertionError("未能在有限重试内取得有效的跨租户提交检查点")

    # TEST-MAP: LSP-WATCHTOWER-08
    def test_sdk_rejects_mutated_payout_lock_check_only(self):
        """Topology: Hosted A --(private 500/500 CKB, no TLC)--> Public T.

        With fixed D_A authorization and identical inputs/capacities/fee, verify the
        real SDK accepts the unmodified candidate paying D_A (check-only), rejects
        replacing the payout lock with either operator_lock or an unrelated lock D_X
        without signing or submitting, still accepts the unmodified candidate, and
        then settles cleanly to D_A.
        """
        ckb = self.node.getClient()
        public_t, operator_token = start_hosted_public_node(
            self, self.generate_account(2500), max_active_tenants=2
        )
        alice_key = self.generate_account(900)
        alice_lock = self._wallet_lock(
            self.Ckb_cli.util_key_info_by_private_key(alice_key)
        )
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        third_party_key = self.generate_account(100)
        third_party_lock = self._wallet_lock(
            self.Ckb_cli.util_key_info_by_private_key(third_party_key)
        )
        assert (
            len({alice_lock["args"], operator_lock["args"], third_party_lock["args"]})
            == 3
        )
        reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, operator["address"]["testnet"], 100, ckb.url
        )
        operator_reserve = self._confirmed_wallet_output(
            reserve_hash, operator_lock, 100 * CKB
        )

        with HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-w08",
        ) as wallet_a:
            wallet_a.configure_chain(self)
            channel_id, funding = self._open_private_channel(
                public_t, wallet_a, alice_key, alice_lock
            )
            commitment_outpoint, commitment_tx = self._force_close_to_full_maturity(
                ckb, public_t, operator_token, channel_id, funding
            )
            request = self._wait_settlement_request(wallet_a, channel_id)
            template = request["content"]["transaction"]
            good_tx = fund_self_funded_claim(template, alice_lock, SELF_FUNDED_FEE)

            # 1. Positive control: unmodified candidate paying D_A passes check-only.
            ok_before = wallet_a.call(
                "check_claim_only",
                channel_id=channel_id,
                request_id=request["request_id"],
                transaction=good_tx,
                destination=alice_lock,
                funding_input=None,
                max_fee=MAX_WATCHTOWER_FEE,
            )
            assert ok_before["prepared"] is True, ok_before

            # 2. Single-variable payout lock mutation to operator_lock and third_party_lock.
            for label, bad_lock in (
                ("operator_lock", operator_lock),
                ("third_party_lock", third_party_lock),
            ):
                mutated = deepcopy(good_tx)
                mutated["outputs"][-1]["lock"] = bad_lock
                error = wallet_a.call(
                    "check_claim_only",
                    expect_error=True,
                    channel_id=channel_id,
                    request_id=request["request_id"],
                    transaction=mutated,
                    destination=alice_lock,
                    funding_input=None,
                    max_fee=MAX_WATCHTOWER_FEE,
                )
                assert "unapproved on-chain destination" in error.lower(), (
                    label,
                    error,
                )

            # 3. Unmodified candidate still passes check-only, then settles to D_A.
            ok_after = wallet_a.call(
                "check_claim_only",
                channel_id=channel_id,
                request_id=request["request_id"],
                transaction=good_tx,
                destination=alice_lock,
                funding_input=None,
                max_fee=MAX_WATCHTOWER_FEE,
            )
            assert ok_after["prepared"] is True, ok_after
            accepted = self._submit_self_funded_settlement(
                ckb, wallet_a, channel_id, alice_lock
            )
            self._assert_two_party_conservation(
                ckb,
                funding,
                commitment_outpoint,
                commitment_tx,
                alice_lock,
                operator_reserve,
                accepted["tx_hash"],
            )
