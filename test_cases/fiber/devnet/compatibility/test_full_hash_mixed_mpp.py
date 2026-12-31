"""H32V2-28..32: mixed V1/Legacy commitment versions in MPP and long paths.

Layout facts used throughout (SPEC-01/04): the negotiated commitment version only
changes the ON-CHAIN layout.

* V1     = 58-byte commitment lock args ending in ``0x01``, 97-byte settlement
           TLC entry, full 32-byte payment hash.
* Legacy = 57-byte args, 85-byte TLC entry, 20-byte payment-hash prefix.

Off-chain forwarding and MPP aggregation are version-agnostic: a payee can take
one part over a V1 channel and another over a Legacy channel, and a relay only
has to read the layout of the channel the TLC actually lives on. The topology is
derived from the framework's own node configuration and then verified on chain,
never assumed:

* head nodes   = ``FiberConfigPath.CURRENT_DEV``    -> announce the full-hash feature
* legacy nodes = ``FiberConfigPath.V091_DEV``       -> announce nothing -> Legacy
* the adversary = ``FiberConfigPath.ATTACK_FULL_HASH_DEV`` started with
  ``LEGACY_COUNTERPARTY_ENV`` -> announces nothing -> Legacy

    head <-> head            = V1
    old  <-> old             = Legacy
    head <-> old             = rejected for new opens
    old-old Legacy channels survive the in-place old-to-head upgrade

The negotiated version is not exposed by any RPC. It is proven after a force
close by the commitment lock args length (58 + ``0x01`` vs 57) and, for a settled
TLC, by parsing the settlement witness with the matching entry width
(97 vs 85 bytes).

MPP splitting: fiber has no "multi-part explicit route" RPC -- ``build_router``
returns exactly ONE path (``router_hops``) and ``send_payment_with_router`` sends
ONE part. Deterministic per-channel amount assignment is therefore NOT reachable.
These suites constrain the capacities so the only two/multi-path choices are the
intended channels, then read the split off the per-channel TLC observations. The
amount that landed on each channel is asserted from that observation, never
assumed; a router that does not produce the intended split fails loudly with the
observed per-channel state.

The H32V2-28/29 classes each start with three v0.9.1 nodes, preserve their
Legacy channels across an in-place upgrade, then open a V1 channel. Separate
classes give each test its own old-node topology. H32V2-30/31/32 likewise
start their Legacy hops before upgrading the ordinary v0.9.1 nodes, then
add V1 hops. Each case has a fresh class/port set. H32V2-30/31 start the
instrumented counterparty in Legacy mode on its own fresh store (its older
build does not migrate V091 channel data); only ordinary nodes are upgraded.
H32V2-32 uses ordinary binaries throughout.
"""

import hashlib
import socket
import subprocess
import time

import pytest

from framework.attack_fnn import LEGACY_COUNTERPARTY_ENV, requires_attack_fnn
from framework.basic_fiber import COMMIT_LOCK_CODE_HASH
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.helper.channel_settlement import (
    ChannelSettlement,
    unpack_channel_outpoint,
)
from framework.helper.settlement_witness import (
    SettlementWitness,
    assert_commitment_args,
    tlc_entry_size,
    witness_size,
)
from framework.onchain_tlc_query import onchain_tlc_query_enabled
from framework.test_fiber import FiberConfigPath
from framework.util import ckb_hash
from test_cases.fiber.devnet.migration._helpers import start_with_confirm
from test_cases.fiber.devnet.compatibility.contract_upgrade_support import (
    CKB,
    ROOT,
    FullHashChannelSupport,
    tlc_is_terminal,
)

WATCHTOWER_INTERVAL = 2
FINAL_EXPIRY_DELTA = 86_400_000
EXPIRY_MARGIN_MS = 4 * 3600 * 1000 * 2 // 3 + 60_000
# H32V2-28/29: one direct V1 channel that is too small for the whole invoice plus
# one Legacy 2-hop branch, so the router must split over exactly those channels.
MPP_AMOUNT = 1500 * CKB
MPP_DIRECT_CAPACITY = 600 * CKB
MPP_BRIDGE_CAPACITY = 1000 * CKB
# H32V2-31: three intended parts -- direct V1, adversary Legacy branch, honest
# Legacy branch -- each branch capped below the invoice amount.
MIXED_AMOUNT = 2500 * CKB
MIXED_DIRECT_CAPACITY = 600 * CKB
MIXED_BRANCH_CAPACITY = 1000 * CKB
# H32V2-30: three-hop route, every hop capped at the same value so the amount is
# carried end-to-end by the single explicit route. H32V2-32 复用同一常量。
LONG_PATH_AMOUNT = 1 * CKB
LONG_PATH_CAPACITY = 200 * CKB
# H32V2-32: “仍在进行中”的 TLC 状态名。付款一旦被链上证据推动，这些名字必须全部消失
# （无论走成功还是撤销路径），因此不能把某个具体终态名写死成成功路径的唯一证据。
COMMITTED_STATUSES = {"LocalAnnounced", "Committed", "RemoteRemoved"}


