"""MPP：成功证明先于最终资金交付，重启/升级和纯链上恢复。"""

from pathlib import Path
import shutil
import tempfile
import time

import pytest

from framework.cluster_clock import resolve_faketime_library
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.helper.channel_settlement import commitment_hash_without_deps
from framework.helper.channel_upgrade import migrate_stopped_store
from framework.test_fiber import FiberConfigPath
from framework.helper.fiber_ops import (
    back_up_stopped_fibers,
    calculate_payment_hash,
    get_channel,
    restart_fiber,
    start_fiber,
    wait_for_result,
)
from test_cases.fiber.devnet.send_payment.mpp.mpp_fixture import (
    MppFixture,
    CKB,
    RESULT_WAIT,
)


class TestMppSuccessRecovery(MppFixture):
    # TEST-MAP: MPP1705-01
    def test_early_success_sha256(self):
        """
        1. 两条容量不足的通道构成 sha256 MPP，逐跳两端提交后强关一条。
        2. 暂停出块，结算发票；链上片仍未消费时发送方已成功且原像正确。
        3. 恢复出块，核对接收本金、每端净额与独立链费，不重复交付。
        """
        # 1. 两片 Committed 之后才强关。
        # 拓扑：sender ==(1,000 CKB × 2, public)==> relay --(3,000 CKB, public)--> receiver
        # 各通道左端出资、右端 0；付款 sender → receiver 为 1,500 CKB，必须拆成两片。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        delay = 0x10000000001  # 1 epoch；用于公开通道参数和到期保护核对。
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        sender_relay_1 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        sender_relay_2 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        relay_receiver = self.open_channel(
            self.relay, self.receiver, 3000 * CKB, 0, 0, 0, other_config=public
        )
        # 快照只查询余额和 funding，不开通道、不发付款。
        sender_relay_1_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_1, commitment_delay_epoch=delay
        )
        sender_relay_2_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_2, commitment_delay_epoch=delay
        )
        relay_receiver_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver, commitment_delay_epoch=delay
        )
        self.split_channels = [sender_relay_1_before, sender_relay_2_before]
        self.forward_channel = relay_receiver_before
        self.channels = [*self.split_channels, self.forward_channel]
        self.wait_payment_routes(public_channels=3)
        amount = 1500 * CKB
        self.hash_algorithm = "sha256"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = self.receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": False,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        # 付款：sender → relay → receiver；两片，费用上限 0。
        response = self.sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "timeout": hex(1800),
                "max_fee_amount": "0x0",
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount)
        self.relay.get_client().shutdown_channel(
            {"channel_id": self.split_channels[0]["channel_id"], "force": True}
        )
        chain = self.track_closed_channel(self.split_channels[0])

        # 2. 保留稳定的链上未完成窗口，不以最终成功代替提前成功。
        self.node.stop_miner()
        try:
            self.receiver.get_client().settle_invoice(
                {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
            )
            self.wait_invoice_state(
                self.receiver, self.payment_hash, "Paid", timeout=120
            )
            self.assert_payment_success(self.sender)
            assert self.settlement.find_spending_transaction(chain["outpoint"]) is None
        finally:
            self.node.start_miner()

        # 3. 原付款精确消费链和开放通道都须只交付应有金额。
        self.assert_payment_fully_settled(chain)

    # TEST-MAP: MPP1705-01
    def test_early_success_ckb_hash(self):
        """
        1. 以独立 CKB hash 构建两片 MPP 并强关其中一条。
        2. 暂停出块，交出原像，断言 P 提前成功且链上片尚未完成。
        3. 恢复出块核对原付款全路径资金及手续费。
        """
        # 1. 输入只改变 hash 算法，资金与分片前提保持一致。
        # 拓扑：sender ==(1,000 CKB × 2, public)==> relay --(3,000 CKB, public)--> receiver
        # 各通道左端出资、右端 0；付款 sender → receiver 为 1,500 CKB，必须拆成两片。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        delay = 0x10000000001  # 1 epoch；用于公开通道参数和到期保护核对。
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        sender_relay_1 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        sender_relay_2 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        relay_receiver = self.open_channel(
            self.relay, self.receiver, 3000 * CKB, 0, 0, 0, other_config=public
        )
        # 快照只查询余额和 funding，不开通道、不发付款。
        sender_relay_1_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_1, commitment_delay_epoch=delay
        )
        sender_relay_2_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_2, commitment_delay_epoch=delay
        )
        relay_receiver_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver, commitment_delay_epoch=delay
        )
        self.split_channels = [sender_relay_1_before, sender_relay_2_before]
        self.forward_channel = relay_receiver_before
        self.channels = [*self.split_channels, self.forward_channel]
        self.wait_payment_routes(public_channels=3)
        amount = 1500 * CKB
        self.hash_algorithm = "ckb_hash"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = self.receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": False,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        # 付款：sender → relay → receiver；两片，费用上限 0。
        response = self.sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "timeout": hex(1800),
                "max_fee_amount": "0x0",
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount)
        self.relay.get_client().shutdown_channel(
            {"channel_id": self.split_channels[0]["channel_id"], "force": True}
        )
        chain = self.track_closed_channel(self.split_channels[0])

        # 2. 成功查询与链上未消费证据必须同时成立。
        self.node.stop_miner()
        try:
            self.receiver.get_client().settle_invoice(
                {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
            )
            self.wait_invoice_state(
                self.receiver, self.payment_hash, "Paid", timeout=120
            )
            self.assert_payment_success(self.sender)
            assert self.settlement.find_spending_transaction(chain["outpoint"]) is None
        finally:
            self.node.start_miner()

        # 3. 不以 RPC Success 替代实际交付。
        self.assert_payment_fully_settled(chain)

    # TEST-MAP: MPP1705-02
    def test_trampoline_settles_upstream_before_chain_finishes(self):
        """
        1. P–T 两片转付给 R，冻结含正费用预算的上游金额并强关下游一条。
        2. 暂停链，R 结算后 T/P 均成功且开放上游只扣一次、锁定释放。
        3. 恢复链，核对 R 本金和 T 扣除实际链费后的全路径资金。
        """
        # 1. 明确走 trampoline，禁止旁路与单片付款冒充。
        # 拓扑：sender --(3,000 CKB, public)--> relay ==(1,000 CKB × 2, private)==> receiver
        # 各通道左端出资、右端 0；付款 sender → receiver 为 1,500 CKB，必须拆成两片。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        delay = 0x10000000001  # 1 epoch；用于公开通道参数和到期保护核对。
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        private = {"public": False, "commitment_delay_epoch": hex(delay)}
        sender_relay = self.open_channel(
            self.sender, self.relay, 3000 * CKB, 0, 0, 0, other_config=public
        )
        relay_receiver_1 = self.open_channel(
            self.relay, self.receiver, 1000 * CKB, 0, 0, 1000, other_config=private
        )
        relay_receiver_2 = self.open_channel(
            self.relay, self.receiver, 1000 * CKB, 0, 0, 1000, other_config=private
        )
        # 快照只查询余额和 funding，不开通道、不发付款。
        sender_relay_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay, commitment_delay_epoch=delay
        )
        relay_receiver_1_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver_1, commitment_delay_epoch=delay
        )
        relay_receiver_2_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver_2, commitment_delay_epoch=delay
        )
        self.upstream_channel = sender_relay_before
        self.split_channels = [relay_receiver_1_before, relay_receiver_2_before]
        self.channels = [self.upstream_channel, *self.split_channels]
        self.wait_payment_routes(public_channels=1, trampoline=self.relay)
        amount = 1500 * CKB
        self.hash_algorithm = "ckb_hash"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = self.receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        # 付款：sender → relay（trampoline）→ receiver；两片，费用上限 15 CKB。
        response = self.sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "timeout": hex(1800),
                "max_fee_amount": hex(amount // 100),
                "tlc_expiry_limit": hex(172_800_000),
                "trampoline_hops": [self.relay.get_pubkey()],
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount, upstream_channel=self.upstream_channel)
        self.receiver.get_client().shutdown_channel(
            {"channel_id": self.split_channels[0]["channel_id"], "force": True}
        )
        chain = self.track_closed_channel(self.split_channels[0])

        # 2. 下游仍待链上交付时，上游已经结清。
        self.node.stop_miner()
        try:
            self.receiver.get_client().settle_invoice(
                {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
            )
            self.wait_invoice_state(
                self.receiver, self.payment_hash, "Paid", timeout=120
            )
            self.assert_payment_success(self.relay)
            self.assert_payment_success(self.sender)
            wait_for_result(
                "上游只结算一次",
                lambda: self.settlement.payment_is_settled(
                    self.upstream_channel, self.payment_hash
                ),
                RESULT_WAIT,
            )
            assert self.settlement.find_spending_transaction(chain["outpoint"]) is None
        finally:
            self.node.start_miner()

        # 3. 各通道守恒和分所有者链费共同证明中继无本金损失。
        self.assert_payment_fully_settled(chain)

    # TEST-MAP: MPP1705-03
    def test_sender_restart_preserves_success_and_remaining_work(self):
        """
        1. 建立 P 已成功且一个分片尚在链上的状态。
        2. 保留数据目录重启 P，原 hash/原像仍成功且链上片仍未完成。
        3. 恢复链并核对只交付一次，再通过原健康通道付款。
        """
        # 1. 强关并暂停出块，交出原像后观察早期成功。
        # 拓扑：sender ==(1,000 CKB × 2, public)==> relay --(3,000 CKB, public)--> receiver
        # 各通道左端出资、右端 0；付款 sender → receiver 为 1,500 CKB，必须拆成两片。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        delay = 0x10000000001  # 1 epoch；用于公开通道参数和到期保护核对。
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        sender_relay_1 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        sender_relay_2 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        relay_receiver = self.open_channel(
            self.relay, self.receiver, 3000 * CKB, 0, 0, 0, other_config=public
        )
        # 快照只查询余额和 funding，不开通道、不发付款。
        sender_relay_1_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_1, commitment_delay_epoch=delay
        )
        sender_relay_2_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_2, commitment_delay_epoch=delay
        )
        relay_receiver_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver, commitment_delay_epoch=delay
        )
        self.split_channels = [sender_relay_1_before, sender_relay_2_before]
        self.forward_channel = relay_receiver_before
        self.channels = [*self.split_channels, self.forward_channel]
        self.wait_payment_routes(public_channels=3)
        amount = 1500 * CKB
        self.hash_algorithm = "ckb_hash"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = self.receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": False,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        # 付款：sender → relay → receiver；两片，费用上限 0。
        response = self.sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "timeout": hex(1800),
                "max_fee_amount": "0x0",
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount)
        closed = max(self.split_channels, key=lambda edge: edge["sent"])
        healthy = next(edge for edge in self.split_channels if edge is not closed)
        self.relay.get_client().shutdown_channel(
            {"channel_id": closed["channel_id"], "force": True}
        )
        chain = self.track_closed_channel(closed)
        self.node.stop_miner()
        try:
            self.receiver.get_client().settle_invoice(
                {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
            )
            self.wait_invoice_state(
                self.receiver, self.payment_hash, "Paid", timeout=120
            )
            self.assert_payment_success(self.sender)
            assert self.settlement.find_spending_transaction(chain["outpoint"]) is None

            # 2. 重启不重新 send_payment，也不替换数据。
            restart_fiber(self.sender, peers=(self.relay,))
            self.assert_payment_success(self.sender)
            assert self.settlement.find_spending_transaction(chain["outpoint"]) is None
        finally:
            self.node.start_miner()

        # 3. 原款完整交付后健康通道再付一笔，原款仍保持成功。
        self.assert_payment_fully_settled(chain)
        # 新付款：sender → relay，1 CKB keysend，费用上限 0。
        probe_before = [
            get_channel(f, healthy["channel_id"]) for f in (self.sender, self.relay)
        ]
        probe_payment = self.sender.get_client().send_payment(
            {
                "target_pubkey": self.relay.get_pubkey(),
                "amount": hex(CKB),
                "keysend": True,
                "max_fee_amount": "0x0",
            }
        )
        self.assert_healthy_payment_settled(
            self.sender,
            self.relay,
            healthy,
            probe_before,
            probe_payment["payment_hash"],
            CKB,
        )
        self.assert_payment_success(self.sender)

    # TEST-MAP: MPP1705-04
    def test_offline_upstream_and_trampoline_restart_settle_once(self):
        """
        1. 两片提交后停 P，R 强关一条并结算，T 在链未完成时取得成功证明。
        2. 重启 T，再恢复 P；开放上游用原付款只结算一次。
        3. 完成下游交付，再次重启 T/P 并核对余额和锁定不变化。
        """
        # 1. P 在原像交给 R 前停机。
        # 拓扑：sender --(3,000 CKB, public)--> relay ==(1,000 CKB × 2, private)==> receiver
        # 各通道左端出资、右端 0；付款 sender → receiver 为 1,500 CKB，必须拆成两片。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        delay = 0x10000000001  # 1 epoch；用于公开通道参数和到期保护核对。
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        private = {"public": False, "commitment_delay_epoch": hex(delay)}
        sender_relay = self.open_channel(
            self.sender, self.relay, 3000 * CKB, 0, 0, 0, other_config=public
        )
        relay_receiver_1 = self.open_channel(
            self.relay, self.receiver, 1000 * CKB, 0, 0, 1000, other_config=private
        )
        relay_receiver_2 = self.open_channel(
            self.relay, self.receiver, 1000 * CKB, 0, 0, 1000, other_config=private
        )
        # 快照只查询余额和 funding，不开通道、不发付款。
        sender_relay_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay, commitment_delay_epoch=delay
        )
        relay_receiver_1_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver_1, commitment_delay_epoch=delay
        )
        relay_receiver_2_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver_2, commitment_delay_epoch=delay
        )
        self.upstream_channel = sender_relay_before
        self.split_channels = [relay_receiver_1_before, relay_receiver_2_before]
        self.channels = [self.upstream_channel, *self.split_channels]
        self.wait_payment_routes(public_channels=1, trampoline=self.relay)
        amount = 1500 * CKB
        self.hash_algorithm = "ckb_hash"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = self.receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        # 付款：sender → relay（trampoline）→ receiver；两片，费用上限 15 CKB。
        response = self.sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "timeout": hex(1800),
                "max_fee_amount": hex(amount // 100),
                "tlc_expiry_limit": hex(172_800_000),
                "trampoline_hops": [self.relay.get_pubkey()],
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount, upstream_channel=self.upstream_channel)
        self.sender.stop()
        self.receiver.get_client().shutdown_channel(
            {"channel_id": self.split_channels[0]["channel_id"], "force": True}
        )
        chain = self.track_closed_channel(self.split_channels[0])
        self.node.stop_miner()
        try:
            self.receiver.get_client().settle_invoice(
                {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
            )
            self.wait_invoice_state(
                self.receiver, self.payment_hash, "Paid", timeout=120
            )
            self.assert_payment_success(self.relay)
            assert self.settlement.find_spending_transaction(chain["outpoint"]) is None

            # 2. T 的原数据重启后才恢复上游。
            restart_fiber(self.relay, peers=(self.receiver,))
            self.assert_payment_success(self.relay)
            start_fiber(self.sender, peers=(self.relay,))
            self.assert_payment_success(self.sender)
            wait_for_result(
                "离线上游恢复后一次结算",
                lambda: self.settlement.payment_is_settled(
                    self.upstream_channel, self.payment_hash
                ),
                RESULT_WAIT,
            )
        finally:
            self.node.start_miner()

        # 3. 第二次重启后仍按原始余额验证，而不是把错误新余额当基准。
        self.assert_payment_fully_settled(chain)
        restart_fiber(self.relay, peers=(self.receiver, self.sender))
        restart_fiber(self.sender, peers=(self.relay,))
        self.assert_payment_success(self.sender)
        for edge in (self.upstream_channel, self.split_channels[1]):
            wait_for_result(
                "再次重启无重放扣款",
                lambda e=edge: self.settlement.payment_is_settled(e, self.payment_hash),
                RESULT_WAIT,
            )

    # TEST-MAP: MPP1705-05
    def test_sender_recovers_preimage_only_from_chain(self):
        """
        1. P 无原像时停机，M 强关一条 P–M 后由 R 结算。
        2. 确认原像领取的链上消费，再停 M；P 无 Fiber 对端启动并恢复成功。
        3. 恢复 M，原付款继续成功且全路径金额正确。
        """
        # 1. 原像只在 P 停机后交给 R。
        # 拓扑：sender ==(1,000 CKB × 2, public)==> relay --(3,000 CKB, public)--> receiver
        # 各通道左端出资、右端 0；付款 sender → receiver 为 1,500 CKB，必须拆成两片。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        delay = 0x10000000001  # 1 epoch；用于公开通道参数和到期保护核对。
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        sender_relay_1 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        sender_relay_2 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        relay_receiver = self.open_channel(
            self.relay, self.receiver, 3000 * CKB, 0, 0, 0, other_config=public
        )
        # 快照只查询余额和 funding，不开通道、不发付款。
        sender_relay_1_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_1, commitment_delay_epoch=delay
        )
        sender_relay_2_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay_2, commitment_delay_epoch=delay
        )
        relay_receiver_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver, commitment_delay_epoch=delay
        )
        self.split_channels = [sender_relay_1_before, sender_relay_2_before]
        self.forward_channel = relay_receiver_before
        self.channels = [*self.split_channels, self.forward_channel]
        self.wait_payment_routes(public_channels=3)
        amount = 1500 * CKB
        self.hash_algorithm = "ckb_hash"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = self.receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": False,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        # 付款：sender → relay → receiver；两片，费用上限 0。
        response = self.sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "timeout": hex(1800),
                "max_fee_amount": "0x0",
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount)
        self.assert_no_preimage(self.sender)
        self.sender.stop()
        self.relay.get_client().shutdown_channel(
            {"channel_id": self.split_channels[0]["channel_id"], "force": True}
        )
        chain = self.track_closed_channel(self.split_channels[0])
        self.receiver.get_client().settle_invoice(
            {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
        )
        self.wait_invoice_state(self.receiver, self.payment_hash, "Paid", timeout=120)

        # 2. 先证明原像已实际用于原 TLC 领取，再隔离 P 的唯一对端。
        self.wait_for_chain_settlement(chain, claimed_only=True)
        assert chain["claimed"]
        self.relay.stop()
        # R 也暂时离线，避免已持久化的 gossip 地址自动接入 P。
        self.receiver.stop()
        start_fiber(self.sender)
        self.assert_payment_success(self.sender, isolated=True)
        assert self.sender.get_client().list_peers()["peers"] == []

        # 3. 重连仅负责剩余结算，不作为原像来源证明。
        start_fiber(self.receiver)
        start_fiber(self.relay, peers=(self.sender, self.receiver))
        self.assert_payment_fully_settled(chain)

    # TEST-MAP: MPP1705-13
    def test_trampoline_chain_preimage_then_offline_upstream(self):
        """
        1. P/T 都无原像时停机；R 强关一片并结算，证明实际链上原像领取。
        2. 停 R，T 无 Fiber 对端启动，从首次 node_info 后 420 秒内恢复正确成功。
        3. R 仍停机时只恢复 P，上游开放通道只结算一次，再恢复 R 核对全部资金。
        """
        # 1. 冻结 U=A+F，原像未交给任意节点前停止 P/T。
        # 拓扑：sender --(3,000 CKB, public)--> relay ==(1,000 CKB × 2, private)==> receiver
        # 各通道左端出资、右端 0；付款 sender → receiver 为 1,500 CKB，必须拆成两片。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        delay = 0x10000000001  # 1 epoch；用于公开通道参数和到期保护核对。
        public = {"public": True, "commitment_delay_epoch": hex(delay)}
        private = {"public": False, "commitment_delay_epoch": hex(delay)}
        sender_relay = self.open_channel(
            self.sender, self.relay, 3000 * CKB, 0, 0, 0, other_config=public
        )
        relay_receiver_1 = self.open_channel(
            self.relay, self.receiver, 1000 * CKB, 0, 0, 1000, other_config=private
        )
        relay_receiver_2 = self.open_channel(
            self.relay, self.receiver, 1000 * CKB, 0, 0, 1000, other_config=private
        )
        # 快照只查询余额和 funding，不开通道、不发付款。
        sender_relay_before = self.settlement.snapshot_channel(
            self.sender, self.relay, sender_relay, commitment_delay_epoch=delay
        )
        relay_receiver_1_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver_1, commitment_delay_epoch=delay
        )
        relay_receiver_2_before = self.settlement.snapshot_channel(
            self.relay, self.receiver, relay_receiver_2, commitment_delay_epoch=delay
        )
        self.upstream_channel = sender_relay_before
        self.split_channels = [relay_receiver_1_before, relay_receiver_2_before]
        self.channels = [self.upstream_channel, *self.split_channels]
        self.wait_payment_routes(public_channels=1, trampoline=self.relay)
        amount = 1500 * CKB
        self.hash_algorithm = "ckb_hash"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = self.receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": True,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        # 付款：sender → relay（trampoline）→ receiver；两片，费用上限 15 CKB。
        response = self.sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": hex(2),
                "timeout": hex(1800),
                "max_fee_amount": hex(amount // 100),
                "tlc_expiry_limit": hex(172_800_000),
                "trampoline_hops": [self.relay.get_pubkey()],
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount, upstream_channel=self.upstream_channel)
        self.assert_no_preimage(self.sender)
        self.assert_no_preimage(self.relay)
        self.sender.stop()
        self.relay.stop()
        self.receiver.get_client().shutdown_channel(
            {"channel_id": self.split_channels[0]["channel_id"], "force": True}
        )
        chain = self.track_closed_channel(self.split_channels[0])
        # 对端全部离线时 Paid 可能要等实际领取；先登记原像并推进链。
        self.receiver.get_client().settle_invoice(
            {"payment_hash": self.payment_hash, "payment_preimage": self.preimage}
        )
        self.wait_for_chain_settlement(chain, claimed_only=True)
        assert chain["claimed"]

        # 2. 隔离来源阶段禁止 Fiber 重连，也不向 T 调用提供原像的 RPC。
        self.receiver.stop()
        started = start_fiber(self.relay)
        self.assert_payment_success(
            self.relay,
            isolated=True,
            timeout=RESULT_WAIT - (time.monotonic() - started),
        )
        rows = self.settlement.assert_channel_open(
            self.upstream_channel, offline=(self.sender,)
        )
        assert int(rows[0]["received_tlc_balance"], 16) == self.upstream_channel["sent"]
        assert {
            (t["id"], t["amount"])
            for t in rows[0]["pending_tlcs"]
            if t["payment_hash"] == self.payment_hash
        } == {(t["id"], t["amount"]) for t in self.upstream_channel["tlcs"]}
        self.assert_expiry_margin(2 * RESULT_WAIT)

        # 3. R 离线时上游已领取，随后才恢复剩余下游。
        start_fiber(self.sender, peers=(self.relay,))
        self.assert_payment_success(self.sender)
        wait_for_result(
            "R 离线时上游结清",
            lambda: self.settlement.payment_is_settled(
                self.upstream_channel, self.payment_hash
            ),
            RESULT_WAIT,
        )
        assert {p["pubkey"] for p in self.relay.get_client().list_peers()["peers"]} == {
            self.sender.get_pubkey()
        }
        start_fiber(self.receiver, peers=(self.relay,))
        self.assert_payment_fully_settled(chain)


