"""PR #1721: list_payments filters by effective payment status (adapted for nervosnetwork/fiber#1945)."""

import hashlib
import time

from framework.basic_fiber import FiberTest


class TestListPayments(FiberTest):

    # TEST-MAP: PR1721-01
    def test_held_payment_filters_by_effective_status(self):
        """
        1. 建立通道，用自选原像计算付款哈希并创建持单发票。
        2. 付款后等待收款方 Received、发送方 Inflight，保持原像未提交。
        3. 查询 Inflight 与 Created 列表，核对付款归属、返回状态和游标。
        """
        # 1. 创建持单发票：只提供哈希，不把原像交给收款方。
        self.open_channel(self.fiber1, self.fiber2, 500 * 100000000, 0)
        preimage = "0x" + "17" * 32
        payment_hash = "0x" + hashlib.sha256(bytes.fromhex(preimage[2:])).hexdigest()
        invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(100000000),
                "currency": "Fibd",
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
                "final_expiry_delta": hex(16 * 60 * 60 * 1000),
                "expiry": hex(3600),
            }
        )

        # 2. 接收端 Received 是持单前提，get_payment 仅作状态一致性对照。
        payment = self.fiber1.get_client().send_payment(
            {"invoice": invoice["invoice_address"]}
        )
        assert payment["payment_hash"] == payment_hash
        self.wait_invoice_state(self.fiber2, payment_hash, "Received", 120, 1)
        self.wait_payment_state(self.fiber1, payment_hash, "Inflight", 120)

        # 3. 同时读取两个过滤结果，再断言；失败日志保留完整的状态分歧。
        inflight = self.fiber1.get_client().list_payments(
            {"statuses": ["Inflight"], "limit": hex(16)}
        )
        created = self.fiber1.get_client().list_payments(
            {"statuses": ["Created"], "limit": hex(16)}
        )
        assert (
            self.fiber2.get_client().get_invoice({"payment_hash": payment_hash})[
                "status"
            ]
            == "Received"
        )
        self.logger.info(
            "PR1721-01 held hash=%s; Inflight=%s; Created=%s",
            payment_hash,
            inflight,
            created,
        )
        assert [p["payment_hash"] for p in inflight["payments"]] == [payment_hash]
        assert inflight["payments"][0]["status"] == "Inflight"
        assert inflight["last_cursor"] is None
        assert created["payments"] == []
        assert created["last_cursor"] is None

    # TEST-MAP: PR1721-02
    # TEST-MAP: PR1721-03
    # TEST-MAP: PR1721-04
    def test_effective_status_filter_pagination_and_settlement(self):
        """
        1. 建立通道，准备按哈希顺序交错的三笔持单与两笔普通付款。
        2. 逐笔付款，确认持单 Received / Inflight、普通付款 Paid / Success。
        3. 检查各状态筛选及无过滤列表与实际付款状态一致。
        4. 用 limit 和 after 遍历 Inflight，检查跨状态分页无遗漏或重复。
        5. 用 Success 的哈希作游标，检查排他分页仍返回其后的 Inflight。
        6. 结算一笔持单，检查它从 Inflight 列表移入 Success 列表。
        """
        # 1. 建立通道；自行计算哈希，使两种状态在存储键顺序中交错。
        self.open_channel(self.fiber1, self.fiber2, 500 * 100000000, 0)
        planned_payments = []
        for tag in range(1, 6):
            preimage = "0x" + f"{tag:02x}" * 32
            payment_hash = (
                "0x"
                + hashlib.sha256(bytes.fromhex(preimage.removeprefix("0x"))).hexdigest()
            )
            planned_payments.append((payment_hash, preimage))
        planned_payments.sort()
        assert len({payment_hash for payment_hash, _ in planned_payments}) == 5

        hold_hashes = [planned_payments[i][0] for i in (0, 2, 4)]
        success_hashes = [planned_payments[i][0] for i in (1, 3)]
        expected_statuses = {
            payment_hash: "Inflight" if i % 2 == 0 else "Success"
            for i, (payment_hash, _) in enumerate(planned_payments)
        }

        # 2. 持单只提供哈希，普通发票只提供原像；逐笔等待实际状态。
        for i, (payment_hash, preimage) in enumerate(planned_payments):
            invoice_params = {
                "amount": hex(1 * 100000000),
                "currency": "Fibd",
                "hash_algorithm": "sha256",
                "final_expiry_delta": hex(16 * 60 * 60 * 1000),
                "expiry": hex(3600),
            }
            if i % 2 == 0:
                invoice_params["payment_hash"] = payment_hash
            else:
                invoice_params["payment_preimage"] = preimage
            invoice = self.fiber2.get_client().new_invoice(invoice_params)
            payment = self.fiber1.get_client().send_payment(
                {"invoice": invoice["invoice_address"]}
            )
            assert payment["payment_hash"] == payment_hash
            if i % 2 == 0:
                self.wait_invoice_state(self.fiber2, payment_hash, "Received", 120, 1)
                self.wait_payment_state(self.fiber1, payment_hash, "Inflight", 120)
            else:
                self.wait_invoice_state(self.fiber2, payment_hash, "Paid", 120, 1)
                self.wait_payment_state(self.fiber1, payment_hash, "Success", 120)
            time.sleep(0.02)

        # 3. 预先分组决定期望集合，get_payment 只作一致性对照；order="asc" 按创建顺序核对。
        for payment_hash, expected_status in expected_statuses.items():
            detail = self.fiber1.get_client().get_payment(
                {"payment_hash": payment_hash}
            )
            assert detail["status"] == expected_status

        inflight = self.fiber1.get_client().list_payments(
            {"statuses": ["Inflight"], "order": "asc"}
        )
        assert [p["payment_hash"] for p in inflight["payments"]] == hold_hashes
        assert all(p["status"] == "Inflight" for p in inflight["payments"])
        assert inflight["last_cursor"] is None

        created = self.fiber1.get_client().list_payments(
            {"statuses": ["Created"], "order": "asc"}
        )
        assert created["payments"] == []
        assert created["last_cursor"] is None

        success = self.fiber1.get_client().list_payments(
            {"statuses": ["Success"], "order": "asc"}
        )
        assert [
            p["payment_hash"] for p in success["payments"]
        ] == success_hashes, f"expected Success hashes {success_hashes}, got {success}"
        assert all(p["status"] == "Success" for p in success["payments"])
        assert success["last_cursor"] is None

        all_payments = self.fiber1.get_client().list_payments({"order": "asc"})
        assert [p["payment_hash"] for p in all_payments["payments"]] == [
            payment_hash for payment_hash, _ in planned_payments
        ]
        assert all(
            p["status"] == expected_statuses[p["payment_hash"]]
            for p in all_payments["payments"]
        )
        assert all_payments["last_cursor"] is None

        # 4. 第一页跨过 Success，第二页取到最后一笔 Inflight 并直接收口为 None。
        page1 = self.fiber1.get_client().list_payments(
            {"statuses": ["Inflight"], "order": "asc", "limit": hex(2)}
        )
        assert [p["payment_hash"] for p in page1["payments"]] == hold_hashes[:2]
        assert all(p["status"] == "Inflight" for p in page1["payments"])
        assert isinstance(page1["last_cursor"], str) and page1[
            "last_cursor"
        ].startswith("0x")

        page2 = self.fiber1.get_client().list_payments(
            {
                "statuses": ["Inflight"],
                "order": "asc",
                "limit": hex(2),
                "after": page1["last_cursor"],
            }
        )
        assert [p["payment_hash"] for p in page2["payments"]] == hold_hashes[2:]
        assert all(p["status"] == "Inflight" for p in page2["payments"])
        assert page2["last_cursor"] is None
        assert [
            p["payment_hash"] for p in page1["payments"] + page2["payments"]
        ] == hold_hashes

        # 5. 游标指向不匹配的 Success 记录（取自全量第 4 条），也必须返回其后的 Inflight。
        prefix_four = self.fiber1.get_client().list_payments(
            {"order": "asc", "limit": hex(4)}
        )
        assert prefix_four["payments"][-1]["payment_hash"] == success_hashes[-1]
        assert prefix_four["last_cursor"] is not None
        after_success = self.fiber1.get_client().list_payments(
            {
                "statuses": ["Inflight"],
                "order": "asc",
                "limit": hex(2),
                "after": prefix_four["last_cursor"],
            }
        )
        assert [p["payment_hash"] for p in after_success["payments"]] == [
            hold_hashes[-1]
        ]
        assert after_success["payments"][0]["status"] == "Inflight"
        assert after_success["last_cursor"] is None

        # 6. 结算中间持单并等待终态，再核对全部列表中的状态迁移。
        settled_hash, settled_preimage = planned_payments[2]
        self.fiber2.get_client().settle_invoice(
            {"payment_hash": settled_hash, "payment_preimage": settled_preimage}
        )
        self.wait_invoice_state(self.fiber2, settled_hash, "Paid", 120, 1)
        self.wait_payment_state(self.fiber1, settled_hash, "Success", 120)
        assert (
            self.fiber1.get_client().get_payment({"payment_hash": settled_hash})[
                "status"
            ]
            == "Success"
        )
        expected_statuses[settled_hash] = "Success"

        inflight_after = self.fiber1.get_client().list_payments(
            {"statuses": ["Inflight"], "order": "asc"}
        )
        assert [p["payment_hash"] for p in inflight_after["payments"]] == [
            hold_hashes[0],
            hold_hashes[2],
        ]
        assert all(p["status"] == "Inflight" for p in inflight_after["payments"])

        success_after = self.fiber1.get_client().list_payments(
            {"statuses": ["Success"], "order": "asc"}
        )
        assert [p["payment_hash"] for p in success_after["payments"]] == [
            planned_payments[1][0],
            planned_payments[2][0],
            planned_payments[3][0],
        ]
        assert all(p["status"] == "Success" for p in success_after["payments"])

        created_after = self.fiber1.get_client().list_payments(
            {"statuses": ["Created"], "order": "asc"}
        )
        assert created_after["payments"] == []
        assert created_after["last_cursor"] is None

        all_after = self.fiber1.get_client().list_payments({"order": "asc"})
        assert [p["payment_hash"] for p in all_after["payments"]] == [
            payment_hash for payment_hash, _ in planned_payments
        ]
        assert all(
            p["status"] == expected_statuses[p["payment_hash"]]
            for p in all_after["payments"]
        )