class _MixedVersionMppSupport(FullHashChannelSupport):
    """Shared helpers only; no test methods live here."""

    # ------------------------------------------------------------------ topology

    def _start_extra(self, attribute, version, env=None, balance=10000):
        """Start an extra node once per class; lifecycle stays class-level.

        ``generate_account`` / ``start_new_fiber`` are instance methods, so this
        must never be called from ``setup_class`` -- every caller is a test body
        or ``setUp``.
        """
        cls = self.__class__
        fiber = getattr(cls, attribute, None)
        if fiber is None:
            kwargs = {"fiber_version": version}
            if env is not None:
                kwargs["env"] = env
            fiber = self.start_new_fiber(self.generate_account(balance), **kwargs)
            setattr(cls, attribute, fiber)
        return fiber

    def _open_mixed_topology(self, payer, payee, legacy_bridge):
        """建立 CURRENT_DEV --V2--> v0.10.1 --Legacy--> v0.10.1 混合拓扑。

        legacy_bridge 与 payee 先在 v0.9.1 上建立唯一的 Legacy 边，再原地升级到正式
        v0.10.1（同时支持 V2 与存量 Legacy）；CURRENT_DEV 付款方 payer 本身不持有任何
        Legacy 通道，仅与两个 v0.10.1 节点新开两条 V2 边。
        """
        assert payer.fiber_config_enum is FiberConfigPath.CURRENT_DEV
        assert all(
            fiber.fiber_config_enum is FiberConfigPath.V091_DEV
            for fiber in (payee, legacy_bridge)
        )
        bridge_payee_id = self.open_channel(
            legacy_bridge, payee, MPP_BRIDGE_CAPACITY, 0
        )
        old_outpoint = self._channel(legacy_bridge, bridge_payee_id)["channel_outpoint"]
        assert old_outpoint, bridge_payee_id

        for fiber in (legacy_bridge, payee):
            fiber.stop()
        for fiber in (legacy_bridge, payee):
            fiber.fiber_config_enum = FiberConfigPath.V0101_DEV
            start_with_confirm(fiber, timeout=90)
            info = fiber.get_client().node_info()
            assert info["version"] == "0.10.1", info
            assert any("CHANNEL_V2" in f for f in info["features"]), info
        legacy_bridge.connect_peer(payee)
        for fiber, peer in ((legacy_bridge, payee), (payee, legacy_bridge)):
            self.wait_for_channel_state(
                fiber.get_client(),
                peer.get_pubkey(),
                "ChannelReady",
                channel_id=bridge_payee_id,
                timeout=180,
            )
            assert (
                self._channel(fiber, bridge_payee_id)["channel_outpoint"]
                == old_outpoint
            ), f"Legacy channel {bridge_payee_id} changed on {fiber.tmp_path}"

        direct_id = self.open_channel(payer, payee, MPP_DIRECT_CAPACITY, 0)
        payer_bridge_id = self.open_channel(
            payer, legacy_bridge, MPP_BRIDGE_CAPACITY, 0
        )
        outpoints = [
            self._channel(payer, direct_id)["channel_outpoint"],
            self._channel(payer, payer_bridge_id)["channel_outpoint"],
            old_outpoint,
        ]
        for fiber in (payer, payee, legacy_bridge):
            self._wait_graph_outpoints(fiber, outpoints)
        return direct_id, payer_bridge_id, bridge_payee_id

    @staticmethod
    def _assert_expiry_margin(tlcs):
        now_ms = int(time.time() * 1000)
        for tlc in tlcs:
            remaining_safe_ms = int(tlc["expiry"], 16) - now_ms - EXPIRY_MARGIN_MS
            assert remaining_safe_ms >= 600_000, (tlc, remaining_safe_ms)

    def _wait_graph_outpoints(self, fiber, outpoints, timeout=180):
        wanted = {outpoint for outpoint in outpoints if outpoint}
        assert len(wanted) == len(outpoints), outpoints
        deadline = time.monotonic() + timeout
        last = []
        seen = set()
        while time.monotonic() < deadline:
            last = fiber.get_client().graph_channels().get("channels") or []
            seen = {channel.get("channel_outpoint") for channel in last}
            if wanted <= seen:
                return
            time.sleep(1)
        self.fail(
            f"graph on {fiber.rpc_port} never advertised {sorted(wanted - seen)} "
            f"within {timeout}s; last graph_channels={last}"
        )

    # ------------------------------------------------------------------- reading

    def _channel(self, fiber, channel_id, include_closed=True):
        channels = fiber.get_client().list_channels({"include_closed": include_closed})[
            "channels"
        ]
        for channel in channels:
            if channel["channel_id"] == channel_id:
                return channel
        self.fail(
            f"channel {channel_id} not found on {fiber.tmp_path}; "
            f"known={[c['channel_id'] for c in channels]}"
        )

    @staticmethod
    def _funding_tx(channel):
        outpoint = channel.get("channel_outpoint")
        assert outpoint is not None, channel
        raw = bytes.fromhex(outpoint.removeprefix("0x"))
        assert len(raw) == 36, outpoint
        assert int.from_bytes(raw[32:], "little") == 0, outpoint
        return "0x" + raw[:32].hex()

    def _tlc_in(self, fiber, channel_id, payment_hash):
        return [
            tlc
            for tlc in (self._channel(fiber, channel_id).get("pending_tlcs") or [])
            if tlc.get("payment_hash") == payment_hash
        ]

    def _wait_until(self, predicate, description, timeout=180, interval=1):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(interval)
        self.fail(f"timed out waiting for {description}; last observed={last}")

    def _wait_inbound_parts(self, fiber, channel_ids, payment_hash, timeout=180):
        """One Committed inbound MPP part per channel; returns {channel_id: amount}."""

        def observed():
            parts = {}
            for channel_id in channel_ids:
                tlcs = self._tlc_in(fiber, channel_id, payment_hash)
                if len(tlcs) != 1:
                    return None
                if "Committed" not in tlcs[0]["status"].values():
                    return None
                parts[channel_id] = int(tlcs[0]["amount"], 16)
            return parts

        return self._wait_until(
            observed,
            f"one Committed MPP part per channel on {fiber.rpc_port} for {payment_hash}",
            timeout=timeout,
        )

    def _wait_outbound_parts(self, fiber, channel_ids, payment_hash, timeout=180):
        def observed():
            parts = {}
            for channel_id in channel_ids:
                tlcs = self._tlc_in(fiber, channel_id, payment_hash)
                if len(tlcs) != 1:
                    return None
                if "Committed" not in tlcs[0]["status"].values():
                    return None
                parts[channel_id] = int(tlcs[0]["amount"], 16)
            return parts

        return self._wait_until(
            observed,
            f"one Committed outbound MPP part per channel on {fiber.rpc_port} for {payment_hash}",
            timeout=timeout,
        )

    # ------------------------------------------------------------ chain plumbing

    def _force_close_commitment(self, fiber, channel_id):
        """Force close and return ``(funding_tx_hash, commitment_tx)``."""
        channel = self._channel(fiber, channel_id)
        funding_tx = self._funding_tx(channel)
        fiber.get_client().shutdown_channel({"channel_id": channel_id, "force": True})
        tx = self.wait_for_spend(funding_tx)
        self.wait_for_channel_state(
            fiber.get_client(),
            channel["pubkey"],
            "Closed",
            include_closed=True,
            channel_id=channel_id,
        )
        return funding_tx, tx

    def _assert_commitment_layout(self, commitment, version):
        lock = commitment["outputs"][0]["lock"]
        args = bytes.fromhex(lock["args"].removeprefix("0x"))
        assert_commitment_args(args, version)
        return args

    def _parse_settlement(self, transaction, version, pending):
        """Parse a settlement witness and pin the entry width for that version."""
        assert transaction.get("witnesses"), transaction
        witness = SettlementWitness.from_hex(
            transaction["witnesses"][0], version=version
        )
        assert (
            witness.to_hex() == transaction["witnesses"][0]
        ), f"{version} settlement witness did not round-trip"
        witness.assert_pending_tlcs(pending)
        raw = bytes.fromhex(transaction["witnesses"][0].removeprefix("0x"))
        expected = witness_size(version, len(witness.tlcs))
        assert len(raw) == expected, (
            f"{version} settlement witness is {len(raw)} bytes, expected {expected} "
            f"({tlc_entry_size(version)}-byte TLC entries): {witness.tlcs}"
        )
        return witness

    def _wait_spend(self, outpoint, label, timeout=180):
        """Return the committed transaction that spends ``outpoint``."""
        spent = self.ckb.get_transaction(outpoint["tx_hash"])["transaction"]
        lock = spent["outputs"][int(outpoint["index"], 16)]["lock"]
        search_key = {
            "script": lock,
            "script_type": "lock",
            "script_search_mode": "exact",
        }
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.ckb.get_raw_tx_pool()
            for view in ("pending", "proposed"):
                for tx_hash in list(last.get(view) or []):
                    result = self.ckb.get_transaction(tx_hash)
                    if result["tx_status"]["status"] not in ("pending", "proposed"):
                        continue
                    if any(
                        item["previous_output"] == outpoint
                        for item in result["transaction"]["inputs"]
                    ):
                        self.Miner.miner_until_tx_committed(self.node, tx_hash)
                        return self.ckb.get_transaction(tx_hash)["transaction"]
            for item in self.ckb.get_transactions(search_key, "asc", "0xff", None)[
                "objects"
            ]:
                if item["tx_hash"] == outpoint["tx_hash"]:
                    continue
                result = self.ckb.get_transaction(item["tx_hash"])
                if result["tx_status"]["status"] != "committed":
                    continue
                if any(
                    entry["previous_output"] == outpoint
                    for entry in result["transaction"]["inputs"]
                ):
                    return result["transaction"]
            time.sleep(0.5)
        self.fail(f"{label} {outpoint} was not spent within {timeout}s; pool={last}")

    def _mine_watchtower_rounds(self, rounds=4):
        interval = self.start_fiber_config["fiber_watchtower_check_interval_seconds"]
        deadline = time.monotonic() + interval * rounds + 2
        while time.monotonic() < deadline:
            pending = list(self.ckb.get_raw_tx_pool().get("pending") or [])
            if pending:
                self.Miner.miner_until_tx_committed(self.node, pending[0])
            else:
                self.Miner.miner_with_version(self.node, "0x0")
            time.sleep(1)

    def _chain_median_time(self):
        tip = self.ckb.get_tip_header()
        return int(self.ckb.get_block_median_time(tip["hash"]), 16)

    def _restart(self, fiber, peers):
        fiber.start(fnn_log_level=self.fnn_log_level)
        for peer in peers:
            fiber.connect_peer(peer)
        time.sleep(2)

    # ------------------------------------------------------- adversary plumbing

    def _craft_prefix_hash(self):
        """A 32-byte hash sharing only the first 20 bytes with sha256(preimage)."""
        preimage = self.generate_random_preimage()
        digest = hashlib.sha256(bytes.fromhex(preimage.removeprefix("0x"))).digest()
        bad_hash = "0x" + (digest[:20] + bytes(byte ^ 1 for byte in digest[20:])).hex()
        assert bad_hash != "0x" + digest.hex(), bad_hash
        return preimage, bad_hash

    def _inject_prefix_preimage(self, adversary, payment_hash, preimage):
        adversary.get_client().call(
            "create_preimage",
            [{"payment_hash": payment_hash, "preimage": preimage, "force": True}],
        )

    def _assert_exact_tlc_claim(
        self, spend, payment_hash, preimage, pending, expect_full_hash_match=False
    ):
        """核对一笔 Legacy 链上消费精确指向清单里的目标 TLC 并解锁它。

        ``expect_full_hash_match=False``（H32V2-30）：invoice hash 是坏 hash，原像摘要只匹配
        其 20 字节前缀、完整 32 字节不相等。
        ``expect_full_hash_match=True``（H32V2-32）：invoice hash 就是 sha256(preimage)，
        完整 32 字节相等 —— 两种输入共用同一套“精确身份”断言，差别只在最后一处 hash 比较。
        """
        assert spend.get("witnesses"), spend
        witness = SettlementWitness.from_hex(spend["witnesses"][0], version="legacy")
        assert (
            witness.to_hex() == spend["witnesses"][0]
        ), "legacy witness did not round-trip"
        witness.assert_pending_tlcs(pending)
        assert len(witness.unlocks) == 1, witness.unlocks
        unlock = witness.unlocks[0]
        assert 0 <= unlock.unlock_type < len(witness.tlcs), unlock
        claimed = witness.tlcs[unlock.unlock_type]
        assert unlock.preimage == bytes.fromhex(preimage.removeprefix("0x")), unlock
        digest = hashlib.sha256(bytes.fromhex(preimage.removeprefix("0x"))).digest()
        assert claimed.payment_hash == digest[:20], claimed
        invoice_hash = bytes.fromhex(payment_hash.removeprefix("0x"))
        if expect_full_hash_match:
            assert digest == invoice_hash, (
                "the full-hash control must claim with a preimage whose complete "
                f"32-byte digest equals the invoice hash: {digest.hex()} != {invoice_hash.hex()}"
            )
        else:
            assert digest != invoice_hash, (
                "the committed spend must use a preimage whose full hash differs from "
                "the invoice hash; only the 20-byte Legacy prefix matches"
            )
        return witness

    def _hold_mpp_invoice(self, payee, payment_hash, amount, algorithm, description):
        return payee.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": description,
                "payment_hash": payment_hash,
                "hash_algorithm": algorithm,
                "expiry": "0xe10",
                "final_expiry_delta": hex(FINAL_EXPIRY_DELTA),
                "allow_mpp": True,
            }
        )

    def _hold_single_invoice(self, payee, payment_hash, amount, algorithm, description):
        return payee.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": description,
                "payment_hash": payment_hash,
                "hash_algorithm": algorithm,
                "final_expiry_delta": hex(FINAL_EXPIRY_DELTA),
            }
        )


