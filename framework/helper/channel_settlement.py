"""CKB 链上通道结算观察：精确消费关系、领取原像与逐所有者净额。"""

import hashlib
import logging
import time

from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCTransportError
from framework.helper.fiber_ops import (
    calculate_payment_hash,
    get_channel,
    wait_for_result,
)
from framework.helper.settlement_witness import CKB, SettlementWitness
from framework.rpc import RPCClient

LOGGER = logging.getLogger(__name__)


def unpack_channel_outpoint(packed):
    """Convert the packed Fiber RPC outpoint to CKB RPC's hash + little-endian index."""
    raw = bytes.fromhex(packed.removeprefix("0x"))
    assert len(raw) == 36, packed
    return {
        "tx_hash": "0x" + raw[:32].hex(),
        "index": hex(int.from_bytes(raw[32:], "little")),
    }


def commitment_hash_without_deps(packed):
    """按 Fiber RPC 的口径对原承诺取哈希：广播才补 cell deps，其他字段不能变。"""

    def fields(raw):
        assert int.from_bytes(raw[:4], "little") == len(raw)
        first = int.from_bytes(raw[4:8], "little")
        offsets = [
            int.from_bytes(raw[i : i + 4], "little") for i in range(4, first, 4)
        ] + [len(raw)]
        return [raw[a:b] for a, b in zip(offsets, offsets[1:])]

    raw_fields = fields(fields(bytes.fromhex(packed[2:]))[0])
    assert len(raw_fields) == 6
    raw_fields[1] = bytes(4)
    offset, offsets = 28, []
    for value in raw_fields:
        offsets.append(offset.to_bytes(4, "little"))
        offset += len(value)
    raw = offset.to_bytes(4, "little") + b"".join(offsets + raw_fields)
    return (
        "0x"
        + hashlib.blake2b(raw, digest_size=32, person=b"ckb-default-hash").hexdigest()
    )


