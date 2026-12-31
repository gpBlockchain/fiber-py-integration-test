"""Time-accelerated Hosted LSP TLC timeout refund and terminal convergence.

Traces Fiber PR #1623 (LSP support) reconciled with Fiber PR #1783 (ExternalFundingRequired)
on unmodified release fnn using ClusterClock (libfaketime) under default pytest.
Covers LSP-REFUND-01, LSP-REFUND-02, and LSP-REFUND-03 end-to-end.
"""

import hashlib
import os
import time

from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.cluster_clock import resolve_faketime_library, scheduling_now
from framework.helper.channel_settlement import ChannelSettlement
from framework.helper.channel_upgrade import pool_spend
from framework.helper.fiber_ops import wait_for_result
from framework.helper.settlement_witness import CKB
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    HostedWallet,
    fund_ckb_claim,
    fund_self_funded_claim,
    rpc,
    sign_wallet_funding,
    start_hosted_public_node,
)
from test_cases.fiber.devnet.watch_tower._hosted_watchtower import (
    HostedWatchtowerTestBase,
)

TLC_AMOUNT = CKB
MAX_WATCHTOWER_FEE = 10_000
CLAIM_FEE = 2_000
FINAL_EXPIRY_DELTA_MS = 14_400_000


class TestTlcTimeoutRefund(HostedWatchtowerTestBase):
    """End-to-end Hosted A -> Public T hold-payment TLC timeout refund with ClusterClock."""

    tmp_path_name = "tmp/lsp-tlc-timeout-refund"
    ckb_rpc_port = 28101
    ckb_p2p_port = 28102
    fiber1_rpc_port = 28103
    fiber1_p2p_port = 28104
    fiber2_rpc_port = 28105
    fiber2_p2p_port = 28106
    extra_fiber_rpc_port = 28120
    extra_fiber_p2p_port = 28130

    @classmethod
    def setup_class(cls):
        cls.virtual_clock_library = resolve_faketime_library()
        super().setup_class()

    def _wait_chain_median_time(self, ckb, target_ms, timeout=120):
        deadline = scheduling_now() + timeout
        observed = None
        while scheduling_now() < deadline:
            header = ckb.get_tip_header()
            observed = int(ckb.get_block_median_time(header["hash"]), 16)
            if observed >= target_ms:
                return observed
            ckb.generate_block()
            time.sleep(0.2)
        raise AssertionError(
            f"CKB median time stayed at {observed}, below {target_ms} after {timeout}s"
        )

    def _advance_clock_and_mine_maturity(self, ckb, commitment, expiry_ms):
        self.cluster_clock.advance_to_ms(expiry_ms + 60_000)
        origin = self._epoch(
            ckb.get_block(commitment["tx_status"]["block_hash"])["header"]
        )
        target_epoch = origin + 1
        ckb.generate_epochs("0x1", 0)
        deadline = scheduling_now() + 120
        while self._epoch(ckb.get_tip_header()) < target_epoch:
            assert scheduling_now() < deadline, "120s 内未推进至完整承诺延迟"
            ckb.generate_block()
        median_ms = self._wait_chain_median_time(ckb, expiry_ms + 1_000)
        assert median_ms >= expiry_ms + 1_000, (median_ms, expiry_ms)
        return median_ms

    def _walk_committed_chain(self, ckb, commitment_outpoint):
        settlement = ChannelSettlement(ckb, COMMIT_LOCK_CODE_HASH)
        chain = []
        current = commitment_outpoint
        for _ in range(4):
            spend = settlement.find_spending_transaction(current)
            if spend is None:
                return chain, current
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
                return chain, None
            current = next_commitment
        raise AssertionError(f"unexpected commitment chain length: {chain}")

    # TEST-MAP: LSP-REFUND-01
    # TEST-MAP: LSP-REFUND-02
    # TEST-MAP: LSP-REFUND-03
    def test_hold_payment_timeout_refund_and_convergence(self):
        """Topology: Hosted A --(private 500/500 CKB, 1-epoch delay)--> Public T.

        1. (LSP-REFUND-01) A sends a real 1 CKB sha256 hold payment to T with no
           preimage shared. After both sides commit the TLC and T's invoice is Received,
           T force-closes; while chain median time stays below TLC expiry E, observe
           multiple 3s Watchtower scan cycles and verify the target TLC is never
           refunded, claimed, or swept early.
        2. (LSP-REFUND-02) Advance ClusterClock once past E and mine blocks until chain
           median time > E and full commitment delay is met. Handle A's Watchtower
           ExternalFundingRequired requests (supporting either independent TLC timeout
           refund + A settlement, or T-first then A final sweep), confirm all commitment
           outputs settle to zero remainder, and assert exact integer capacity/fee
           conservation without spending operator wallet inputs.
        3. (LSP-REFUND-03) Without further clock changes, verify A's payment converges
           to Failed (no preimage), T's invoice stays Received, both channels converge
           to Closed(UNCOOPERATIVE_REMOTE / UNCOOPERATIVE_LOCAL) with
           WAITING_ONCHAIN_SETTLEMENT cleared and target TLC removed, and hold stability.
        """
        ckb = self.node.getClient()
        public_t, operator_token = start_hosted_public_node(
            self,
            self.generate_account(2500),
            max_active_tenants=2,
            extra_env=self.cluster_clock.process_env(),
        )
        public_pubkey = public_t.get_pubkey()
        alice_key = self.generate_account(1200)
        alice = self.Ckb_cli.util_key_info_by_private_key(alice_key)
        alice_lock = self._wallet_lock(alice)
        operator = public_t.get_account()
        operator_lock = self._wallet_lock(operator)
        assert alice_lock != operator_lock

        reserve_cap = 100 * CKB
        alice_reserve_hash = self.Ckb_cli.wallet_transfer_by_private_key(
            self.account1_private_key, alice["address"]["testnet"], 100, ckb.url
        )
        alice_reserve = self._confirmed_wallet_output(
            alice_reserve_hash, alice_lock, reserve_cap
        )

        with HostedWallet(
            public_t,
            ckb.url,
            operator_token,
            self.hosted_wallet_assets,
            store_name="hosted-wallet-refund",
            extra_env=self.cluster_clock.process_env(),
        ) as wallet_a:
            wallet_a.configure_chain(self)
            opened = wallet_a.call(
                "open",
                timeout=120,
                params={
                    "pubkey": public_pubkey,
                    "public": False,
                    "funding_amount": hex(500 * CKB),
                    "commitment_fee_rate": hex(1000),
                    "commitment_delay_epoch": "0x10000000001",
                    "tlc_expiry_delta": hex(FINAL_EXPIRY_DELTA_MS),
                    "shutdown_script": alice_lock,
                    "funding_lock_script": alice_lock,
                    "external_channel_signer": wallet_a.status[
                        "channel_open_signer_material"
                    ],
                },
            )
            channel_id = opened["channel_id"]
            signed_funding = sign_wallet_funding(
                self, opened["unsigned_funding_tx"], alice_key
            )
            funding_hash = wallet_a.tenant_rpc(
                "submit_signed_funding_tx",
                {"channel_id": channel_id, "signed_funding_tx": signed_funding},
            )["funding_tx_hash"]
            channel_before, funding = self._wait_for_hosted_channel(
                wallet_a, channel_id, funding_hash
            )
            assert not channel_before["pending_tlcs"], channel_before

            # 1. Create a hold invoice on Public T (preimage stays secret), authorize
            #    outbound payment on Hosted A, and send 1 CKB directly A -> T.
            secret_preimage = os.urandom(32)
            payment_hash = "0x" + hashlib.sha256(secret_preimage).hexdigest()
            invoice = rpc(
                public_t.get_client().url,
                "new_invoice",
                [
                    {
                        "amount": hex(TLC_AMOUNT),
                        "currency": "Fibd",
                        "payment_hash": payment_hash,
                        "hash_algorithm": "sha256",
                        "allow_mpp": False,
                        "expiry": hex(86_400),
                        "final_expiry_delta": hex(FINAL_EXPIRY_DELTA_MS),
                    }
                ],
                token=operator_token,
            )
            assert invoice["invoice"]["data"]["payment_hash"] == payment_hash
            now_ms = self.cluster_clock.now_ms()
            wallet_a.call(
                "authorize_payment",
                channel_id=channel_id,
                terms={
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                    "inbound": False,
                    "amount": TLC_AMOUNT,
                    "expires_at_ms": now_ms + 3_600_000,
                    "min_tlc_expiry_delta_ms": 900_000,
                    "max_tlc_expiry_ms": now_ms + 172_800_000,
                },
            )
            sent = wallet_a.tenant_rpc(
                "send_payment",
                {
                    "invoice": invoice["invoice_address"],
                    "final_tlc_expiry_delta": hex(FINAL_EXPIRY_DELTA_MS),
                    "tlc_expiry_limit": hex(86_400_000),
                    "timeout": hex(86_400),
                    "max_fee_amount": "0x0",
                    "max_parts": "0x1",
                    "keysend": False,
                    "allow_self_payment": False,
                },
            )
            assert sent["payment_hash"] == payment_hash, sent

            def committed_outbound_tlc():
                wallet_a.call("poll", channel_id=channel_id)
                inv = rpc(
                    public_t.get_client().url,
                    "get_invoice",
                    [{"payment_hash": payment_hash}],
                    token=operator_token,
                )
                pay = wallet_a.tenant_rpc("get_payment", {"payment_hash": payment_hash})
                assert pay["status"] != "Failed", pay
                if inv["status"] != "Received" or pay["status"] != "Inflight":
                    return None
                ch_a = self._hosted_channel(wallet_a, channel_id)
                ch_t = next(
                    c
                    for c in rpc(
                        public_t.get_client().url,
                        "list_channels",
                        [{"include_closed": True}],
                        token=operator_token,
                    )["channels"]
                    if c["channel_id"] == channel_id
                )
                tlcs_a = [
                    t
                    for t in ch_a["pending_tlcs"]
                    if t["payment_hash"] == payment_hash
                    and t["status"] == {"Outbound": "Committed"}
                ]
                tlcs_t = [
                    t
                    for t in ch_t["pending_tlcs"]
                    if t["payment_hash"] == payment_hash
                    and t["status"] == {"Inbound": "Committed"}
                ]
                if len(tlcs_a) == 1 and len(tlcs_t) == 1:
                    return tlcs_a[0], tlcs_t[0]
                return None

            tlc_a, tlc_t = wait_for_result(
                "A->T 1 CKB 出账 TLC 双方已承诺且 T 发票为 Received",
                committed_outbound_tlc,
            )
            assert int(tlc_a["amount"], 16) == int(tlc_t["amount"], 16) == TLC_AMOUNT
            expiry_ms = int(tlc_a["expiry"], 16)
            assert expiry_ms == int(tlc_t["expiry"], 16)
            assert expiry_ms > self.cluster_clock.now_ms()

            # Stage 1 (LSP-REFUND-01): Public T force-closes before expiry; observe
            # immature window across >= 4 Watchtower 3s scan cycles.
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
            commitment_tx = commitment["transaction"]
            assert (
                commitment_tx["outputs"][0]["lock"]["code_hash"]
                == COMMIT_LOCK_CODE_HASH
            )

            immature_start = scheduling_now()
            while scheduling_now() - immature_start < 15:
                ckb.generate_block()
                median_ms = int(
                    ckb.get_block_median_time(ckb.get_tip_header()["hash"]), 16
                )
                assert median_ms < expiry_ms, (median_ms, expiry_ms)
                _, live_commit = self._walk_committed_chain(ckb, commitment_outpoint)
                assert (
                    live_commit is not None
                ), "commitment was prematurely swept before expiry"
                pay = wallet_a.tenant_rpc("get_payment", {"payment_hash": payment_hash})
                assert (
                    pay["status"] != "Success" and pay.get("payment_preimage") is None
                )
                inv = rpc(
                    public_t.get_client().url,
                    "get_invoice",
                    [{"payment_hash": payment_hash}],
                    token=operator_token,
                )
                assert inv["status"] == "Received", inv
                wt_status = wallet_a.tenant_rpc(
                    "get_watchtower_signing_status", {"channel_id": channel_id}
                )["status"]
                if wt_status["type"] == "ExternalFundingRequired":
                    assert (
                        wt_status["content"]["key_purpose"]["type"] != "Tlc"
                    ), wt_status
                time.sleep(3)

            # Stage 2 (LSP-REFUND-02): Single ClusterClock jump past expiry E + mine
            # maturity; process A's Watchtower ExternalFundingRequired requests until
            # every commitment cell is settled to zero remainder.
            self._advance_clock_and_mine_maturity(ckb, commitment, expiry_ms)
            a_tx_hashes = []
            a_aux_used = False
            branch_purposes = []
            matured_descendants = set()
            last_status = None
            settle_deadline = scheduling_now() + 180
            while scheduling_now() < settle_deadline:
                chain, live_commit = self._walk_committed_chain(
                    ckb, commitment_outpoint
                )
                if live_commit is None:
                    break
                status = wallet_a.tenant_rpc(
                    "get_watchtower_signing_status", {"channel_id": channel_id}
                )["status"]
                last_status = status
                if status["type"] == "Backoff":
                    retry_after_ms = int(status["retry_after_ms"], 16)
                    if retry_after_ms >= self.cluster_clock.now_ms():
                        self.cluster_clock.advance_to_ms(retry_after_ms + 5_000)
                        ckb.generate_block()
                    time.sleep(3)
                    continue
                if status["type"] == "ExternalFundingRequired":
                    template = status["content"]["transaction"]
                    commit_input = template["inputs"][0]["previous_output"]
                    competing = pool_spend(ckb, commit_input)
                    if competing is not None:
                        self.Miner.miner_until_tx_committed(self.node, competing)
                        time.sleep(2)
                        continue
                    if (
                        ckb.get_live_cell(
                            commit_input["index"], commit_input["tx_hash"]
                        )["status"]
                        == "live"
                    ):
                        purpose = status["content"]["key_purpose"]["type"]
                        required_since = status.get("required_expiry_since")
                        if required_since is not None:
                            assert purpose == "Tlc", status
                            assert not a_aux_used, "alice_reserve already spent"
                            funded = fund_ckb_claim(
                                self,
                                template,
                                alice_reserve,
                                reserve_cap,
                                alice_lock,
                                alice_key,
                                fee=CLAIM_FEE,
                                input_since=required_since,
                            )
                            funding_input = alice_reserve
                        else:
                            funded = fund_self_funded_claim(
                                template, alice_lock, CLAIM_FEE
                            )
                            funding_input = None
                        try:
                            accepted = wallet_a.call(
                                "claim",
                                channel_id=channel_id,
                                request_id=status["request_id"],
                                transaction=funded,
                                destination=alice_lock,
                                funding_input=funding_input,
                                max_fee=MAX_WATCHTOWER_FEE,
                            )
                        except AssertionError:
                            if (
                                ckb.get_live_cell(
                                    commit_input["index"], commit_input["tx_hash"]
                                )["status"]
                                != "live"
                            ):
                                # T confirmed its own share concurrently; re-poll.
                                ckb.generate_block()
                                time.sleep(2)
                                continue
                            raise
                        assert accepted["status"]["type"] == "Applied", accepted
                        tx_hash = accepted["tx_hash"]
                        settlement_helper = ChannelSettlement(
                            ckb, COMMIT_LOCK_CODE_HASH
                        )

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
                            "Watchtower 广播租户退款/结算交易或 T 并发消费承诺",
                            _broadcast_or_competing,
                        )
                        if outcome == "mine_a":
                            self.Miner.miner_until_tx_committed(self.node, target_hash)
                            a_tx_hashes.append(target_hash)
                            branch_purposes.append(purpose)
                            if funding_input is not None:
                                a_aux_used = True
                            continue
                        if outcome == "competing_pool":
                            self.Miner.miner_until_tx_committed(self.node, target_hash)
                        time.sleep(2)
                        continue
                if (
                    live_commit != commitment_outpoint
                    and live_commit["tx_hash"] not in matured_descendants
                    and pool_spend(ckb, live_commit) is None
                ):
                    cell_tx = ckb.get_transaction(live_commit["tx_hash"])
                    cell_epoch = self._epoch(
                        ckb.get_block(cell_tx["tx_status"]["block_hash"])["header"]
                    )
                    if self._epoch(ckb.get_tip_header()) < cell_epoch + 1:
                        ckb.generate_epochs("0x1", 0)
                    matured_descendants.add(live_commit["tx_hash"])
                ckb.generate_block()
                time.sleep(2)

            chain, live_commit = self._walk_committed_chain(ckb, commitment_outpoint)
            assert live_commit is None, (
                f"commitment remained live: {live_commit} "
                f"chain_len={len(chain)} a_txs={a_tx_hashes} "
                f"purposes={branch_purposes} last_status={last_status}"
            )
            assert len(chain) in (2, 3), chain
            assert a_tx_hashes, "expected at least one A-signed settlement/refund tx"

            # Verify exact integer conservation across the entire settlement chain.
            funding_tx = ckb.get_transaction(funding["tx_hash"])["transaction"]
            c_fund = int(
                funding_tx["outputs"][int(funding["index"], 16)]["capacity"], 16
            )
            c0 = int(commitment_tx["outputs"][0]["capacity"], 16)
            f_close = c_fund - c0
            assert f_close >= 0

            total_extracted = 0
            total_fees = 0
            a_net_total = 0
            t_net_total = 0
            for spent_outpoint, tx in chain:
                in_cap = sum(
                    int(
                        ckb.get_transaction(item["previous_output"]["tx_hash"])[
                            "transaction"
                        ]["outputs"][int(item["previous_output"]["index"], 16)][
                            "capacity"
                        ],
                        16,
                    )
                    for item in tx["inputs"]
                )
                out_cap = sum(int(output["capacity"], 16) for output in tx["outputs"])
                fee = in_cap - out_cap
                assert fee > 0, (tx["hash"], fee)
                if tx["hash"] in a_tx_hashes:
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
                aux_in = in_cap - c_in
                non_commit_outs = [
                    output
                    for output in tx["outputs"]
                    if output["lock"]["code_hash"] != COMMIT_LOCK_CODE_HASH
                ]
                net_non_commit = (
                    sum(int(output["capacity"], 16) for output in non_commit_outs)
                    - aux_in
                )
                if tx["hash"] in a_tx_hashes:
                    assert all(o["lock"] == alice_lock for o in non_commit_outs), tx
                    aux_input_locks = [
                        ckb.get_transaction(item["previous_output"]["tx_hash"])[
                            "transaction"
                        ]["outputs"][int(item["previous_output"]["index"], 16)]["lock"]
                        for item in tx["inputs"][1:]
                    ]
                    assert all(lock == alice_lock for lock in aux_input_locks), (
                        tx["hash"],
                        aux_input_locks,
                    )
                    assert all(lock != operator_lock for lock in aux_input_locks), (
                        tx["hash"],
                        aux_input_locks,
                    )
                    a_net_total += net_non_commit
                else:
                    t_net_total += net_non_commit

            assert total_extracted == c0, (total_extracted, c0)
            assert a_net_total > 0 and t_net_total > 0, (a_net_total, t_net_total)
            assert a_net_total + t_net_total + total_fees + f_close == c_fund, (
                a_net_total,
                t_net_total,
                total_fees,
                f_close,
                c_fund,
            )
            self.logger.info(
                "LSP-REFUND-02 branch=%s chain_len=%d a_net=%d t_net=%d fees=%d",
                branch_purposes,
                len(chain),
                a_net_total,
                t_net_total,
                total_fees,
            )

            # Stage 3 (LSP-REFUND-03): Without further clock jumps, verify payment,
            # invoice, and both channels converge cleanly and remain stable.
            self.node.start_miner()

            def converged():
                pay = wallet_a.tenant_rpc("get_payment", {"payment_hash": payment_hash})
                assert (
                    pay["status"] != "Success" and pay.get("payment_preimage") is None
                )
                inv = rpc(
                    public_t.get_client().url,
                    "get_invoice",
                    [{"payment_hash": payment_hash}],
                    token=operator_token,
                )
                assert inv["status"] == "Received", inv
                if pay["status"] != "Failed":
                    return None
                ch_a = self._hosted_channel(wallet_a, channel_id)
                ch_t = next(
                    c
                    for c in rpc(
                        public_t.get_client().url,
                        "list_channels",
                        [{"include_closed": True}],
                        token=operator_token,
                    )["channels"]
                    if c["channel_id"] == channel_id
                )
                flags_a = ch_a["state"].get("state_flags", "")
                flags_t = ch_t["state"].get("state_flags", "")
                ready_a = (
                    ch_a["state"]["state_name"] == "Closed"
                    and "UNCOOPERATIVE_REMOTE" in flags_a
                    and "WAITING_ONCHAIN_SETTLEMENT" not in flags_a
                    and ch_a["shutdown_transaction_hash"] == commitment_hash
                )
                ready_t = (
                    ch_t["state"]["state_name"] == "Closed"
                    and "UNCOOPERATIVE_LOCAL" in flags_t
                    and "WAITING_ONCHAIN_SETTLEMENT" not in flags_t
                    and ch_t["shutdown_transaction_hash"] == commitment_hash
                )
                if ready_a and ready_t:
                    return pay, inv, ch_a, ch_t
                return None

            converge_deadline = scheduling_now() + 420
            converged_result = None
            while scheduling_now() < converge_deadline:
                converged_result = converged()
                if converged_result is not None:
                    break
                time.sleep(5)
            assert (
                converged_result is not None
            ), "420 秒内未完成退款后付款 Failed 与双方通道收敛"
            pay_final, inv_final, ch_a_final, ch_t_final = converged_result
            for ch in (ch_a_final, ch_t_final):
                for tlc in ch["pending_tlcs"]:
                    if tlc["payment_hash"] == payment_hash:
                        assert tlc["status"] not in (
                            {"Outbound": "Committed"},
                            {"Inbound": "Committed"},
                        ), tlc

            # Hold 10s post-convergence stability across >= 3 Watchtower scan cycles.
            stable_start = scheduling_now()
            while scheduling_now() - stable_start < 10:
                res = converged()
                assert res is not None
                chain_after, live_after = self._walk_committed_chain(
                    ckb, commitment_outpoint
                )
                assert live_after is None and len(chain_after) == len(chain)
                time.sleep(3)