class _MixedVersionMppCase(_MixedVersionMppSupport):
    """Shared setup: CURRENT_DEV payer + v0.9.1->v0.10.1 bridge & payee."""

    fiber_version = FiberConfigPath.CURRENT_DEV

    ckb_rpc_port, ckb_p2p_port = 25814, 25815
    fiber1_rpc_port, fiber1_p2p_port = 25828, 25827
    fiber2_rpc_port, fiber2_p2p_port = 25829, 25830
    extra_fiber_rpc_port, extra_fiber_p2p_port = 25900, 26000
    start_fiber_config = {
        "fiber_watchtower_check_interval_seconds": WATCHTOWER_INTERVAL
    }

    @classmethod
    def setup_class(cls):
        for port in (
            cls.ckb_rpc_port,
            cls.ckb_p2p_port,
            cls.fiber1_rpc_port,
            cls.fiber1_p2p_port,
            cls.fiber2_rpc_port,
            cls.fiber2_p2p_port,
            cls.extra_fiber_rpc_port,
            cls.extra_fiber_p2p_port,
            cls.extra_fiber_rpc_port + 1,
            cls.extra_fiber_p2p_port + 1,
            cls.extra_fiber_rpc_port + 2,
            cls.extra_fiber_p2p_port + 2,
            cls.extra_fiber_rpc_port + 3,
            cls.extra_fiber_p2p_port + 3,
        ):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        assert "9a561b3" in subprocess.check_output(
            [ROOT / FiberConfigPath.V091_DEV.fiber_bin_path, "--version"], text=True
        )
        super().setup_class()
        cls.ckb = cls.node.getClient()

    def setUp(self):
        self._start_extra("legacy_bridge", FiberConfigPath.V091_DEV)
        self._start_extra("legacy_payee", FiberConfigPath.V091_DEV)


class TestMixedVersionMpp(_MixedVersionMppCase):
    """H32V2-28: CURRENT_DEV payer routes MPP across V2 and v0.10.1-hosted Legacy."""

    # TEST-MAP: H32V2-28
    def test_mixed_version_mpp_completes_offchain(self):
        """
        1. 建立混合拓扑：P(CURRENT_DEV)--V2-->R(v0.10.1) 与 P(CURRENT_DEV)--V2-->B(v0.10.1)--Legacy-->R(v0.10.1)。
        2. P 发送显式足量 final_expiry_delta 的两片 MPP 持单，验证收齐两片且结单前不公开原像。
        3. R 结单后验证 P Success 且原像正确、R Paid，两路逐方余额各按所属分片精确变动一次。
        4. 收尾分别强关直连与桥接末跳，核对链上承诺分别为 58 字节全哈希与 57 字节 Legacy 布局。
        """
        # 1. 拓扑：P(CURRENT_DEV) --V2(600 CKB)--> R(v0.10.1)；P --V2(1000 CKB)--> B(v0.10.1) --Legacy(1000 CKB)--> R。
        payer = self.fiber1
        payee = self.__class__.legacy_payee
        bridge = self.__class__.legacy_bridge
        direct_id, payer_bridge_id, bridge_payee_id = self._open_mixed_topology(
            payer, payee, bridge
        )

        # 2. 发送 1,500 CKB 两片持单，核对两片均 Committed、到期裕量充足且结单前无原像。
        preimage = self.generate_random_preimage()
        payment_hash = ckb_hash(preimage)
        invoice = self._hold_mpp_invoice(
            payee, payment_hash, MPP_AMOUNT, "ckb_hash", "H32V2-28 mixed-version MPP"
        )
        payee_before = {
            channel_id: int(self._channel(payee, channel_id)["local_balance"], 16)
            for channel_id in (direct_id, bridge_payee_id)
        }
        payer_before = {
            channel_id: int(self._channel(payer, channel_id)["local_balance"], 16)
            for channel_id in (direct_id, payer_bridge_id)
        }
        bridge_before = {
            channel_id: int(self._channel(bridge, channel_id)["local_balance"], 16)
            for channel_id in (payer_bridge_id, bridge_payee_id)
        }

        payment = payer.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "max_fee_rate": hex(10**15),
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert payment["payment_hash"] == payment_hash, payment
        self.wait_payment_state(payer, payment_hash, "Inflight", timeout=60)
        self.wait_invoice_state(payee, payment_hash, "Received", timeout=120)
        inbound = self._wait_inbound_parts(
            payee, (direct_id, bridge_payee_id), payment_hash, timeout=240
        )
        assert len(inbound) == 2, inbound
        assert all(amount > 0 for amount in inbound.values()), inbound
        assert sum(inbound.values()) == MPP_AMOUNT, inbound
        outbound = self._wait_outbound_parts(
            payer, (direct_id, payer_bridge_id), payment_hash, timeout=240
        )

        committed_tlcs = []
        for channel_id in (direct_id, bridge_payee_id):
            tlcs = self._tlc_in(payee, channel_id, payment_hash)
            assert len(tlcs) == 1 and "Committed" in tlcs[0]["status"].values(), tlcs
            committed_tlcs.append(tlcs[0])
        self._assert_expiry_margin(committed_tlcs)
        held = payer.get_client().get_payment({"payment_hash": payment_hash})
        assert held["status"] == "Inflight", held
        assert held["payment_preimage"] is None, held
        assert (
            payee.get_client().get_invoice({"payment_hash": payment_hash})["status"]
            == "Received"
        )

        # 3. 显式结单后核对 Success/Paid、原像一致以及两路四端精确余额变化。
        payee.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self.wait_payment_state(payer, payment_hash, "Success", timeout=360)
        result = payer.get_client().get_payment({"payment_hash": payment_hash})
        assert result["payment_preimage"] == preimage, result
        self.wait_invoice_state(payee, payment_hash, "Paid", timeout=360)

        def payee_balances_match():
            return all(
                int(self._channel(payee, channel_id)["local_balance"], 16)
                == payee_before[channel_id] + inbound[channel_id]
                and int(self._channel(payee, channel_id)["received_tlc_balance"], 16)
                == 0
                for channel_id in (direct_id, bridge_payee_id)
            )

        self._wait_until(
            payee_balances_match,
            "the payee balances to move by exactly each part",
            timeout=120,
        )
        self._wait_until(
            lambda: all(
                int(self._channel(payer, channel_id)["offered_tlc_balance"], 16) == 0
                for channel_id in (direct_id, payer_bridge_id)
            ),
            "the payer offered-TLC balances to clear",
            timeout=120,
        )
        assert outbound[direct_id] == inbound[direct_id], (outbound, inbound)
        assert outbound[payer_bridge_id] >= inbound[bridge_payee_id], (
            outbound,
            inbound,
        )
        assert (
            payer_before[direct_id]
            - int(self._channel(payer, direct_id)["local_balance"], 16)
            == outbound[direct_id]
        ), (payer_before, outbound)
        assert (
            payer_before[payer_bridge_id]
            - int(self._channel(payer, payer_bridge_id)["local_balance"], 16)
            == outbound[payer_bridge_id]
        ), (payer_before, outbound)
        assert (
            int(self._channel(bridge, payer_bridge_id)["local_balance"], 16)
            - bridge_before[payer_bridge_id]
            == outbound[payer_bridge_id]
        ), (bridge_before, outbound)
        assert (
            bridge_before[bridge_payee_id]
            - int(self._channel(bridge, bridge_payee_id)["local_balance"], 16)
            == inbound[bridge_payee_id]
        ), (bridge_before, inbound)

        # 4. 事后分别强关直连与桥接末跳，核对 58 字节全哈希与 57 字节 Legacy 布局。
        _, direct_commitment = self._force_close_commitment(payer, direct_id)
        self._assert_commitment_layout(direct_commitment, "v1")
        _, bridged_commitment = self._force_close_commitment(bridge, bridge_payee_id)
        self._assert_commitment_layout(bridged_commitment, "legacy")