class ChannelSettlement:
    """通过公开 RPC 检查原通道和原 TLC，不管理节点或重新发起付款。"""

    def __init__(self, ckb_client, commitment_lock_code_hash):
        self.ckb = ckb_client
        self.commitment_lock_code_hash = commitment_lock_code_hash

    def snapshot_channel(self, left, right, channel_id, *, commitment_delay_epoch=None):
        """只读取已开通通道的两端余额和 funding；不创建通道或发起付款。"""
        before = [get_channel(f, channel_id) for f in (left, right)]
        return dict(
            left=left,
            right=right,
            channel_id=channel_id,
            before=before,
            commitment_delay_epoch=commitment_delay_epoch,
            funding=unpack_channel_outpoint(before[0]["channel_outpoint"]),
        )

    def get_output(self, outpoint):
        return self.ckb.get_transaction(outpoint["tx_hash"])["transaction"]["outputs"][
            int(outpoint["index"], 16)
        ]

    @staticmethod
    def closed_channel_waits_onchain(fiber, channel_id):
        """只判断仍可查询的原 Closed 通道；记录缺失或非 Closed 均不是结清。"""
        try:
            state = get_channel(fiber, channel_id)["state"]
        except StopIteration:
            raise AssertionError(f"未返回原通道 {channel_id}") from None
        assert state["state_name"] == "Closed", (channel_id, state)
        flags = state["state_flags"].split("|")
        return any(flag.strip() == "WAITING_ONCHAIN_SETTLEMENT" for flag in flags)

    def find_spending_transaction(self, outpoint):
        """同 lock 的交易只是候选；必须实际消费给定 outpoint 且已确认。"""
        ckb = self.ckb
        cursor = None
        while True:
            page = ckb.get_transactions(
                {
                    "script": self.get_output(outpoint)["lock"],
                    "script_type": "lock",
                    "script_search_mode": "exact",
                },
                "asc",
                "0x64",
                cursor,
            )
            for item in page["objects"]:
                if item["io_type"] != "input":
                    continue
                result = ckb.get_transaction(item["tx_hash"])
                if result["tx_status"]["status"] == "committed" and any(
                    i["previous_output"] == outpoint
                    for i in result["transaction"]["inputs"]
                ):
                    return result["transaction"]
            if len(page["objects"]) < 100:
                return None
            cursor = page["last_cursor"]

    def net_amounts(self, tx, previous, locks, asset=None):
        """按所有者扣除额外手续费输入，分别返回净到账与整笔交易手续费。"""
        inputs = [self.get_output(i["previous_output"]) for i in tx["inputs"]]
        fee = sum(int(c["capacity"], 16) for c in inputs) - sum(
            int(c["capacity"], 16) for c in tx["outputs"]
        )
        assert fee >= 0, tx
        net = [0 for _ in locks]
        for sign, cells in (
            (1, tx["outputs"]),
            (
                -1,
                [
                    c
                    for i, c in zip(tx["inputs"], inputs)
                    if i["previous_output"] != previous
                ],
            ),
        ):
            for cell in cells:
                assert cell["type"] is None or cell["type"] == asset, cell
                if (
                    sign == 1
                    and cell["lock"]["code_hash"] == self.commitment_lock_code_hash
                ):
                    continue
                assert cell["lock"] in locks, cell
                net[locks.index(cell["lock"])] += sign * int(cell["capacity"], 16)
        return net, fee

    def track_commitment(self, funding_outpoint, owner_locks, *, asset=None):
        """从 funding 的已确认强关交易开始跟踪，不把强关本身当作领取。"""
        funding = self.get_output(funding_outpoint)
        assert funding["type"] == asset, funding
        tx = wait_for_result(
            "指定 funding 强关交易确认",
            lambda: self.find_spending_transaction(funding_outpoint),
        )
        locked = [
            i
            for i, o in enumerate(tx["outputs"])
            if o["lock"]["code_hash"] == self.commitment_lock_code_hash
        ]
        assert len(locked) == 1, tx
        net, fee = self.net_amounts(tx, funding_outpoint, owner_locks, asset)
        # 编码来自公开 commitment 的版本字节，而不是尝试解析直到成功。
        args = bytes.fromhex(tx["outputs"][locked[0]]["lock"]["args"][2:])
        assert len(args) in (57, 58)
        version = "v1" if len(args) == 58 and args[-1] == 1 else "legacy"
        chain = dict(
            locks=owner_locks,
            asset=asset,
            net=net,
            fee=fee,
            claimed=False,
            timed_out=False,
            done=False,
            version=version,
            seen=False,
            funding=int(funding["capacity"], 16),
            outpoint={"tx_hash": tx["hash"], "index": hex(locked[0])},
            spends=[],
        )
        return chain

    def _next_confirmed_spend(self, chain):
        """记录当前承诺输出的真实消费及净到账；未消费时不推进 outpoint。"""
        previous = chain["outpoint"]
        tx = self.find_spending_transaction(previous)
        if tx is None:
            return None
        index = next(
            i
            for i, inp in enumerate(tx["inputs"])
            if inp["previous_output"] == previous
        )
        witness = SettlementWitness.from_hex(
            tx["witnesses"][index], version=chain["version"]
        )
        net, fee = self.net_amounts(tx, previous, chain["locks"], chain.get("asset"))
        chain["spends"].append((previous, tx, witness, fee))
        chain["net"] = [a + b for a, b in zip(chain["net"], net)]
        chain["fee"] += fee
        locked = [
            i
            for i, o in enumerate(tx["outputs"])
            if o["lock"]["code_hash"] == self.commitment_lock_code_hash
        ]
        assert len(locked) <= 1
        remaining = sum(int(tx["outputs"][i]["capacity"], 16) for i in locked)
        assert sum(chain["net"]) + remaining == chain["funding"] - chain["fee"]
        if locked:
            chain["outpoint"] = {"tx_hash": tx["hash"], "index": hex(locked[0])}
        else:
            chain["done"] = True
        return witness

    def advance(self, chain, payment_hash, amount, preimage, *, allow_claim=True):
        """前进一个已确认消费，核对原 TLC、原像、收款归属和资金守恒。"""
        if chain["done"]:
            return True
        witness = self._next_confirmed_spend(chain)
        if witness is None:
            return False
        if not chain["seen"]:
            witness.assert_pending_tlcs(
                [] if payment_hash is None else [(payment_hash, amount)]
            )
            chain["seen"] = True
        for unlock in witness.unlocks:
            # 0xfe/0xff 领取一方余额，不是目标 TLC 的退款证据。
            if unlock.unlock_type in (0xFE, 0xFF):
                assert unlock.preimage is None, unlock
                continue
            assert unlock.unlock_type < len(witness.tlcs), unlock
            assert payment_hash is not None, "无 TLC 的通道出现了 TLC 解锁"
            tlc = witness.tlcs[unlock.unlock_type]
            expected_hash = bytes.fromhex(payment_hash[2:])[: len(tlc.payment_hash)]
            assert (tlc.payment_hash, tlc.amount) == (expected_hash, amount)
            if unlock.preimage is None:
                chain["timed_out"] = True
            else:
                assert allow_claim and unlock.preimage == bytes.fromhex(preimage[2:])
                chain["claimed"] = True
        return chain["done"]

    def wait_commitments_spent(self, chains, timeout=660):
        """并行观察每条原承诺直至不再有派生锁；不以第一笔交易代替所有通道。"""

        def observe():
            for chain in chains:
                if not chain["done"]:
                    self._next_confirmed_spend(chain)
            if all(chain["done"] for chain in chains):
                return True
            self.ckb.generate_epochs("0x1", wait_time=0)

        wait_for_result("所有指定承诺的最终消费", observe, timeout)

    def assert_outbound_tlc_payouts(self, chain, pending, preimage):
        """逐次匹配原出向 TLC；同 hash、同金额的多片也必须各有一次正确归属。"""
        assert (
            pending and chain["version"] == "v1" and chain["done"] and chain["spends"]
        )
        # CKB 的绝对时间锁以秒编码；Fiber RPC 给出毫秒。保留重复项，不按 hash 去重。
        expected = [
            (
                bytes.fromhex(t["payment_hash"][2:]),
                int(t["amount"], 16),
                0x4000000000000000 | (int(t["expiry"], 16) // 1000),
            )
            for t in pending
        ]
        beneficiary = chain["locks"][0 if preimage is None else 1]
        secret = None if preimage is None else bytes.fromhex(preimage[2:])
        remaining = None
        for previous, tx, witness, _ in chain["spends"]:
            # 链上没有 RPC 的 TLC ID。首笔核对原快照；后续用完整条目区分同 hash、
            # 金额和到期点的分片，保证每一片只按其派生钥匙出现一次。
            entries = [
                (
                    t.payment_hash,
                    t.amount,
                    t.expiry,
                    t.tlc_type,
                    t.local_pubkey_hash,
                    t.remote_pubkey_hash,
                )
                for t in witness.tlcs
            ]
            if remaining is None:
                assert sorted(e[:3] for e in entries) == sorted(expected), previous
            else:
                assert sorted(entries) == sorted(remaining), (
                    previous,
                    entries,
                    remaining,
                )
            unlocked = set()
            party_unlock = False
            for u in witness.unlocks:
                if u.unlock_type in (0xFE, 0xFF):
                    assert u.preimage is None
                    party_unlock = True
                    continue
                i = u.unlock_type
                assert i < len(entries) and i not in unlocked, (previous, i)
                assert u.preimage == secret, (previous, i)
                if preimage is not None:
                    algo = "sha256" if witness.tlcs[i].tlc_type & 2 else "ckb_hash"
                    assert (
                        calculate_payment_hash(preimage, algo)
                        == "0x" + entries[i][0].hex()
                    )
                unlocked.add(i)
            # 最后一方可在到期后扫回余额和余下的 TLC；不能当作有原像的领取。
            if previous == chain["outpoint"] and party_unlock and secret is None:
                unlocked.update(range(len(entries)))
            if unlocked:
                outputs = [
                    o
                    for o in tx["outputs"]
                    if o["lock"]["code_hash"] != self.commitment_lock_code_hash
                ]
                assert outputs and all(o["lock"] == beneficiary for o in outputs), tx[
                    "hash"
                ]
                if secret is None:
                    block = self.ckb.get_transaction(tx["hash"])["tx_status"][
                        "block_hash"
                    ]
                    parent = self.ckb.get_block(block)["header"]["parent_hash"]
                    median = int(self.ckb.get_block_median_time(parent), 16) // 1000
                    assert all(
                        entries[i][2] <= 0x4000000000000000 + median for i in unlocked
                    )
            remaining = [entry for i, entry in enumerate(entries) if i not in unlocked]
        assert not remaining, ("原 TLC 未全部领取/退款", remaining)

    def settlement_fees_by_owner(self, chain):
        """按各消费的付费输入归属矿工费；末笔领款方收到扣掉承诺交易费的余款。"""
        assert chain["done"] and chain["spends"]
        locks = chain["locks"]
        fees = [0, 0]
        for previous, tx, _, fee in chain["spends"]:
            payees = {
                locks.index(o["lock"]) for o in tx["outputs"] if o["lock"] in locks
            }
            funders = {
                locks.index(self.get_output(i["previous_output"])["lock"])
                for i in tx["inputs"]
                if i["previous_output"] != previous
            }
            payers = funders or payees
            assert len(payers) == 1, (tx["hash"], payers)
            fees[next(iter(payers))] += fee
        commitment_fee = chain["fee"] - sum(fees)
        assert len(payees) == 1 and commitment_fee >= 0
        fees[next(iter(payees))] += commitment_fee
        return fees

    def wait(
        self, chain, payment_hash, amount, preimage, *, until_claim=False, timeout=1800
    ):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.advance(chain, payment_hash, amount, preimage)
            reached_claim = until_claim and chain["claimed"]
            fully_settled = not until_claim and chain["done"]
            if reached_claim or fully_settled:
                return
            self.ckb.generate_epochs("0x1", wait_time=0)
            time.sleep(3)
        raise AssertionError(f"准确消费链未完成: {chain}")

    def wait_direct_timeout_refund(
        self, edge, chain, payment_hash, preimage, *, now_s=time.time
    ):
        """用节点业务时钟判断到期，实际等待仍由单调时钟限时；返回对端待领输出和容量。"""
        assert chain["version"] == "v1", "直接退款场景需要完整付款哈希的 CKB 通道"
        sender_principal, receiver_principal = [
            int(row["local_balance"], 16) + DEFAULT_MIN_DEPOSIT_CKB
            for row in edge["before"]
        ]
        assert sender_principal + receiver_principal == chain["funding"]
        commitment_fee = chain["fee"]
        expiry_ms = max(int(t["expiry"], 16) for t in edge["tlcs"])
        expiry = expiry_ms / 1000
        deadline = time.monotonic() + max(0, expiry - now_s()) + 1800

        def snapshot():
            sender_expected = sender_principal - (chain["fee"] - commitment_fee)
            return dict(
                tlc_timeout_confirmed=chain["timed_out"],
                held_tlc_shannons=edge["sent"],
                sender_net_shannons=chain["net"][0],
                sender_expected_shannons=sender_expected,
                sender_balance_confirmed=chain["net"][0] == sender_expected,
                receiver_net_shannons=chain["net"][1],
                receiver_expected_pending_shannons=receiver_principal - commitment_fee,
                residual_shannons=chain["funding"] - sum(chain["net"]) - chain["fee"],
                total_fee_shannons=chain["fee"],
                residual_outpoint=chain["outpoint"],
            )

        while time.monotonic() < deadline:
            previous = chain["outpoint"]
            self.advance(chain, payment_hash, edge["sent"], preimage, allow_claim=False)
            assert not chain["done"], f"收款方离线时原承诺已无待领输出: {chain}"
            if previous != chain["outpoint"]:
                LOGGER.info("TLC refund progress %s: %s", payment_hash, snapshot())
            sender_net = sender_principal - (chain["fee"] - commitment_fee)
            if chain["timed_out"] and chain["net"] == [sender_net, 0]:
                assert chain["seen"] and not chain["claimed"]
                assert 0 <= chain["fee"] < CKB // 100
                return chain["outpoint"], receiver_principal - commitment_fee
            self.ckb.generate_epochs("0x1", wait_time=0)
            remaining = expiry - now_s()
            time.sleep(min(30, remaining) if remaining > 0 else 5)
        raise AssertionError(
            f"{payment_hash}: TLC 到期后 1800 秒内未确认全额退款: "
            f"{snapshot()}; tlc_expiry_ms={expiry_ms}, "
            f"cluster_time_ms={int(now_s() * 1000)}, "
            f"commitment_delay_epoch={edge.get('commitment_delay_epoch')}, "
            f"chain_timing={self._refund_chain_timing(chain['outpoint'])}"
        )

    def _refund_chain_timing(self, outpoint):
        """在等待失败时补充链上时序；短 RPC 截止时间确保不掩盖主断言。"""
        client = RPCClient(self.ckb.url, timeout=2, try_count=1)
        client.deadline = time.monotonic() + 5
        timing = {}
        try:
            tip = client.get_tip_header()
            timing["tip_height"] = tip["number"]
            timing["tip_epoch"] = tip["epoch"]
            timing["tip_median_time_ms"] = client.get_block_median_time(tip["hash"])
            status = client.get_transaction(outpoint["tx_hash"])["tx_status"]
            block_hash = status.get("block_hash")
            if block_hash:
                origin = client.call("get_header", [block_hash])
                timing["residual_confirmed_height"] = origin["number"]
                timing["residual_confirmed_epoch"] = origin["epoch"]
        except Exception as exc:
            timing["rpc_error"] = type(exc).__name__
        return timing

    def assert_receiver_balance_pending(self, edge, outpoint, capacity):
        """对照指定输出和付款方原通道，独立核对未领取的余额与等待标志。"""
        live = self.ckb.get_live_cell(outpoint["index"], outpoint["tx_hash"], False)
        assert live["status"] == "live", (outpoint, live)
        assert int(live["cell"]["output"]["capacity"], 16) == capacity, live
        assert self.closed_channel_waits_onchain(
            edge["left"], edge["channel_id"]
        ), edge["channel_id"]

    def wait_refunded_channel_close(
        self, edge, chain, payment_hash, preimage, receiver_capacity
    ):
        """收款方恢复后，先核对同一承诺的最终到账，再等原通道清除等待标志。"""
        sender_net, fees_before_receiver = chain["net"][0], chain["fee"]
        self.wait(chain, payment_hash, edge["sent"], preimage, timeout=1800)
        assert chain["done"] and chain["timed_out"] and not chain["claimed"], chain
        receiver_fee = chain["fee"] - fees_before_receiver
        assert chain["net"] == [sender_net, receiver_capacity - receiver_fee], chain
        assert sum(chain["net"]) + chain["fee"] == chain["funding"]
        assert 0 <= chain["fee"] < CKB // 100
        self.wait_closed_channel_settlement(edge["left"], edge["channel_id"])

    def wait_closed_channel_settlement(self, fiber, channel_id):
        """短暂连接失败可以重查，但必须实际读到原通道结清。"""
        transport_failures = 0

        def read():
            nonlocal transport_failures
            try:
                settled = not self.closed_channel_waits_onchain(fiber, channel_id)
            except FiberRPCTransportError as error:
                transport_failures += 1
                if transport_failures >= 3:
                    raise
                LOGGER.warning(
                    "原通道 %s 的结清查询连接失败 (%s/3): %s",
                    channel_id,
                    transport_failures,
                    error,
                )
                return False
            transport_failures = 0
            return settled

        wait_for_result(
            f"原通道 {channel_id} 已关闭且不再等待链上结算",
            read,
            timeout=660,
        )

    def record_committed_tlcs(self, edge, payment_hash):
        def read():
            rows = [
                [
                    t
                    for t in get_channel(f, edge["channel_id"])["pending_tlcs"]
                    if t["payment_hash"] == payment_hash
                ]
                for f in (edge["left"], edge["right"])
            ]
            if not rows[0] or len(rows[0]) != len(rows[1]):
                return None
            if not all(
                t["status"] == {direction: "Committed"}
                for ts, direction in zip(rows, ("Outbound", "Inbound"))
                for t in ts
            ):
                return None
            identity = lambda t: (t["id"], t["amount"], t["expiry"])
            assert sorted(map(identity, rows[0])) == sorted(
                map(identity, rows[1])
            ), rows
            return rows[0]

        edge["tlcs"] = wait_for_result("逐跳两端 Committed", read)
        edge["sent"] = sum(int(t["amount"], 16) for t in edge["tlcs"])

    def assert_channel_open(self, edge, offline=()):
        assert (
            self.find_spending_transaction(edge["funding"]) is None
        ), f"原通道 funding 已消费: {edge['channel_id']}"
        rows = []
        for fiber in (edge["left"], edge["right"]):
            if fiber in offline:
                continue
            row = get_channel(fiber, edge["channel_id"])
            assert row["state"]["state_name"] == "ChannelReady", row
            rows.append(row)
        return rows

    def assert_payment_locked(self, edge, payment_hash, offline=()):
        self.assert_channel_open(edge, offline)
        for index, fiber in enumerate((edge["left"], edge["right"])):
            if fiber in offline:
                continue
            row = get_channel(fiber, edge["channel_id"])
            tlcs = [t for t in row["pending_tlcs"] if t["payment_hash"] == payment_hash]
            assert {(t["id"], t["amount"]) for t in tlcs} == {
                (t["id"], t["amount"]) for t in edge["tlcs"]
            }
            assert all(
                t["status"] == {("Outbound", "Inbound")[index]: "Committed"}
                for t in tlcs
            )
            assert (
                int(row[("offered_tlc_balance", "received_tlc_balance")[index]], 16)
                == edge["sent"]
            )
            for field in ("local_balance", "remote_balance"):
                assert row[field] == edge["before"][index][field], (
                    row,
                    edge["before"][index],
                )

    def payment_is_settled(self, edge, payment_hash, success=True):
        rows = self.assert_channel_open(edge)
        if any(
            int(row[key], 16)
            for row in rows
            for key in ("offered_tlc_balance", "received_tlc_balance")
        ):
            return False
        for i, row in enumerate(rows):
            for t in row["pending_tlcs"]:
                if t["payment_hash"] == payment_hash:
                    if list(t["status"].values()) != ["RemoveAckConfirmed"]:
                        return False
            delta = edge["sent"] * (-1 if i == 0 else 1) if success else 0
            assert (
                int(row["local_balance"], 16)
                == int(edge["before"][i]["local_balance"], 16) + delta
            )
            assert (
                int(row["remote_balance"], 16)
                == int(edge["before"][i]["remote_balance"], 16) - delta
            )
        return True

    def invoice_payment_is_settled(
        self, edge, invoice_address, payment_hash, preimage, algorithm
    ):
        """每次重查付款方、开票方和该通道账本；不发款、不结算、也不在此重试。"""
        query = {"payment_hash": payment_hash}
        payment = edge["left"].get_client().get_payment(query)
        assert payment["payment_hash"] == payment_hash, payment
        assert payment["status"] != "Failed", f"新付款被判失败: {payment}"
        if payment["status"] != "Success":
            return False
        assert payment["payment_preimage"] == preimage and not payment.get(
            "failed_error"
        ), payment
        assert (
            calculate_payment_hash(payment["payment_preimage"], algorithm)
            == payment_hash
        )
        invoice = edge["right"].get_client().get_invoice(query)
        assert invoice["invoice_address"] == invoice_address, invoice
        assert invoice["invoice"]["data"]["payment_hash"] == payment_hash, invoice
        assert int(invoice["invoice"]["amount"], 16) == edge["sent"], invoice
        return invoice["status"] == "Paid" and self.payment_is_settled(
            edge, payment_hash
        )