class TestMppUpgrade(MppFixture):
    fiber_version = FiberConfigPath.V0101_DEV
    tmp_path_name = "tmp/mpp-upgrade-closed"
    ckb_rpc_port, ckb_p2p_port = 39114, 39125
    fiber1_rpc_port, fiber1_p2p_port = 39228, 39227
    fiber2_rpc_port, fiber2_p2p_port = 39229, 39230
    extra_fiber_rpc_port, extra_fiber_p2p_port = 39251, 39402

    @classmethod
    def setup_class(cls):
        # 时钟只随本用例的 CKB、矿工及前后两版 Fiber 进程走，不改宿主机时间。
        cls.virtual_clock_library = resolve_faketime_library()
        super().setup_class()

    # TEST-MAP: MPP1705-10
    def test_upgrade_partial_success_and_paginated_queries(self):
        """
        1. 用 v0.10.1 建四条 V2 通道，完成成功和取消两笔对照付款，记录各方本金。
        2. 经中继锁入 1,500 CKB 两片付款，另在对照通道锁入 1 CKB；此时都不交原像。
        3. 强关全部通道，冻结在原承诺已确认、TLC 尚未结算的窗口，四节点经预检原地升级至 CURRENT_DEV。
        4. 只向原收款方交出两片付款的原像；另一笔推进集群时钟至到期，逐条验明领取、退款和钱包净额。
        5. 单笔查询和逐页列表必须与四笔原付款及其链上结果一致。
        """
        # 1. sender ==(1,000 CKB × 2)==> relay --3,000--> receiver；
        #    sender --200--> control。四条均为公开 CKB 通道，左端出资，转发费为零。
        self.sender, self.relay = self.fiber1, self.fiber2
        self.receiver = self.start_new_fiber(
            self.generate_account(20000), fiber_version=self.fiber_version
        )
        control = self.start_new_fiber(
            self.generate_account(10000), fiber_version=self.fiber_version
        )
        peers = (self.sender, self.relay, self.receiver, control)
        pubkeys = {}
        for peer in peers:
            info = peer.get_client().node_info()
            assert any("CHANNEL_V2" in f for f in info["features"])
            pubkeys[peer] = info["pubkey"]
        sender, receiver, control_rpc = (
            p.get_client() for p in (self.sender, self.receiver, control)
        )
        delay = 0x10000000001  # 1 epoch
        public = {
            "public": True,
            "commitment_delay_epoch": hex(delay),
            "tlc_expiry_delta": hex(14_400_000),
        }
        upstream1 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        upstream2 = self.open_channel(
            self.sender, self.relay, 1000 * CKB, 0, 0, 0, other_config=public
        )
        downstream = self.open_channel(
            self.relay, self.receiver, 3000 * CKB, 0, 0, 0, other_config=public
        )
        direct = self.open_channel(
            self.sender, control, 200 * CKB, 0, 0, 0, other_config=public
        )
        self.wait_payment_routes(public_channels=4)
        ok_hash = sender.send_payment(
            {
                "target_pubkey": control.get_pubkey(),
                "amount": hex(CKB),
                "keysend": True,
            }
        )["payment_hash"]
        self.wait_payment_state(self.sender, ok_hash, "Success", timeout=120)
        ok_preimage = sender.get_payment({"payment_hash": ok_hash})["payment_preimage"]
        assert ok_preimage
        cancelled_hash = calculate_payment_hash(
            self.generate_random_preimage(), "ckb_hash"
        )
        cancelled = control_rpc.new_invoice(
            {
                "amount": hex(CKB),
                "currency": "Fibd",
                "payment_hash": cancelled_hash,
                "hash_algorithm": "ckb_hash",
            }
        )
        sender.send_payment({"invoice": cancelled["invoice_address"]})
        self.wait_invoice_state(control, cancelled_hash, "Received", timeout=120)
        control_rpc.cancel_invoice({"payment_hash": cancelled_hash})
        self.wait_payment_state(
            self.sender, cancelled_hash, "Failed", timeout=RESULT_WAIT
        )
        for peer in (self.sender, control):
            self.wait_channel_tlcs_settled(peer, direct, timeout=120)

        snapshot = self.settlement.snapshot_channel
        self.split_channels = [
            snapshot(self.sender, self.relay, channel_id, commitment_delay_epoch=delay)
            for channel_id in (upstream1, upstream2)
        ]
        self.forward_channel = snapshot(
            self.relay, self.receiver, downstream, commitment_delay_epoch=delay
        )
        self.channels = [*self.split_channels, self.forward_channel]
        refund_channel = snapshot(
            self.sender, control, direct, commitment_delay_epoch=delay
        )
        channels = [*self.channels, refund_channel]
        wallets = {peer: self.get_fiber_balance(peer)["chain"]["ckb"] for peer in peers}
        locks = {peer: self.get_account_script(peer.account_private) for peer in peers}

        # 2. 两笔独立的 hold 发票：退款发票永不提交原像，MPP 原像只留在测试端。
        refund_hash = calculate_payment_hash(
            self.generate_random_preimage(), "ckb_hash"
        )
        held = control_rpc.new_invoice(
            {
                "amount": hex(CKB),
                "currency": "Fibd",
                "hash_algorithm": "ckb_hash",
                "payment_hash": refund_hash,
                "final_expiry_delta": hex(14_400_000),
            }
        )
        refund = sender.send_payment(
            {
                "invoice": held["invoice_address"],
                "max_parts": "0x1",
                "timeout": hex(6 * 3600),
            }
        )
        assert refund["payment_hash"] == refund_hash
        self.wait_invoice_state(control, refund_hash, "Received", timeout=120)
        self.settlement.record_committed_tlcs(refund_channel, refund_hash)
        assert len(refund_channel["tlcs"]) == 1 and refund_channel["sent"] == CKB
        held_payment = sender.get_payment({"payment_hash": refund_hash})
        assert (
            held_payment["status"] == "Inflight"
            and held_payment.get("payment_preimage") is None
        )

        amount = 1500 * CKB
        self.hash_algorithm = "ckb_hash"
        self.preimage = self.generate_random_preimage()
        self.payment_hash = calculate_payment_hash(self.preimage, self.hash_algorithm)
        invoice = receiver.new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "payment_hash": self.payment_hash,
                "hash_algorithm": self.hash_algorithm,
                "allow_mpp": True,
                "allow_trampoline_routing": False,
                "expiry": hex(86400),
                "final_expiry_delta": hex(43_200_000),
            }
        )
        response = sender.send_payment(
            {
                "invoice": invoice["invoice_address"],
                "max_parts": "0x2",
                "timeout": hex(1800),
                "max_fee_amount": "0x0",
                "tlc_expiry_limit": hex(172_800_000),
            }
        )
        assert response["payment_hash"] == self.payment_hash
        self.wait_mpp_committed(amount)
        assert all(len(edge["tlcs"]) == 1 for edge in self.split_channels)
        assert sorted(
            int(t["amount"], 16) for t in self.forward_channel["tlcs"]
        ) == sorted(edge["sent"] for edge in self.split_channels)

        # 3. 所有承诺均取自两端已提交原 TLC 的快照。关闭交易必须消费对应的原 funding。
        ckb = self.node.getClient()
        for edge in channels:
            row = get_channel(edge["left"], edge["channel_id"])
            edge["signed"] = row["latest_commitment_transaction_hash"]
            assert edge["signed"]
        self.node.stop_miner()
        try:
            for edge in channels:
                edge["left"].get_client().shutdown_channel(
                    {"channel_id": edge["channel_id"], "force": True}
                )

            # 先让四笔强关都进池，再只出到承诺获确认，避免早关闭的通道先被旧版结算。
            def all_closures_in_pool():
                inputs = self._pool_inputs()
                return all(edge["funding"] in inputs for edge in channels)

            wait_for_result("四个原 funding 均已广播强关", all_closures_in_pool)

            def confirm_closures():
                ckb.generate_block()
                return all(
                    self.settlement.find_spending_transaction(edge["funding"])
                    for edge in channels
                )

            wait_for_result("四笔强关交易均已上链", confirm_closures)
            for _ in range(4):  # Fiber 等待 commitment 的后续确认。
                ckb.generate_block()
            for edge in channels:
                chain = self.settlement.track_commitment(
                    edge["funding"], [locks[edge["left"]], locks[edge["right"]]]
                )
                packed = ckb.get_transaction(chain["outpoint"]["tx_hash"], "0x0")[
                    "transaction"
                ]
                assert commitment_hash_without_deps(packed) == edge["signed"]
                assert chain["version"] == "v1"  # 完整哈希的锁编码，不是通道协议版本。
                edge["chain"] = chain
            wait_for_result(
                "四条强关通道两端均进入 WAITING_ONCHAIN_SETTLEMENT",
                lambda: all(
                    "WAITING_ONCHAIN_SETTLEMENT"
                    in get_channel(peer, edge["channel_id"])["state"].get(
                        "state_flags", ""
                    )
                    for edge in channels
                    for peer in (edge["left"], edge["right"])
                ),
                timeout=RESULT_WAIT,
            )
            for peer in peers:
                peer.stop()
            # 旧节点均已停止，不会在检查与启动新版之间替新版广播领取或退款。
            spent_in_pool = self._pool_inputs()
            for edge in channels:
                point = edge["chain"]["outpoint"]
                assert (
                    point not in spent_in_pool
                    and ckb.get_live_cell(point["index"], point["tx_hash"], False)[
                        "status"
                    ]
                    == "live"
                ), point
                assert all(
                    int(t["expiry"], 16) > self.cluster_clock.now_ms()
                    for t in edge["tlcs"]
                )
            with tempfile.TemporaryDirectory(prefix="mpp-upgrade-") as backup:
                back_up_stopped_fibers(peers, backup)
                for peer in peers:
                    mig_log = migrate_stopped_store(peer, FiberConfigPath.CURRENT_DEV)
                    assert b"20260925120000" in mig_log, mig_log[-3000:]
                    assert b"Migration complete" in mig_log, mig_log[-3000:]
                    assert peer.get_pubkey() == pubkeys[peer]
                # 4. 链仍暂停；不重付、不重开通道，只在此时向原发票交出 MPP 原像。
                receiver.settle_invoice(
                    {
                        "payment_hash": self.payment_hash,
                        "payment_preimage": self.preimage,
                    }
                )
        finally:
            self.node.start_miner()

        self.settlement.wait_commitments_spent(
            [edge["chain"] for edge in self.channels]
        )
        for edge in self.channels:
            self.settlement.assert_outbound_tlc_payouts(
                edge["chain"], edge["tlcs"], self.preimage
            )
        self.assert_payment_success(self.sender)

        # MPP 全部领取后才跨过独立持单的到期点，仅调本集群时钟；链上证据仍是必要条件。
        expiry = int(refund_channel["tlcs"][0]["expiry"], 16)
        assert self.cluster_clock.now_ms() < expiry
        assert int(ckb.get_block_median_time(ckb.get_tip_header()["hash"]), 16) < expiry
        self.cluster_clock.advance_to_ms(expiry + 1000)
        ckb.generate_epochs("0x1", wait_time=0)
        wait_for_result(
            "CKB 中位时间达到原持单到期点",
            lambda: int(ckb.get_block_median_time(ckb.get_tip_header()["hash"]), 16)
            >= expiry,
        )
        self.settlement.wait_commitments_spent([refund_channel["chain"]])
        self.settlement.assert_outbound_tlc_payouts(
            refund_channel["chain"], refund_channel["tlcs"], None
        )
        self.wait_payment_state(self.sender, refund_hash, "Failed", timeout=RESULT_WAIT)
        for edge in channels:
            chain = edge["chain"]
            moved = 0 if edge is refund_channel else edge["sent"]
            fees = self.settlement.settlement_fees_by_owner(chain)
            principal = [
                int(row["local_balance"], 16) + DEFAULT_MIN_DEPOSIT_CKB
                for row in edge["before"]
            ]
            assert (
                sum(principal) == chain["funding"]
                and 0 <= sum(fees) == chain["fee"] < CKB // 100
            )
            payouts = [principal[0] - moved - fees[0], principal[1] + moved - fees[1]]
            assert chain["net"] == payouts, (edge["channel_id"], chain["net"], payouts)
            for peer, payout in zip((edge["left"], edge["right"]), payouts):
                wallets[peer] += payout
        wait_for_result(
            "四个钱包净额与原 TLC 的领取、退款及各方链费一致",
            lambda: all(
                self.get_fiber_balance(p)["chain"]["ckb"] == expected
                for p, expected in wallets.items()
            ),
            120,
        )

        # 5. 不以列表替代资金证据；四个独立 hash 的单笔、过滤及完整分页均要一致。
        expected = {
            ok_hash: "Success",
            cancelled_hash: "Failed",
            self.payment_hash: "Success",
            refund_hash: "Failed",
        }
        preimages = {ok_hash: ok_preimage, self.payment_hash: self.preimage}
        assert len(expected) == 4
        all_rows = self._pages()
        assert set(all_rows) == set(expected)
        for status in ("Success", "Failed", "Created", "Inflight"):
            filtered = self._pages(status)
            assert set(filtered) == {
                h for h, state in expected.items() if state == status
            }
            for h, listed in filtered.items():
                single = sender.get_payment({"payment_hash": h})
                for row in (single, listed, all_rows[h]):
                    assert row["payment_hash"] == h and row["status"] == status, row
                    assert row.get("payment_preimage") == preimages.get(h), row

    def _pool_inputs(self):
        ckb = self.node.getClient()
        pool = ckb.get_raw_tx_pool()
        return [
            inp["previous_output"]
            for h in (*pool["pending"], *pool["proposed"])
            for inp in ckb.get_transaction(h)["transaction"]["inputs"]
        ]

    def _pages(self, status=None):
        cursor, seen_cursors, rows = None, set(), {}
        for _ in range(20):
            request = {"limit": "0x1"}
            if status is not None:
                request["statuses"] = [status]
            if cursor is not None:
                request["after"] = cursor
            page = self.sender.get_client().list_payments(request)
            entries = page["payments"]
            if not entries:
                return rows
            assert len(entries) == 1
            row = entries[0]
            assert row["payment_hash"] not in rows, page
            if status:
                assert row["status"] == status
            rows[row["payment_hash"]] = row
            cursor = page["last_cursor"]
            if cursor is None:
                return rows
            assert cursor not in seen_cursors
            seen_cursors.add(cursor)
        raise AssertionError("分页未在固定上限内结束")