class TestMixedVersionMppSinglePart(_MixedVersionMppCase):
    """H32V2-29: own mixed topology, independent of H32V2-28 close."""

    ckb_rpc_port, ckb_p2p_port = 26414, 26415
    fiber1_rpc_port, fiber1_p2p_port = 26428, 26427
    fiber2_rpc_port, fiber2_p2p_port = 26429, 26430
    extra_fiber_rpc_port, extra_fiber_p2p_port = 26500, 26600

    # TEST-MAP: H32V2-29
    def test_mixed_version_mpp_single_part_onsettled_does_not_complete(self):
        """
        1. 建立与 H32V2-28 相同的 CURRENT_DEV + v0.10.1 混合拓扑并锁入两片 MPP 持单，记录通道与链上基线。
        2. 隔离桥节点 B 后强关直连 V2 通道并由 R 凭原像领取，核对 58/97 字节全哈希消费与原像正确。
        3. 无条件等待 CURRENT_DEV 付款方识别链上原像进入 Success，同时核对 Legacy 桥接片仍在两端锁定未多付。
        4. 到期前重启 B 恢复桥接通道，核对第二片按原金额精确到账一次、发票 Paid、直连链上双端到账与桥路余额对账。
        5. 收尾强关 B–R 原 funding，验证 57 字节 Legacy 布局闭环。
        """
        # 1. 拓扑：P(CURRENT_DEV) --V2(600 CKB)--> R(v0.10.1)；P --V2(1000 CKB)--> B(v0.10.1) --Legacy(1000 CKB)--> R。
        payer = self.fiber1
        payee = self.__class__.legacy_payee
        bridge = self.__class__.legacy_bridge
        direct_id, payer_bridge_id, bridge_payee_id = self._open_mixed_topology(
            payer, payee, bridge
        )

        direct_funding = unpack_channel_outpoint(
            self._channel(payer, direct_id)["channel_outpoint"]
        )
        direct_before = [
            int(self._channel(payer, direct_id)["local_balance"], 16),
            int(self._channel(payee, direct_id)["local_balance"], 16),
        ]
        payer_before_bridge = int(
            self._channel(payer, payer_bridge_id)["local_balance"], 16
        )
        bridge_before_in = int(
            self._channel(bridge, payer_bridge_id)["local_balance"], 16
        )
        bridge_before_out = int(
            self._channel(bridge, bridge_payee_id)["local_balance"], 16
        )
        payee_before_bridge = int(
            self._channel(payee, bridge_payee_id)["local_balance"], 16
        )
        direct_locks = [
            self.get_account_script(payer.account_private),
            self.get_account_script(payee.account_private),
        ]
        wallets_before = [
            int(
                self.ckb.get_cells_capacity(
                    {
                        "script": lock,
                        "script_type": "lock",
                        "script_search_mode": "exact",
                    }
                )["capacity"],
                16,
            )
            for lock in direct_locks
        ]

        preimage = self.generate_random_preimage()
        payment_hash = ckb_hash(preimage)
        invoice = self._hold_mpp_invoice(
            payee,
            payment_hash,
            MPP_AMOUNT,
            "ckb_hash",
            "H32V2-29 mixed-version MPP hold",
        )
        payment = payer.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "max_fee_rate": hex(10**15),
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert payment["payment_hash"] == payment_hash, payment
        self.wait_payment_state(payer, payment_hash, "Inflight", timeout=60)
        self.wait_invoice_state(payee, payment_hash, "Received", timeout=120)
        inbound = self._wait_inbound_parts(
            payee, (direct_id, bridge_payee_id), payment_hash, timeout=240
        )
        outbound = self._wait_outbound_parts(
            payer, (direct_id, payer_bridge_id), payment_hash, timeout=240
        )
        assert len(inbound) == 2 and sum(inbound.values()) == MPP_AMOUNT, inbound
        assert outbound[direct_id] == inbound[direct_id], (outbound, inbound)
        assert outbound[payer_bridge_id] >= inbound[bridge_payee_id], (
            outbound,
            inbound,
        )
        committed_tlcs = [
            self._tlc_in(payee, direct_id, payment_hash)[0],
            self._tlc_in(payee, bridge_payee_id, payment_hash)[0],
        ]
        self._assert_expiry_margin(committed_tlcs)
        legacy_expiry = int(committed_tlcs[1]["expiry"], 16)

        held = payer.get_client().get_payment({"payment_hash": payment_hash})
        assert held["status"] == "Inflight", held
        assert held["payment_preimage"] is None, held

        # 2. 隔离桥节点 B，强关直连 V2 边，R 交原像链上领取直连分片并核对 58/97 字节全哈希消费。
        bridge.stop()
        bridge_restarted = False
        try:
            _, commitment = self._force_close_commitment(payee, direct_id)
            self._assert_commitment_layout(commitment, "v1")
            part_on_direct = inbound[direct_id]
            self.ckb.generate_epochs("0x1", wait_time=0)
            pre_settle = payer.get_client().get_payment({"payment_hash": payment_hash})
            assert (
                pre_settle["status"] == "Inflight"
                and pre_settle.get("payment_preimage") is None
            )

            payee.get_client().settle_invoice(
                {"payment_hash": payment_hash, "payment_preimage": preimage}
            )
            settlement = self.wait_for_spend(commitment["hash"])
            code_tx = self.current_contract_code_tx()
            assert {
                "out_point": {"tx_hash": code_tx, "index": "0x0"},
                "dep_type": "code",
            } in settlement["cell_deps"], settlement["cell_deps"]
            witness = self._parse_settlement(
                settlement, "v1", [(payment_hash, part_on_direct)]
            )
            assert witness.unlocks[0].preimage == bytes.fromhex(
                preimage.removeprefix("0x")
            ), witness.unlocks

            # 3. 无条件等 CURRENT_DEV 付款方识别有效原像进入 Success，同时确认 Legacy 片仍在两端锁定。
            self.wait_payment_state(payer, payment_hash, "Success", timeout=660)
            settled_payment = payer.get_client().get_payment(
                {"payment_hash": payment_hash}
            )
            assert settled_payment["payment_preimage"] == preimage, settled_payment

            payer_legacy = self._wait_until(
                lambda: self._tlc_in(payer, payer_bridge_id, payment_hash) or None,
                "Legacy 分片在付款端仍锁定",
                timeout=120,
            )
            assert not tlc_is_terminal(payer_legacy[0]), payer_legacy
            assert (
                int(self._channel(payer, payer_bridge_id)["offered_tlc_balance"], 16)
                == outbound[payer_bridge_id]
            )
            payee_legacy = self._wait_until(
                lambda: self._tlc_in(payee, bridge_payee_id, payment_hash) or None,
                "Legacy 分片在收款端仍锁定",
                timeout=120,
            )
            assert not tlc_is_terminal(payee_legacy[0]), payee_legacy
            assert (
                int(self._channel(payee, bridge_payee_id)["received_tlc_balance"], 16)
                == inbound[bridge_payee_id]
            )
            assert int(time.time() * 1000) < legacy_expiry

            # 4. 到期前恢复桥节点 B，核对第二片精确到账一次、发票 Paid，并做直连链上与桥路双口径对账。
            self._restart(bridge, [payer, payee])
            bridge_restarted = True
        finally:
            if not bridge_restarted:
                self._restart(bridge, [payer, payee])

        self.wait_invoice_state(payee, payment_hash, "Paid", timeout=240)
        self._wait_until(
            lambda: int(self._channel(payee, bridge_payee_id)["local_balance"], 16)
            == payee_before_bridge + inbound[bridge_payee_id]
            and int(self._channel(payee, bridge_payee_id)["received_tlc_balance"], 16)
            == 0
            and int(self._channel(payer, payer_bridge_id)["offered_tlc_balance"], 16)
            == 0
            and int(self._channel(bridge, payer_bridge_id)["received_tlc_balance"], 16)
            == 0
            and int(self._channel(bridge, bridge_payee_id)["offered_tlc_balance"], 16)
            == 0,
            "恢复桥节点后第二片精确结算并清零在途",
            timeout=240,
        )
        assert (
            payer_before_bridge
            - int(self._channel(payer, payer_bridge_id)["local_balance"], 16)
            == outbound[payer_bridge_id]
        )
        assert (
            int(self._channel(bridge, payer_bridge_id)["local_balance"], 16)
            - bridge_before_in
            == outbound[payer_bridge_id]
        )
        assert (
            bridge_before_out
            - int(self._channel(bridge, bridge_payee_id)["local_balance"], 16)
            == inbound[bridge_payee_id]
        )

        # 直连 P–R 链上完整结算核对（含实际链费与双方本金/预留）。
        tracker = ChannelSettlement(self.ckb, COMMIT_LOCK_CODE_HASH)
        direct_chain = tracker.track_commitment(direct_funding, direct_locks)
        tracker.wait_commitments_spent([direct_chain], timeout=240)
        direct_fees = tracker.settlement_fees_by_owner(direct_chain)
        direct_principals = [bal + DEFAULT_MIN_DEPOSIT_CKB for bal in direct_before]
        assert sum(direct_principals) == direct_chain["funding"]
        expected_direct_net = [
            direct_principals[0] - part_on_direct - direct_fees[0],
            direct_principals[1] + part_on_direct - direct_fees[1],
        ]
        assert direct_chain["net"] == expected_direct_net, (
            direct_chain["net"],
            expected_direct_net,
            direct_fees,
        )
        self._wait_until(
            lambda: [
                int(
                    self.ckb.get_cells_capacity(
                        {
                            "script": lock,
                            "script_type": "lock",
                            "script_search_mode": "exact",
                        }
                    )["capacity"],
                    16,
                )
                for lock in direct_locks
            ]
            == [w + n for w, n in zip(wallets_before, expected_direct_net)],
            "直连 V2 强关双端链上钱包净增与账本一致",
            timeout=180,
        )

        # 5. 收尾强关 B–R 原 funding，验证 57 字节 Legacy 布局闭环。
        _, bridged_commitment = self._force_close_commitment(bridge, bridge_payee_id)
        self._assert_commitment_layout(bridged_commitment, "legacy")


class _MixedVersionAdversarialSupport(_MixedVersionMppSupport):
    """Fresh per-case environments for retained Legacy channels and new V1 hops."""

    ckb_rpc_port, ckb_p2p_port = 26114, 26115
    fiber1_rpc_port, fiber1_p2p_port = 26128, 26127
    fiber2_rpc_port, fiber2_p2p_port = 26129, 26130
    extra_fiber_rpc_port, extra_fiber_p2p_port = 26200, 26300
    start_fiber_config = {
        "fiber_watchtower_check_interval_seconds": WATCHTOWER_INTERVAL
    }

    @classmethod
    def setup_class(cls):
        for port in (
            cls.ckb_rpc_port,
            cls.ckb_p2p_port,
            cls.fiber1_rpc_port,
            cls.fiber1_p2p_port,
            cls.fiber2_rpc_port,
            cls.fiber2_p2p_port,
            cls.extra_fiber_rpc_port,
            cls.extra_fiber_p2p_port,
            cls.extra_fiber_rpc_port + 1,
            cls.extra_fiber_p2p_port + 1,
            cls.extra_fiber_rpc_port + 2,
            cls.extra_fiber_p2p_port + 2,
            cls.extra_fiber_rpc_port + 3,
            cls.extra_fiber_p2p_port + 3,
        ):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        assert "9a561b3" in subprocess.check_output(
            [ROOT / FiberConfigPath.V091_DEV.fiber_bin_path, "--version"], text=True
        )
        super().setup_class()
        cls.ckb = cls.node.getClient()

    def _upgrade_legacy_channels(self, channels, upgrades):
        """Upgrade old-node stores without replacing their negotiated channels.

        ``channels`` contains (sender, receiver, channel_id) triples. Ordinary
        endpoints start on V091_DEV; the instrumented Legacy peer, if any,
        already runs its final binary on a fresh store and is not migrated.
        ``upgrades`` selects only the ordinary nodes that move to CURRENT_DEV.
        """
        assert all(
            fiber.fiber_config_enum is FiberConfigPath.V091_DEV for fiber, _ in upgrades
        )
        outpoints = {
            channel_id: self._channel(sender, channel_id)["channel_outpoint"]
            for sender, _, channel_id in channels
        }
        assert all(outpoints.values()), outpoints
        for fiber, _ in upgrades:
            fiber.stop()
        for fiber, version in upgrades:
            fiber.fiber_config_enum = version
            start_with_confirm(fiber, timeout=90)
        for sender, receiver, _ in channels:
            sender.connect_peer(receiver)
        for sender, receiver, channel_id in channels:
            for fiber, peer in ((sender, receiver), (receiver, sender)):
                self.wait_for_channel_state(
                    fiber.get_client(),
                    peer.get_pubkey(),
                    "ChannelReady",
                    channel_id=channel_id,
                    timeout=180,
                )
                assert self._channel(fiber, channel_id)["channel_outpoint"] == (
                    outpoints[channel_id]
                ), f"Legacy channel {channel_id} changed on {fiber.tmp_path}"

    def _open_mixed_long_path(
        self, payer, relay1, relay2, payee, target_version=FiberConfigPath.CURRENT_DEV
    ):
        # Both downstream peers lack the full-hash announcement at channel open.
        # Keep the instrumented peer on its own store; only migrate V091 nodes.
        hop3 = self.open_channel(relay2, payee, LONG_PATH_CAPACITY, 0)
        upgrades = [(relay2, target_version)]
        if payee.fiber_config_enum is FiberConfigPath.V091_DEV:
            upgrades.append((payee, target_version))
        self._upgrade_legacy_channels([(relay2, payee, hop3)], upgrades)
        hop1 = self.open_channel(payer, relay1, LONG_PATH_CAPACITY, 0)
        hop2 = self.open_channel(relay1, relay2, LONG_PATH_CAPACITY, 0)
        return hop1, hop2, hop3

    # ------------------------------------------------------------- H32V2-30 helpers

    def _sha256_hex(self, preimage):
        """完整 32 字节 hash：与 _craft_prefix_hash 的坏 hash 相对照，用于 H32V2-32。"""
        return (
            "0x"
            + hashlib.sha256(bytes.fromhex(preimage.removeprefix("0x"))).hexdigest()
        )

    def _chain_ckb(self, fiber):
        """某节点账户在链上的 CKB 总量。

        通道强关并链上结算后，钱是**链上到账**到收款人锁脚本，而不是留在通道的
        local_balance 里；因此核对“对端按该笔金额到账”必须看链上 capacity。
        """
        return int(
            self.ckb.get_cells_capacity(
                {
                    "script": self.get_account_script(fiber.account_private),
                    "script_type": "lock",
                    "script_search_mode": "exact",
                }
            )["capacity"],
            16,
        )

    def _send_explicit_route(self, payer, hops, invoice, amount, mine_first=False):
        """Explicit route disables retries; an on-chain loss is not a refund.

        ``mine_first=True`` 在发款前先挖一个块：H32V2-32 随后要停掉自动矿工并注入真实原像，
        先挖块保证“发款已提交”与后续操作之间没有待确认交易竞争。H32V2-30 沿用默认行为。
        """
        if mine_first:
            self.Miner.miner_with_version(self.node, "0x0")
        route = None
        last_error = None
        for _ in range(90):
            try:
                route = payer.get_client().build_router(
                    {
                        "amount": hex(amount),
                        "hops_info": hops,
                        "final_tlc_expiry_delta": hex(FINAL_EXPIRY_DELTA),
                    }
                )
                break
            except Exception as err:  # gossip for the exact outpoint may lag
                last_error = err
                time.sleep(1)
        assert route is not None, f"explicit route not available: {last_error}"
        return payer.get_client().send_payment_with_router(
            {
                "router": route["router_hops"],
                "invoice": invoice["invoice_address"],
            }
        )

    def _wait_tlc_committed(self, fiber, channel_id, payment_hash, timeout=150):
        def committed():
            tlcs = self._tlc_in(fiber, channel_id, payment_hash)
            if len(tlcs) == 1 and "Committed" in tlcs[0]["status"].values():
                return tlcs[0]
            return None

        return self._wait_until(
            committed,
            f"TLC {payment_hash} to be Committed in {channel_id} on {fiber.tmp_path}",
            timeout=timeout,
            interval=0.5,
        )


class TestMixedVersionMppAdversarial(_MixedVersionAdversarialSupport):
    """H32V2-30: one isolated three-hop path with a prefix-only Legacy claim."""

    # ------------------------------------------------------------------ H32V2-30

    # TEST-MAP: H32V2-30
    # H32V2-30 评审行（reviews/full-payment-hash-settlement-v2.md）：
    #   场景：至少三跳链路混用 V1/Legacy（上游 V1→下游 Legacy 及反向）；付款未到期且发起端
    #         无重试机会，下游 Legacy 对端以仅前缀有效原像完成该跳精确 TLC 的已确认消费。
    #   预期：中继按下游通道版本识别精确身份，在到期前跨版本向上游传播失败；各跳通道保持可用、
    #         余额不被错误扣减；发起端最终 Failed 且不获得成功原像。
    #   防止：跨版本长链路中继悬挂或把错误原像当成功传播。
    # 拓扑：payer --V1--> relay1 --V1--> relay2 --Legacy--> adversary（对抗节点以 LEGACY_COUNTERPARTY_ENV 启动；
    #   relay2 先用 V091_DEV 建 Legacy 通道，再原地升级，保留该通道），即上游 V1、下游 Legacy。
    #   显式单路由（_send_explicit_route）= 无重试机会。
    # 证明点与断言的对应关系：
    #   证明点 1（混合版本三跳拓扑）：三条通道都建好且在图里可见；路由按 payer 命名的 hop 列表
    #     逐跳指定 outpoint，因此链路确实跨 V1 与 Legacy 两版。
    #   证明点 2（付款在途且失败前提成立）：发票 Received、付款 Inflight，六条 TLC 记录
    #     （三跳 × 两端）全部 Committed，并记下六者中最早的 expiry 作为“非超时”判据。
    #   证明点 3（下游证据是精确前缀消费）：对端强关下游通道，承诺 args 为 57 字节 Legacy；
    #     链上消费的 witness 只含该笔 TLC 且解锁它，同时断言原像摘要与 invoice hash 不等、
    #     仅 20 字节前缀相同 —— 失败必须来自这条精确证据而非超时或误判。
    #   证明点 4（跨版本失败向上游传播）：上游两跳各自的 Outbound/Inbound TLC 都到
    #     RemoveAckConfirmed，且下游 Legacy 片终态，付款最终 Failed。
    #   证明点 5（失败不来自超时）：付款失败时本地时间与链上 median time 都早于六条 TLC 的
    #     最早 expiry —— 是消费证据驱动，不是任何一跳的超时。
    #   证明点 6（不把错误原像当成功、不向中继转嫁损失）：付款没有 payment_preimage；传播过程中
    #     上游通道始终保持 ChannelReady 且无 shutdown_transaction_hash，四条上游视图的
    #     local/remote 余额与发起前逐字段相同（诚实中继不为下游链上损失扣上游的钱）。
    # 未覆盖/观测限制（与既有 TEST-EVIDENCE 一致）：“中继不缓存或转发错误原像”只能由
    #   Failed + payment_preimage 为空 + RemoveAckConfirmed 推断，中继持久化的原像库没有 RPC 可读；
    #   未覆盖 xUDT、超过三跳、启用重试的路由（本行前提已排除重试）。
    @requires_attack_fnn
    @pytest.mark.skip(
        reason=(
            "Fiber v0.11.0 removed the V1 57-byte legacy channel runtime and refuses "
            "unclosed V1 channels and v0.9.1 feature negotiation; V2 attack cases "
            "remain active"
        )
    )
    def test_mixed_version_long_path_fails_upstream(self):
        payer, relay1 = self.fiber1, self.fiber2
        relay2 = self._start_extra("relay2_30", FiberConfigPath.V091_DEV)
        # 证明点 1：旧版 relay2 与 Legacy 模式的对抗节点先建通道，再只升级 relay2。
        adversary = self._start_extra(
            "adversary_30",
            FiberConfigPath.ATTACK_FULL_HASH_DEV,
            env=LEGACY_COUNTERPARTY_ENV,
        )

        # Route: payer --V1--> relay1 --V1--> relay2 --Legacy--> adversary.
        # 证明点 1：升级后才建立上游两条 V1 通道；最后一跳保留旧 Legacy 布局。
        hop1, hop2, hop3 = self._open_mixed_long_path(payer, relay1, relay2, adversary)
        outpoints = [
            self._channel(payer, hop1)["channel_outpoint"],
            self._channel(relay1, hop2)["channel_outpoint"],
            self._channel(relay2, hop3)["channel_outpoint"],
        ]
        # 证明点 1：四个节点的图都同步到这些 outpoint 后才发款，避免把“gossip 未同步”当成失败。
        for fiber in (payer, relay1, relay2, adversary):
            self._wait_graph_outpoints(fiber, outpoints)

        # 证明点 6 的基线：上游四条 (通道, 方向) 视图的 local/remote 余额。
        upstream_views = [
            (payer, hop1, "Outbound"),
            (relay1, hop1, "Inbound"),
            (relay1, hop2, "Outbound"),
            (relay2, hop2, "Inbound"),
        ]
        upstream_before = {
            index: (
                int(self._channel(fiber, channel_id)["local_balance"], 16),
                int(self._channel(fiber, channel_id)["remote_balance"], 16),
            )
            for index, (fiber, channel_id, _) in enumerate(upstream_views)
        }

        # 证明点 3 的素材：invoice hash 只与 preimage 摘要共享 20 字节前缀（完整 hash 不同）。
        preimage, bad_hash = self._craft_prefix_hash()
        invoice = self._hold_single_invoice(
            adversary,
            bad_hash,
            LONG_PATH_AMOUNT,
            "sha256",
            "H32V2-30 mixed-version long path prefix-only claim",
        )
        hops = [
            {
                "pubkey": relay1.get_pubkey(),
                "channel_outpoint": self._channel(payer, hop1)["channel_outpoint"],
            },
            {
                "pubkey": relay2.get_pubkey(),
                "channel_outpoint": self._channel(relay1, hop2)["channel_outpoint"],
            },
            {
                "pubkey": adversary.get_pubkey(),
                "channel_outpoint": self._channel(relay2, hop3)["channel_outpoint"],
            },
        ]
        # 证明点 1/2：显式单路由（无重试）发出付款，付款哈希即那个仅前缀匹配的 hash。
        payment = self._send_explicit_route(payer, hops, invoice, LONG_PATH_AMOUNT)
        assert payment["payment_hash"] == bad_hash, payment
        self.wait_invoice_state(adversary, bad_hash, "Received", timeout=120)
        self.wait_payment_state(payer, bad_hash, "Inflight", timeout=60)

        # 证明点 2：三跳 × 两端的六条 TLC 记录都已 Committed，付款确实在途。
        committed = [
            self._wait_tlc_committed(payer, hop1, bad_hash, timeout=180),
            self._wait_tlc_committed(relay1, hop1, bad_hash, timeout=180),
            self._wait_tlc_committed(relay1, hop2, bad_hash, timeout=180),
            self._wait_tlc_committed(relay2, hop2, bad_hash, timeout=180),
            self._wait_tlc_committed(relay2, hop3, bad_hash, timeout=180),
            self._wait_tlc_committed(adversary, hop3, bad_hash, timeout=180),
        ]
        # 证明点 5 的判据：六条 TLC 中最早的到期时间。
        earliest_expiry = min(int(tlc["expiry"], 16) for tlc in committed)

        # The adversary force-closes the downstream Legacy channel and claims the
        # exact TLC with a preimage that only matches its 20-byte prefix.
        # 证明点 3：下游强关是 Legacy 布局（57 字节），消费确认前发起端不得提前改变终态。
        _, commitment = self._force_close_commitment(adversary, hop3)
        self._assert_commitment_layout(commitment, "legacy")
        self.ckb.generate_epochs("0x1", wait_time=0)
        assert (
            payer.get_client().get_payment({"payment_hash": bad_hash})["status"]
            == "Inflight"
        ), "the payer must stay Inflight until the downstream claim confirms"
        self._inject_prefix_preimage(adversary, bad_hash, preimage)
        spend = self._wait_spend(
            {"tx_hash": commitment["hash"], "index": "0x0"}, "Legacy commitment cell"
        )
        # 证明点 3：链上证据精确指向该笔 TLC 且只解锁它；原像摘要 != invoice hash、仅前缀相同。
        self._assert_exact_tlc_claim(
            spend, bad_hash, preimage, [(bad_hash, LONG_PATH_AMOUNT)]
        )

        # The failure must travel back across both honest hops before the earliest
        # recorded expiry while the upstream channels stay live and uncharged.
        # 证明点 4：在有界窗口内等待失败跨两跳向上游传播（下游终态 + 上游全部 RemoveAckConfirmed
        # + 发起端 Failed），期间反复确认上游通道仍可用。
        deadline = time.monotonic() + 660
        payer_payment = None
        while True:
            downstream_terminal = all(
                tlc_is_terminal(tlc) for tlc in self._tlc_in(relay2, hop3, bad_hash)
            )
            payer_payment = payer.get_client().get_payment({"payment_hash": bad_hash})
            # nervosnetwork/fiber#1893 之后，已本地应用移除的 TLC 会从 pending_tlcs 中省略；
            # 同时兼容旧节点保留 RemoveAckConfirmed 的情况。
            resolved = all(
                int(self._channel(fiber, channel_id)["offered_tlc_balance"], 16) == 0
                and int(self._channel(fiber, channel_id)["received_tlc_balance"], 16)
                == 0
                and all(
                    tlc["status"] == {direction: "RemoveAckConfirmed"}
                    for tlc in self._tlc_in(fiber, channel_id, bad_hash)
                )
                for fiber, channel_id, direction in upstream_views
            )
            # 证明点 6：传播过程中上游通道必须保持 ChannelReady 且没有进入强关。
            for fiber, channel_id, _ in upstream_views:
                channel = self._channel(fiber, channel_id)
                assert channel["state"]["state_name"] == "ChannelReady", (
                    "an upstream channel left ChannelReady during failure "
                    f"propagation: {channel}; payment={payer_payment}"
                )
                assert channel.get("shutdown_transaction_hash") is None, channel
            if downstream_terminal and resolved and payer_payment["status"] == "Failed":
                break
            # 下游终态、上游 RemoveAckConfirmed 与发起端 Failed 都要等节点自己的链上扫描收尾，
            # 属上链触发查询；开关关时不做这个轮询，只保留下面一次的存活核对与"非成功"判据。
            if not onchain_tlc_query_enabled():
                break
            assert time.monotonic() < deadline, (
                "upstream failure propagation incomplete: "
                f"downstream_terminal={downstream_terminal}, resolved={resolved}, "
                f"payment={payer_payment}"
            )
            self._mine_watchtower_rounds(1)

        # 证明点 6：失败不携带成功原像 —— 错误原像没有被当作成功向上游传播。
        if onchain_tlc_query_enabled():
            assert payer_payment["status"] == "Failed", payer_payment
        else:
            assert payer_payment["status"] != "Success", payer_payment
        assert payer_payment.get("payment_preimage") is None, payer_payment
        # The failure came from the confirmed claim, not from the normal expiry
        # path of any hop.
        # 证明点 5：本地时间与链上 median time 都在最早 expiry 之前，排除超时路径。
        assert (
            int(time.time() * 1000) < earliest_expiry
        ), f"failure propagated after the earliest recorded TLC expiry {earliest_expiry}"
        assert (
            self._chain_median_time() < earliest_expiry
        ), f"chain median time is already past the earliest expiry {earliest_expiry}"
        # 证明点 6：上游四条视图的余额与发起前逐字段相同 —— 诚实中继不为下游链上损失扣上游通道。
        for index, (fiber, channel_id, _) in enumerate(upstream_views):
            channel = self._channel(fiber, channel_id)
            assert (
                int(channel["local_balance"], 16),
                int(channel["remote_balance"], 16),
            ) == upstream_before[index], (
                "the honest relay must not charge an upstream channel for a "
                f"downstream on-chain loss: {channel}"
            )

    # TEST-EVIDENCE-BEGIN H32V2-30
    # covered: explicit three-hop route payer --V1--> relay1 --V1--> relay2
    #   --Legacy--> adversary, so the upstream hop is V1 while the last hop is
    #   Legacy. The adversary (ATTACK_FULL_HASH_DEV + LEGACY_COUNTERPARTY_ENV)
    #   force-closed the downstream channel (57-byte Legacy commitment args) and
    #   its watchtower confirmed a spend whose witness carries the full preimage
    #   but whose on-chain 20-byte hash only matches the invoice hash prefix. Both
    #   upstream TLC pairs reached RemoveAckConfirmed, the payer payment ended
    #   Failed with no preimage, the upstream channels stayed ChannelReady with no
    #   shutdown_transaction_hash, and their recorded local/remote balances were
    #   unchanged. The failure timestamp and the chain median time are both before
    #   the earliest of the six recorded TLC expiries.
    # partial: "does not cache or forward the wrong preimage as success" is
    #   inferred from Failed + payment_preimage null + RemoveAckConfirmed; the
    #   relays' persisted preimage store is not readable over RPC.
    # not covered: UDT (xUDT); more than three hops; retry-enabled routes (the row
    #   excludes retries, so an explicit single route is used).
    # TEST-EVIDENCE-END H32V2-30


class TestMixedVersionMppReconciliation(_MixedVersionAdversarialSupport):
    """H32V2-31: fresh old-node stores for the two retained Legacy branches."""

    fiber_version = FiberConfigPath.V091_DEV
    ckb_rpc_port, ckb_p2p_port = 26714, 26715
    fiber1_rpc_port, fiber1_p2p_port = 26728, 26727
    fiber2_rpc_port, fiber2_p2p_port = 26729, 26730
    extra_fiber_rpc_port, extra_fiber_p2p_port = 26800, 26900

    # ------------------------------------------------------------------ H32V2-31

    # TEST-MAP: H32V2-31
    @requires_attack_fnn
    @pytest.mark.skip(
        reason=(
            "Fiber v0.11.0 removed the V1 57-byte legacy channel runtime and refuses "
            "unclosed V1 channels and v0.9.1 feature negotiation; V2 attack cases "
            "remain active"
        )
    )
    def test_mixed_version_parts_reconcile_by_own_version(self):
        payer, payee = self.fiber1, self.fiber2
        adversary = self._start_extra(
            "adversary_31",
            FiberConfigPath.ATTACK_FULL_HASH_DEV,
            env=LEGACY_COUNTERPARTY_ENV,
        )
        bridge = self._start_extra("legacy_bridge_31", FiberConfigPath.V091_DEV)

        # Ordinary peers start on V091 and the instrumented peer announces no
        # full-hash feature. Build both Legacy branches before ordinary upgrades;
        # each branch remains smaller than the invoice.
        adversary_up_id = self.open_channel(payer, adversary, MIXED_BRANCH_CAPACITY, 0)
        adversary_down_id = self.open_channel(
            adversary, payee, MIXED_BRANCH_CAPACITY, 0
        )
        bridge_up_id = self.open_channel(payer, bridge, MIXED_BRANCH_CAPACITY, 0)
        bridge_down_id = self.open_channel(bridge, payee, MIXED_BRANCH_CAPACITY, 0)
        self._upgrade_legacy_channels(
            [
                (payer, adversary, adversary_up_id),
                (adversary, payee, adversary_down_id),
                (payer, bridge, bridge_up_id),
                (bridge, payee, bridge_down_id),
            ],
            [
                (payer, FiberConfigPath.CURRENT_DEV),
                (payee, FiberConfigPath.CURRENT_DEV),
                (bridge, FiberConfigPath.CURRENT_DEV),
            ],
        )
        # Only this new direct channel negotiates V1; the four old hops retain
        # their IDs/outpoints and Legacy versions despite the runtime upgrades.
        direct_id = self.open_channel(payer, payee, MIXED_DIRECT_CAPACITY, 0)
        # The payer's router needs every branch channel, including the two
        # downstream hops it does not own, before it can split the invoice.
        outpoints = [
            self._channel(payer, direct_id)["channel_outpoint"],
            self._channel(payer, adversary_up_id)["channel_outpoint"],
            self._channel(adversary, adversary_down_id)["channel_outpoint"],
            self._channel(payer, bridge_up_id)["channel_outpoint"],
            self._channel(bridge, bridge_down_id)["channel_outpoint"],
        ]
        for fiber in (payer, payee, adversary, bridge):
            self._wait_graph_outpoints(fiber, outpoints)

        preimage, bad_hash = self._craft_prefix_hash()
        invoice = self._hold_mpp_invoice(
            payee, bad_hash, MIXED_AMOUNT, "sha256", "H32V2-31 mixed-version per-part"
        )
        payment = payer.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(3),
                "max_fee_rate": hex(10**15),
            }
        )
        assert payment["payment_hash"] == bad_hash, payment
        self.wait_payment_state(payer, bad_hash, "Inflight", timeout=60)
        self.wait_invoice_state(payee, bad_hash, "Received", timeout=120)
        inbound = self._wait_inbound_parts(
            payee,
            (direct_id, adversary_down_id, bridge_down_id),
            bad_hash,
            timeout=300,
        )
        assert len(inbound) == 3, (
            "the router did not split the invoice over the three intended channels; "
            f"observed inbound parts={inbound}"
        )
        assert all(amount > 0 for amount in inbound.values()), inbound
        assert sum(inbound.values()) == MIXED_AMOUNT, inbound
        outbound = self._wait_outbound_parts(
            payer, (direct_id, adversary_up_id, bridge_up_id), bad_hash, timeout=300
        )

        # The malicious Legacy branch consumes its part with a prefix-only bad
        # preimage; that part must be judged by the Legacy 20-byte rule.
        _, adversary_commitment = self._force_close_commitment(
            adversary, adversary_up_id
        )
        self._assert_commitment_layout(adversary_commitment, "legacy")
        self.ckb.generate_epochs("0x1", wait_time=0)
        assert (
            payer.get_client().get_payment({"payment_hash": bad_hash})[
                "payment_preimage"
            ]
            is None
        ), "no usable preimage may exist before the on-chain claim"
        self._inject_prefix_preimage(adversary, bad_hash, preimage)
        legacy_spend = self._wait_spend(
            {"tx_hash": adversary_commitment["hash"], "index": "0x0"},
            "Legacy commitment cell",
        )
        self._assert_exact_tlc_claim(
            legacy_spend, bad_hash, preimage, [(bad_hash, outbound[adversary_up_id])]
        )

        # The Legacy part is terminal on the payer side and no usable preimage is
        # recorded; the bad prefix evidence must not touch the other parts.
        self._wait_until(
            lambda: (
                self._tlc_in(payer, adversary_up_id, bad_hash)
                and all(
                    tlc_is_terminal(tlc)
                    for tlc in self._tlc_in(payer, adversary_up_id, bad_hash)
                )
            ),
            "the Legacy part to become terminal on the payer",
            timeout=350,
        )
        observed = payer.get_client().get_payment({"payment_hash": bad_hash})
        assert observed["payment_preimage"] is None, observed
        for channel_id in (direct_id, bridge_up_id):
            tlcs = self._tlc_in(payer, channel_id, bad_hash)
            assert tlcs and not any(
                tlc_is_terminal(tlc) for tlc in tlcs
            ), f"channel {channel_id} was resolved by another part's evidence: {tlcs}"
        assert (
            payee.get_client().get_invoice({"payment_hash": bad_hash})["status"]
            == "Received"
        )

        # The V1 part is judged on the full 32 bytes: force-close it and show that
        # the same prefix-only preimage cannot claim it (the commitment cell stays
        # live across watchtower rounds).
        pending_before_v1_close = {
            channel_id: [
                tlc["status"] for tlc in self._tlc_in(payer, channel_id, bad_hash)
            ]
            for channel_id in (direct_id, bridge_up_id)
        }
        _, direct_commitment = self._force_close_commitment(payer, direct_id)
        self._assert_commitment_layout(direct_commitment, "v1")
        self._mine_watchtower_rounds(3)
        assert (
            self.ckb.get_live_cell("0x0", direct_commitment["hash"])["status"] == "live"
        ), (
            "the V1 commitment cell must stay live: the prefix-only preimage used on "
            f"the Legacy channel cannot satisfy the full 32-byte hash: {direct_commitment}"
        )
        direct_tlcs = self._tlc_in(payer, direct_id, bad_hash)
        assert direct_tlcs and not any(
            tlc_is_terminal(tlc) for tlc in direct_tlcs
        ), direct_tlcs
        # Neither part's evidence overwrote the other's state: the untouched honest
        # Legacy part keeps the exact status it had before the V1 close.
        assert [
            tlc["status"] for tlc in self._tlc_in(payer, bridge_up_id, bad_hash)
        ] == pending_before_v1_close[bridge_up_id], pending_before_v1_close

    # TEST-EVIDENCE-BEGIN H32V2-31
    # covered: one hold invoice on the payee with a single crafted payment hash
    #   (sha256(preimage) with its last 12 bytes flipped) routed as three MPP parts
    #   over a direct V1 channel, an adversary Legacy branch and an honest V091
    #   Legacy branch. The adversary force-closed its upstream channel (57-byte
    #   Legacy args) and confirmed a prefix-only claim with the real preimage on
    #   the Legacy branch; that branch became terminal on the payer with
    #   payment_preimage still null, while the direct V1 part and the untouched
    #   honest Legacy part stayed non-terminal and the payee invoice stayed
    #   Received. The V1 part was then force-closed (58-byte args ending 0x01) and
    #   its commitment cell stayed live across watchtower rounds, i.e. the same
    #   prefix-only preimage cannot resolve it; both pending parts' statuses were
    #   unchanged after those rounds, so neither part's evidence overwrote the
    #   other's state.
    # impossible as written: the row's literal pairing -- the SAME payment_hash
    #   accepted on a V1 channel by the full 32-byte preimage AND consumed on a
    #   Legacy channel by a prefix-only bad preimage -- is not constructible. A
    #   Legacy entry commits only the 20-byte prefix of the same hash, so the
    #   second preimage would have to collide with the first on 160 bits; and if
    #   the hash is crafted as a bad prefix (this suite), the full 32 bytes no
    #   longer match and the V1 contract cannot accept the real preimage. The "V1
    #   part Success with the correct preimage" half is therefore replaced by the
    #   achievable per-version separation asserted above (V1 layout + full-hash
    #   rejection + liveness). 待确认: the row's V1-success half needs a product
    #   decision or a collision-capable fixture.
    # partial: 待确认: whether MPP allows partial success at all -- the row's
    #   "the untouched pending part keeps waiting" is asserted only for the short
    #   window in which the Legacy claim is observed; the session's eventual
    #   terminal status is not asserted because the product contract is open.
    # not covered: UDT (xUDT); a V1 attacker emitting a full-hash-mismatch V1
    #   settlement (that is H32V2-07's contract-level negative case).
    # TEST-EVIDENCE-END H32V2-31


class TestMixedVersionLongPathSuccess(_MixedVersionAdversarialSupport):
    """H32V2-32: ordinary nodes only, independent of the failing-path fixture."""

    ckb_rpc_port, ckb_p2p_port = 27014, 27015
    fiber1_rpc_port, fiber1_p2p_port = 27028, 27027
    fiber2_rpc_port, fiber2_p2p_port = 27029, 27030
    extra_fiber_rpc_port, extra_fiber_p2p_port = 27100, 27200

    # ------------------------------------------------------------------ H32V2-32

    # TEST-MAP: H32V2-32
    def test_mixed_version_long_path_full_preimage_success(self):
        """
        1. 建立三跳混合拓扑：payer(CURRENT_DEV)--V2-->relay1(CURRENT_DEV)--V2-->relay2(v0.10.1)--Legacy-->receiver(v0.10.1)。
        2. 显式单路由发送足量 final_expiry_delta 持单（无重试），确认三跳六端均 Committed 且到期裕量充足。
        3. relay2 强关末跳 Legacy 边并由 receiver 交真实原像链上领取，核对 57/85 字节布局与完整 32 字节原像匹配。
        4. 标准配置无条件等 CURRENT_DEV 付款方 Success 与上游两跳精确单次结算、在途归零，验证 receiver 链上到账并经存续两跳发新探针付款。
        """
        # 1. 拓扑：payer(CURRENT_DEV)--V2-->relay1(CURRENT_DEV)--V2-->relay2(v0.10.1)--Legacy-->receiver(v0.10.1)。
        payer, relay1 = self.fiber1, self.fiber2
        relay2 = self._start_extra("relay2_32", FiberConfigPath.V091_DEV)
        adversary = self._start_extra("adversary_32", FiberConfigPath.V091_DEV)

        hop1, hop2, hop3 = self._open_mixed_long_path(
            payer, relay1, relay2, adversary, target_version=FiberConfigPath.V0101_DEV
        )
        for peer in (relay2, adversary):
            info = peer.get_client().node_info()
            assert info["version"] == "0.10.1", info
            assert any("CHANNEL_V2" in f for f in info["features"]), info
        outpoints = [
            self._channel(payer, hop1)["channel_outpoint"],
            self._channel(relay1, hop2)["channel_outpoint"],
            self._channel(relay2, hop3)["channel_outpoint"],
        ]
        for fiber in (payer, relay1, relay2, adversary):
            self._wait_graph_outpoints(fiber, outpoints)

        upstream_views = [
            (payer, hop1, "Outbound"),
            (relay1, hop1, "Inbound"),
            (relay1, hop2, "Outbound"),
            (relay2, hop2, "Inbound"),
        ]
        upstream_before = {
            index: (
                int(self._channel(fiber, channel_id)["local_balance"], 16),
                int(self._channel(fiber, channel_id)["remote_balance"], 16),
            )
            for index, (fiber, channel_id, _) in enumerate(upstream_views)
        }
        adversary_chain_before = self._chain_ckb(adversary)

        # 2. 显式单路由发出 1 CKB 持单，核对六端均 Committed 且到期裕量充足。
        preimage = self.generate_random_preimage()
        payment_hash = self._sha256_hex(preimage)
        invoice = self._hold_single_invoice(
            adversary,
            payment_hash,
            LONG_PATH_AMOUNT,
            "sha256",
            "H32V2-32 mixed-version long path full preimage",
        )
        hops = [
            {
                "pubkey": relay1.get_pubkey(),
                "channel_outpoint": self._channel(payer, hop1)["channel_outpoint"],
            },
            {
                "pubkey": relay2.get_pubkey(),
                "channel_outpoint": self._channel(relay1, hop2)["channel_outpoint"],
            },
            {
                "pubkey": adversary.get_pubkey(),
                "channel_outpoint": self._channel(relay2, hop3)["channel_outpoint"],
            },
        ]
        payment = self._send_explicit_route(
            payer, hops, invoice, LONG_PATH_AMOUNT, mine_first=True
        )
        assert payment["payment_hash"] == payment_hash, payment
        self.wait_invoice_state(adversary, payment_hash, "Received", timeout=120)
        self.wait_payment_state(payer, payment_hash, "Inflight", timeout=60)

        committed = [
            self._wait_tlc_committed(payer, hop1, payment_hash, timeout=180),
            self._wait_tlc_committed(relay1, hop1, payment_hash, timeout=180),
            self._wait_tlc_committed(relay1, hop2, payment_hash, timeout=180),
            self._wait_tlc_committed(relay2, hop2, payment_hash, timeout=180),
            self._wait_tlc_committed(relay2, hop3, payment_hash, timeout=180),
            self._wait_tlc_committed(adversary, hop3, payment_hash, timeout=180),
        ]
        self._assert_expiry_margin(committed)
        earliest_expiry = min(int(tlc["expiry"], 16) for tlc in committed)

        # 3. relay2 强关末跳 Legacy 边，receiver 交真实原像链上领取，验 57/85 字节布局与完整 32 字节匹配。
        _, commitment = self._force_close_commitment(relay2, hop3)
        self._assert_commitment_layout(commitment, "legacy")
        self.Miner.miner_until_tx_committed(self.node, commitment["hash"])
        self.ckb.generate_epochs("0x1", wait_time=0)
        assert (
            self.ckb.get_transaction(commitment["hash"])["tx_status"]["status"]
            == "committed"
        ), commitment["hash"]
        assert (
            payer.get_client().get_payment({"payment_hash": payment_hash})["status"]
            == "Inflight"
        ), "the payer must stay Inflight until the on-chain consumption confirms"

        adversary.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        spend = self._wait_spend(
            {"tx_hash": commitment["hash"], "index": "0x0"},
            "Legacy commitment cell",
            timeout=420,
        )
        witness = self._assert_exact_tlc_claim(
            spend,
            payment_hash,
            preimage,
            [(payment_hash, LONG_PATH_AMOUNT)],
            expect_full_hash_match=True,
        )
        assert witness.unlocks[0].preimage == bytes.fromhex(
            preimage.removeprefix("0x")
        ), witness.unlocks
        assert int(time.time() * 1000) < earliest_expiry

        # 4. 无条件等待原像传回 CURRENT_DEV 付款方、上游精确单次结算、收方链上到账，再经存续两跳发新探针。
        self.wait_payment_state(payer, payment_hash, "Success", timeout=660)
        settled = payer.get_client().get_payment({"payment_hash": payment_hash})
        assert settled["status"] == "Success", settled
        assert settled["payment_preimage"] == preimage, settled
        assert settled["failed_error"] is None, settled
        assert int(settled["fee"], 16) > 0, settled
        self.wait_invoice_state(adversary, payment_hash, "Paid", timeout=660)

        def upstream_resolved():
            for fiber, channel_id, _ in upstream_views:
                row = self._channel(fiber, channel_id)
                if (
                    int(row["offered_tlc_balance"], 16) != 0
                    or int(row["received_tlc_balance"], 16) != 0
                ):
                    return None
                tlcs = self._tlc_in(fiber, channel_id, payment_hash)
                if any(not tlc_is_terminal(tlc) for tlc in tlcs):
                    return None
            return True

        self._wait_until(
            upstream_resolved,
            "上游两跳 TLC 离开进行中状态并在途余额归零",
            timeout=660,
        )
        for fiber, channel_id, _ in upstream_views:
            for tlc in self._tlc_in(fiber, channel_id, payment_hash):
                assert not (
                    set(tlc["status"].values()) & COMMITTED_STATUSES
                ), f"upstream TLC stayed in flight after a full-hash success: {tlc}"

        settlement_fee = self.get_tx_message(spend["hash"])["fee"]
        delta = self._wait_until(
            lambda: (
                self._chain_ckb(adversary) - adversary_chain_before
                if self._chain_ckb(adversary) - adversary_chain_before
                >= LONG_PATH_AMOUNT - settlement_fee
                else None
            ),
            "receiver 链上收到完整原像对应金额",
            timeout=180,
        )
        assert delta >= LONG_PATH_AMOUNT - settlement_fee

        payer_out = int(committed[0]["amount"], 16)
        relay_in = int(committed[1]["amount"], 16)
        relay_out = int(committed[2]["amount"], 16)
        assert payer_out == LONG_PATH_AMOUNT + int(settled["fee"], 16), (
            payer_out,
            settled,
        )
        assert payer_out <= LONG_PATH_AMOUNT + LONG_PATH_AMOUNT // 100
        assert relay_in == payer_out, (relay_in, payer_out)
        assert relay_in >= relay_out >= LONG_PATH_AMOUNT, (relay_in, relay_out, settled)

        expected_deltas = [
            (-payer_out, +payer_out),
            (+relay_in, -relay_in),
            (-relay_out, +relay_out),
            (+relay_out, -relay_out),
        ]
        for index, ((fiber, channel_id, _), (d_local, d_remote)) in enumerate(
            zip(upstream_views, expected_deltas)
        ):
            channel = self._channel(fiber, channel_id)
            before_local, before_remote = upstream_before[index]
            assert int(channel["local_balance"], 16) == before_local + d_local, (
                index,
                before_local,
                d_local,
                channel["local_balance"],
            )
            assert int(channel["remote_balance"], 16) == before_remote + d_remote, (
                index,
                before_remote,
                d_remote,
                channel["remote_balance"],
            )
            assert channel["state"]["state_name"] == "ChannelReady", channel
            assert channel.get("shutdown_transaction_hash") is None, channel

        # 存续两跳 payer -> relay1 -> relay2 新发探针付款验证通道仍可用。
        probe_preimage = self.generate_random_preimage()
        probe_hash = self._sha256_hex(probe_preimage)
        probe_invoice = relay2.get_client().new_invoice(
            {
                "amount": hex(LONG_PATH_AMOUNT),
                "currency": "Fibd",
                "description": "H32V2-32 surviving two-hop probe",
                "payment_preimage": probe_preimage,
                "hash_algorithm": "sha256",
            }
        )
        probe_hops = [
            {
                "pubkey": relay1.get_pubkey(),
                "channel_outpoint": self._channel(payer, hop1)["channel_outpoint"],
            },
            {
                "pubkey": relay2.get_pubkey(),
                "channel_outpoint": self._channel(relay1, hop2)["channel_outpoint"],
            },
        ]
        probe_sent = self._send_explicit_route(
            payer, probe_hops, probe_invoice, LONG_PATH_AMOUNT
        )
        assert probe_sent["payment_hash"] == probe_hash, probe_sent
        self.wait_payment_state(payer, probe_hash, "Success", timeout=120)
        assert (
            payer.get_client().get_payment({"payment_hash": probe_hash})[
                "payment_preimage"
            ]
            == probe_preimage
        )
        self.wait_invoice_state(relay2, probe_hash, "Paid", timeout=120)
