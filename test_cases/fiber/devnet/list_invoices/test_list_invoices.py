"""nervosnetwork/fiber#1892 / nervosnetwork/fiber#1882: list_invoices RPC 长期黑盒回归。"""

import socket
import time

import pytest
import requests

from framework.basic_fiber import FiberTest
from framework.basic_share_fiber import SharedFiberTest
from framework.helper.fiber_ops import (
    calculate_payment_hash,
    get_channel,
    start_fiber,
)

CKB = 100_000_000
HOLD_FINAL_EXPIRY_DELTA = 16 * 60 * 60 * 1000
U128_MAX_HEX = "0xffffffffffffffffffffffffffffffff"
U64_MAX_HEX = "0xffffffffffffffff"
ZERO_HASH = "0x" + "00" * 32
MAX_HASH = "0x" + "ff" * 32


def _seq_hash(index: int) -> str:
    """生成严格按编号递增字节序排列的 32 字节测试付款哈希。"""
    return "0x" + f"{index:08x}" + "00" * 28


def _wait_p2p_port_bindable(fiber, timeout=75):
    """等待待重启节点的 P2P 监听端口彻底退出 TIME_WAIT 并可重新绑定。"""
    p2p_port = int(fiber.fiber_config["fiber_listening_addr"].rsplit("/", 1)[-1])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", p2p_port))
                return
            except OSError:
                pass
        time.sleep(0.5)
    raise TimeoutError(f"P2P port {p2p_port} not bindable within {timeout}s")


def _raw_list_invoices(url: str, params) -> dict:
    response = requests.post(
        url,
        headers={"content-type": "application/json"},
        json={
            "id": 1,
            "jsonrpc": "2.0",
            "method": "list_invoices",
            "params": params,
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


class TestListInvoicesShared(SharedFiberTest):
    """共享单通道拓扑验证状态筛选、惰性过期、时间边界与非法参数校验。

    每条用例均通过独立时间戳窗口或显式自算哈希隔离断言，支持单跑、正序与反序执行。
    """

    def setUp(self):
        if getattr(TestListInvoicesShared, "_channel_inited", False):
            return
        # 拓扑：fiber1 --(500 CKB, 公开)--> fiber2
        self.open_channel(
            self.fiber1,
            self.fiber2,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        TestListInvoicesShared._channel_inited = True

    # TEST-MAP: INV-LIST-01
    def test_list_invoices_all_statuses_and_get_invoice_parity(self):
        """
        1. 在共享通道 fiber1 -> fiber2 上，由收款方 fiber2 乱序创建覆盖全部 5 种状态的 6 张发票。
        2. 完成对应付款、持单接收、取消及过期等待，确认各发票达到各自预期状态。
        3. 在本用例独立时间窗口内调用无过滤、单状态、多状态与重复状态 list_invoices，核对升序排列、集合准确及与 get_invoice 逐字段一致。
        """
        # 1. 拓扑：fiber1 --(500 CKB, 公开)--> fiber2；独立时间隔离后乱序创建 6 张覆盖全 5 态的发票。
        time.sleep(0.05)
        payee = self.fiber2.get_client()
        payer = self.fiber1.get_client()

        pre_open_normal = self.generate_random_preimage()
        hash_open_normal = calculate_payment_hash(pre_open_normal, "sha256")
        inv_open_normal = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-01 open normal",
                "expiry": hex(3600),
                "payment_preimage": pre_open_normal,
                "hash_algorithm": "sha256",
            }
        )

        pre_open_hold = self.generate_random_preimage()
        hash_open_hold = calculate_payment_hash(pre_open_hold, "sha256")
        inv_open_hold = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-01 open hold",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hash_open_hold,
                "hash_algorithm": "sha256",
            }
        )

        pre_expired = self.generate_random_preimage()
        hash_expired = calculate_payment_hash(pre_expired, "sha256")
        inv_expired = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-01 expired",
                "expiry": hex(1),
                "payment_preimage": pre_expired,
                "hash_algorithm": "sha256",
            }
        )

        pre_received = self.generate_random_preimage()
        hash_received = calculate_payment_hash(pre_received, "sha256")
        inv_received = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-01 received hold",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hash_received,
                "hash_algorithm": "sha256",
            }
        )

        pre_paid = self.generate_random_preimage()
        hash_paid = calculate_payment_hash(pre_paid, "sha256")
        inv_paid = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-01 paid",
                "expiry": hex(3600),
                "payment_preimage": pre_paid,
                "hash_algorithm": "sha256",
            }
        )

        pre_cancelled = self.generate_random_preimage()
        hash_cancelled = calculate_payment_hash(pre_cancelled, "sha256")
        inv_cancelled = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-01 cancelled",
                "expiry": hex(3600),
                "payment_preimage": pre_cancelled,
                "hash_algorithm": "sha256",
            }
        )

        created_invoices = [
            inv_open_normal,
            inv_open_hold,
            inv_expired,
            inv_received,
            inv_paid,
            inv_cancelled,
        ]
        timestamps = [
            int(inv["invoice"]["data"]["timestamp"], 16) for inv in created_invoices
        ]
        win_start, win_end = min(timestamps), max(timestamps)
        time.sleep(0.05)

        # 2. 推进各发票到目标状态：持单付款至 Received、普通付款至 Paid、取消 Cancelled、等待过期 Expired。
        payer.send_payment({"invoice": inv_received["invoice_address"]})
        self.wait_invoice_state(self.fiber2, hash_received, "Received", 120, 1)

        payer.send_payment({"invoice": inv_paid["invoice_address"]})
        self.wait_invoice_state(self.fiber2, hash_paid, "Paid", 120, 1)
        self.wait_payment_state(self.fiber1, hash_paid, "Success", 120)

        payee.cancel_invoice({"payment_hash": hash_cancelled})
        self.wait_invoice_state(self.fiber2, hash_cancelled, "Cancelled", 30, 1)

        self.wait_invoice_state(self.fiber2, hash_expired, "Expired", 15, 0.5)

        expected_statuses = {
            hash_open_normal: "Open",
            hash_open_hold: "Open",
            hash_expired: "Expired",
            hash_received: "Received",
            hash_paid: "Paid",
            hash_cancelled: "Cancelled",
        }
        window = {
            "created_at_start": hex(win_start),
            "created_at_end": hex(win_end),
            "limit": hex(50),
        }

        # 3. 核对窗口内全量、全库无过滤包含、各单状态、多状态及重复状态筛选与 get_invoice 逐字段一致。
        all_in_window = payee.list_invoices(window)
        assert all_in_window["last_cursor"] is None, all_in_window
        got_hashes = [
            item["invoice"]["data"]["payment_hash"]
            for item in all_in_window["invoices"]
        ]
        assert got_hashes == sorted(expected_statuses.keys())
        for item in all_in_window["invoices"]:
            payment_hash = item["invoice"]["data"]["payment_hash"]
            assert item["status"] == expected_statuses[payment_hash]
            detail = payee.get_invoice({"payment_hash": payment_hash})
            assert item == detail

        unfiltered = payee.list_invoices({"limit": hex(500)})
        unfiltered_hashes = [
            item["invoice"]["data"]["payment_hash"] for item in unfiltered["invoices"]
        ]
        assert unfiltered_hashes == sorted(unfiltered_hashes)
        assert set(expected_statuses.keys()).issubset(set(unfiltered_hashes))

        for status_name in ("Open", "Received", "Paid", "Cancelled", "Expired"):
            expected_group = sorted(
                h for h, st in expected_statuses.items() if st == status_name
            )
            page = payee.list_invoices({**window, "statuses": [status_name]})
            assert page["last_cursor"] is None, page
            assert [
                item["invoice"]["data"]["payment_hash"] for item in page["invoices"]
            ] == expected_group
            assert all(item["status"] == status_name for item in page["invoices"])

        pending_page = payee.list_invoices({**window, "statuses": ["Open", "Received"]})
        assert pending_page["last_cursor"] is None
        assert [
            item["invoice"]["data"]["payment_hash"] for item in pending_page["invoices"]
        ] == sorted([hash_open_normal, hash_open_hold, hash_received])

        dup_page = payee.list_invoices({**window, "statuses": ["Open", "Open"]})
        assert dup_page["last_cursor"] is None
        assert [
            item["invoice"]["data"]["payment_hash"] for item in dup_page["invoices"]
        ] == sorted([hash_open_normal, hash_open_hold])

        # 清理本用例在途持单，释放通道在途槽位。
        payee.cancel_invoice({"payment_hash": hash_received})
        self.wait_invoice_state(self.fiber2, hash_received, "Cancelled", 30, 1)
        self.wait_payment_state(self.fiber1, hash_received, "Failed", 60)

    # TEST-MAP: INV-LIST-02
    def test_list_invoices_lazy_expiry_and_received_hold_past_expiry(self):
        """
        1. 在共享通道 fiber1 -> fiber2 上创建无 expiry 发票、expiry=1s 普通发票与 expiry=2s 持单发票，并在过期前完成持单付款至 Received。
        2. 等待超过两张短过期发票的 expiry 时间。
        3. 分别查询 Open、Expired、Received 与无状态过滤列表，核对无 expiry 保持 Open、超时 Open 惰性转 Expired、已收 TLC 的 Received 仍保持 Received 且与 get_invoice 一致。
        """
        # 1. 拓扑：fiber1 --(500 CKB, 公开)--> fiber2；创建三张不同过期语义的发票。
        time.sleep(0.05)
        payee = self.fiber2.get_client()
        payer = self.fiber1.get_client()

        pre_no_expiry = self.generate_random_preimage()
        hash_no_expiry = calculate_payment_hash(pre_no_expiry, "sha256")
        inv_no_expiry = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-02 no expiry",
                "payment_preimage": pre_no_expiry,
                "hash_algorithm": "sha256",
            }
        )
        assert not any(
            "expiry_time" in attr for attr in inv_no_expiry["invoice"]["data"]["attrs"]
        )

        pre_short_open = self.generate_random_preimage()
        hash_short_open = calculate_payment_hash(pre_short_open, "sha256")
        inv_short_open = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-02 short open",
                "expiry": hex(1),
                "payment_preimage": pre_short_open,
                "hash_algorithm": "sha256",
            }
        )

        pre_short_hold = self.generate_random_preimage()
        hash_short_hold = calculate_payment_hash(pre_short_hold, "sha256")
        inv_short_hold = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-02 short received hold",
                "expiry": hex(3),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hash_short_hold,
                "hash_algorithm": "sha256",
            }
        )

        timestamps = [
            int(inv["invoice"]["data"]["timestamp"], 16)
            for inv in (inv_no_expiry, inv_short_open, inv_short_hold)
        ]
        win_start, win_end = min(timestamps), max(timestamps)
        time.sleep(0.05)

        payer.send_payment({"invoice": inv_short_hold["invoice_address"]})
        self.wait_invoice_state(self.fiber2, hash_short_hold, "Received", 120, 0.5)

        # 2. 等待超过 3s，使两张带 expiry 的发票均越过 timestamp + expiry。
        time.sleep(3.5)

        window = {
            "created_at_start": hex(win_start),
            "created_at_end": hex(win_end),
            "limit": hex(50),
        }

        # 3. 核对 Open 仅含无 expiry 发票、Expired 仅含超时 Open、Received 仍保留超时持单。
        open_page = payee.list_invoices({**window, "statuses": ["Open"]})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in open_page["invoices"]
        ] == [hash_no_expiry]
        assert open_page["last_cursor"] is None

        expired_page = payee.list_invoices({**window, "statuses": ["Expired"]})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in expired_page["invoices"]
        ] == [hash_short_open]
        assert expired_page["invoices"][0]["status"] == "Expired"

        received_page = payee.list_invoices({**window, "statuses": ["Received"]})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in received_page["invoices"]
        ] == [hash_short_hold]
        assert received_page["invoices"][0]["status"] == "Received"
        assert (
            payee.get_invoice({"payment_hash": hash_short_hold})["status"] == "Received"
        )

        all_page = payee.list_invoices(window)
        got_statuses = {
            i["invoice"]["data"]["payment_hash"]: i["status"]
            for i in all_page["invoices"]
        }
        assert got_statuses == {
            hash_no_expiry: "Open",
            hash_short_open: "Expired",
            hash_short_hold: "Received",
        }

        # 清理本用例在途持单，释放通道在途槽位。
        payee.cancel_invoice({"payment_hash": hash_short_hold})
        self.wait_invoice_state(self.fiber2, hash_short_hold, "Cancelled", 30, 1)
        self.wait_payment_state(self.fiber1, hash_short_hold, "Failed", 60)

    # TEST-MAP: INV-LIST-03
    def test_list_invoices_created_at_range_boundaries(self):
        """
        1. 在 fiber2 上按间隔顺序创建 3 张发票（时间戳严格满足 t1 < t2 < t3），其中第 2 张取消为 Cancelled。
        2. 分别以 [t2, t2]、[t1+1, t3-1]、单边 start=t2、单边 end=t2、[0, u128::MAX]、未来区间及组合 statuses 筛选调用 list_invoices。
        3. 断言 Unix 毫秒闭区间语义、单边默认边界、极值兼容及与状态过滤取交集全部准确。
        """
        # 1. 顺序创建 3 张分布在不同毫秒时间戳的发票，将第 2 张设为 Cancelled 以便验证组合筛选。
        time.sleep(0.05)
        payee = self.fiber2.get_client()

        created = []
        for idx in range(3):
            preimage = self.generate_random_preimage()
            payment_hash = calculate_payment_hash(preimage, "sha256")
            inv = payee.new_invoice(
                {
                    "amount": hex((idx + 1) * CKB),
                    "currency": "Fibd",
                    "description": f"list-invoices-03 time-{idx}",
                    "expiry": hex(3600),
                    "payment_preimage": preimage,
                    "hash_algorithm": "sha256",
                }
            )
            ts = int(inv["invoice"]["data"]["timestamp"], 16)
            created.append((payment_hash, ts))
            time.sleep(0.15)

        (h1, t1), (h2, t2), (h3, t3) = created
        assert t1 < t2 < t3, created
        payee.cancel_invoice({"payment_hash": h2})
        self.wait_invoice_state(self.fiber2, h2, "Cancelled", 30, 1)

        # 2. 分别测试单点闭区间、邻近闭区间、单边起止、全范围极值、未来空区间与组合状态筛选。
        exact_t2 = payee.list_invoices(
            {"created_at_start": hex(t2), "created_at_end": hex(t2)}
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in exact_t2["invoices"]] == [
            h2
        ]
        assert exact_t2["last_cursor"] is None

        mid_window = payee.list_invoices(
            {"created_at_start": hex(t1 + 1), "created_at_end": hex(t3 - 1)}
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in mid_window["invoices"]
        ] == [h2]

        start_only = payee.list_invoices(
            {"created_at_start": hex(t2), "limit": hex(500)}
        )
        start_only_hashes = {
            i["invoice"]["data"]["payment_hash"] for i in start_only["invoices"]
        }
        assert {h2, h3}.issubset(start_only_hashes)
        assert h1 not in start_only_hashes

        end_only = payee.list_invoices({"created_at_end": hex(t2), "limit": hex(500)})
        end_only_hashes = {
            i["invoice"]["data"]["payment_hash"] for i in end_only["invoices"]
        }
        assert {h1, h2}.issubset(end_only_hashes)
        assert h3 not in end_only_hashes

        full_range = payee.list_invoices(
            {
                "created_at_start": "0x0",
                "created_at_end": U128_MAX_HEX,
                "limit": hex(500),
            }
        )
        full_hashes = {
            i["invoice"]["data"]["payment_hash"] for i in full_range["invoices"]
        }
        assert {h1, h2, h3}.issubset(full_hashes)

        future = payee.list_invoices({"created_at_start": hex(t3 + 60_000)})
        assert future == {"invoices": [], "last_cursor": None}

        # 3. 核对时间范围与 statuses 取交集：[t1, t3] 内仅 Open 应返回 {h1, h3}，仅 Cancelled 应返回 {h2}。
        open_combo = payee.list_invoices(
            {
                "statuses": ["Open"],
                "created_at_start": hex(t1),
                "created_at_end": hex(t3),
            }
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in open_combo["invoices"]
        ] == sorted([h1, h3])

        cancelled_combo = payee.list_invoices(
            {
                "statuses": ["Cancelled"],
                "created_at_start": hex(t1),
                "created_at_end": hex(t3),
            }
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in cancelled_combo["invoices"]
        ] == [h2]

    # TEST-MAP: INV-LIST-08
    def test_list_invoices_rejects_invalid_params_without_side_effects(self):
        """
        1. 在非 LSP 节点 fiber2 上先创建一张正常基线发票作为健康对照。
        2. 依次发送 limit=0、statuses=[]、start>end、未知状态、非法 after、十进制整数、缺失 params 对象、null params 及非 LSP tenant_id 请求。
        3. 断言每项非法请求返回预期 JSON-RPC 错误码与信息，且随后合法查询仍正常返回基线发票无副作用。
        """
        # 1. 创建基线发票以便在所有负向请求之后验证节点与数据完好。
        payee = self.fiber2.get_client()
        preimage = self.generate_random_preimage()
        baseline_hash = calculate_payment_hash(preimage, "sha256")
        baseline = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-08 baseline",
                "expiry": hex(3600),
                "payment_preimage": preimage,
                "hash_algorithm": "sha256",
            }
        )
        baseline_ts = int(baseline["invoice"]["data"]["timestamp"], 16)

        # 2. 逐项发送非法参数请求并断言精确 JSON-RPC 错误码与错误语义。
        invalid_requests = [
            ([{"limit": "0x0"}], -32000, "limit must be positive"),
            ([{"statuses": []}], -32000, "statuses must not be empty"),
            (
                [{"created_at_start": "0x2", "created_at_end": "0x1"}],
                -32000,
                "created_at_start must not exceed created_at_end",
            ),
            ([{"tenant_id": "tenant-x"}], -32000, "hosted LSP service is not enabled"),
            ([{"statuses": ["UnknownStatus"]}], -32602, "Invalid params"),
            ([{"after": "0x1234"}], -32602, "Invalid params"),
            ([{"limit": 10}], -32602, "Invalid params"),
            ([{"created_at_start": 1000}], -32602, "Invalid params"),
            ([], -32602, "Invalid params"),
            ([None], -32602, "Invalid params"),
        ]
        for raw_params, expected_code, expected_msg in invalid_requests:
            body = _raw_list_invoices(payee.url, raw_params)
            assert "error" in body, f"expected error for {raw_params}, got {body}"
            assert body["error"]["code"] == expected_code, (raw_params, body)
            assert expected_msg in body["error"]["message"], (raw_params, body)

        # 3. 核对负向调用未破坏节点状态，随后合法查询可正常查出基线发票。
        valid = payee.list_invoices(
            {
                "statuses": ["Open"],
                "created_at_start": hex(baseline_ts),
                "created_at_end": hex(baseline_ts),
            }
        )
        assert baseline_hash in [
            i["invoice"]["data"]["payment_hash"] for i in valid["invoices"]
        ]


class TestListInvoicesIsolated(FiberTest):
    """独立空库节点验证默认分页、1,000 条扫描上限、翻页期间突变及持单重启恢复。"""

    # 跨方法单调递增端口偏移，避免 tentacle 0.7.8 关闭 SO_REUSEADDR 后复听同端口触发 TIME_WAIT AddrInUse。
    _port_offset = 100

    def setup_method(self, method):
        offset = TestListInvoicesIsolated._port_offset
        TestListInvoicesIsolated._port_offset += 4
        self.fiber1_rpc_port = FiberTest.fiber1_rpc_port + offset
        self.fiber1_p2p_port = FiberTest.fiber1_p2p_port + offset
        self.fiber2_rpc_port = FiberTest.fiber2_rpc_port + offset
        self.fiber2_p2p_port = FiberTest.fiber2_p2p_port + offset
        super().setup_method(method)

    # TEST-MAP: INV-LIST-04
    def test_list_invoices_default_limit_and_exclusive_after_cursor(self):
        """
        1. 在空库节点 fiber2 上调用 list_invoices({})，确认返回空数组与 last_cursor=null。
        2. 使用确定性递增哈希创建 20 张发票（偶数编号取消为 Cancelled，奇数编号保持 Open）。
        3. 核对默认 limit=15、limit=2 逐页遍历 Open 无重无漏、非匹配 Cancelled 游标排他续翻，以及 after=0x00..00 与 after=0xff..ff 极值行为。
        """
        # 1. 验证空库返回空页与空游标。
        payee = self.fiber2.get_client()
        assert payee.list_invoices({}) == {"invoices": [], "last_cursor": None}

        # 2. 创建 20 张确定性哈希发票，偶数取消，奇数保持 Open。
        all_hashes = [_seq_hash(i) for i in range(1, 21)]
        open_hashes = []
        cancelled_hashes = []
        for idx, payment_hash in enumerate(all_hashes, start=1):
            payee.new_invoice(
                {
                    "amount": "0x1",
                    "currency": "Fibd",
                    "expiry": hex(3600),
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            if idx % 2 == 0:
                payee.cancel_invoice({"payment_hash": payment_hash})
                cancelled_hashes.append(payment_hash)
            else:
                open_hashes.append(payment_hash)

        # 3. 验证默认 limit=15、limit=2 完整分页、非匹配游标及极值游标。
        default_page = payee.list_invoices({})
        assert len(default_page["invoices"]) == 15
        assert [
            i["invoice"]["data"]["payment_hash"] for i in default_page["invoices"]
        ] == all_hashes[:15]
        assert default_page["last_cursor"] == all_hashes[14]

        collected = []
        cursor = None
        pages = 0
        while True:
            params = {"statuses": ["Open"], "limit": "0x2"}
            if cursor is not None:
                params["after"] = cursor
            page = payee.list_invoices(params)
            pages += 1
            assert pages <= 10, "pagination exceeded bounded iterations"
            collected.extend(
                i["invoice"]["data"]["payment_hash"] for i in page["invoices"]
            )
            cursor = page["last_cursor"]
            if cursor is None:
                break
        assert collected == open_hashes

        # 使用不匹配的 Cancelled 游标（第 18 条）应只返回其后的第 19 条 Open 发票。
        after_cancelled = payee.list_invoices(
            {"statuses": ["Open"], "limit": "0x5", "after": cancelled_hashes[-2]}
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in after_cancelled["invoices"]
        ] == [open_hashes[-1]]
        assert after_cancelled["last_cursor"] is None

        # 极值游标：0x00..00 返回全部 20 条，0xff..ff 返回空页且 last_cursor=null。
        after_zero = payee.list_invoices({"after": ZERO_HASH, "limit": hex(50)})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in after_zero["invoices"]
        ] == all_hashes
        assert after_zero["last_cursor"] is None

        after_max = payee.list_invoices({"after": MAX_HASH, "limit": hex(50)})
        assert after_max == {"invoices": [], "last_cursor": None}

    # TEST-MAP: INV-LIST-05
    def test_list_invoices_sparse_filter_scan_limit_and_cap(self):
        """
        1. 在独立空库节点 fiber2 上使用确定性递增哈希批量创建 1,005 张发票（前 1,002 张 expiry=1s，后 3 张 expiry=3600s）并等待前 1,002 张惰性过期。
        2. 调用 limit=u64::MAX 的无过滤查询，核对结果被封顶截断为 500 条。
        3. 以 statuses=["Open"], limit="0x2" 连续翻页，核对第 1 页扫描 1,000 条后返回空数组但带非空 last_cursor（第 1,000 条哈希），续翻第 2/3 页完整找回第 1,003～1,005 条。
        """
        # 1. 批量创建 1,005 张确定性哈希发票并等待前 1,002 张过期为 Expired。
        payee = self.fiber2.get_client()
        session = requests.Session()
        for idx in range(1, 1006):
            exp_secs = 1 if idx <= 1002 else 3600
            resp = session.post(
                payee.url,
                headers={"content-type": "application/json"},
                json={
                    "id": idx,
                    "jsonrpc": "2.0",
                    "method": "new_invoice",
                    "params": [
                        {
                            "amount": "0x1",
                            "currency": "Fibd",
                            "expiry": hex(exp_secs),
                            "payment_hash": _seq_hash(idx),
                            "hash_algorithm": "sha256",
                        }
                    ],
                },
                timeout=30,
            )
            resp.raise_for_status()
            body = resp.json()
            assert "error" not in body, body
        self.wait_invoice_state(self.fiber2, _seq_hash(1002), "Expired", 15, 0.5)

        # 2. 验证 limit 超过 500（u64::MAX）时封顶截断为 500 条。
        capped = payee.list_invoices({"limit": U64_MAX_HEX})
        assert len(capped["invoices"]) == 500
        assert capped["last_cursor"] == _seq_hash(500)

        # 3. 验证稀疏过滤耗尽 1,000 条扫描上限返回空页+非空游标，持游标续翻不漏项。
        page1 = payee.list_invoices({"statuses": ["Open"], "limit": "0x2"})
        assert page1["invoices"] == []
        assert page1["last_cursor"] == _seq_hash(1000)

        page2 = payee.list_invoices(
            {
                "statuses": ["Open"],
                "limit": "0x2",
                "after": page1["last_cursor"],
            }
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page2["invoices"]] == [
            _seq_hash(1003),
            _seq_hash(1004),
        ]
        assert page2["last_cursor"] == _seq_hash(1004)

        page3 = payee.list_invoices(
            {
                "statuses": ["Open"],
                "limit": "0x2",
                "after": page2["last_cursor"],
            }
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page3["invoices"]] == [
            _seq_hash(1005)
        ]
        assert page3["last_cursor"] is None

    # TEST-MAP: INV-LIST-06
    def test_list_invoices_mid_pagination_mutations(self):
        """
        1. 在独立空库节点 fiber2 上创建 4 张按哈希升序排列的 Open 发票 h1 < h2 < h3 < h4，并以 limit=2 拉取第 1 页。
        2. 翻页间隙并发插入游标前新发票 h0 < h1、游标后新发票 h5 > h4，并取消尚未翻到的 h3。
        3. 持第 1 页游标拉取第 2 页核对仅返回 [h4, h5] 且游标置空；随后从头扫描确认包含全部 5 张现存 Open 发票。
        """
        # 1. 创建 h1..h4 四张 Open 发票并拉取第 1 页。
        payee = self.fiber2.get_client()
        h0 = _seq_hash(1)
        h1, h2, h3, h4 = (_seq_hash(i) for i in (10, 20, 30, 40))
        h5 = _seq_hash(50)
        for payment_hash in (h1, h2, h3, h4):
            payee.new_invoice(
                {
                    "amount": "0x1",
                    "currency": "Fibd",
                    "expiry": hex(3600),
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )

        page1 = payee.list_invoices({"statuses": ["Open"], "limit": "0x2"})
        assert [i["invoice"]["data"]["payment_hash"] for i in page1["invoices"]] == [
            h1,
            h2,
        ]
        assert page1["last_cursor"] == h2

        # 2. 在翻页间隙插入游标前 h0、游标后 h5，并取消 h3。
        for payment_hash in (h0, h5):
            payee.new_invoice(
                {
                    "amount": "0x1",
                    "currency": "Fibd",
                    "expiry": hex(3600),
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
        payee.cancel_invoice({"payment_hash": h3})
        self.wait_invoice_state(self.fiber2, h3, "Cancelled", 30, 0.5)

        # 3. 续翻应跳过已取消的 h3、不含游标前的 h0、包含游标后的 h5；命中 limit=2 时返回末项游标，再翻一页收口为空；重头扫描包含全部现存 Open。
        page2 = payee.list_invoices(
            {"statuses": ["Open"], "limit": "0x2", "after": page1["last_cursor"]}
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page2["invoices"]] == [
            h4,
            h5,
        ]
        assert page2["last_cursor"] == h5

        page3 = payee.list_invoices(
            {"statuses": ["Open"], "limit": "0x2", "after": page2["last_cursor"]}
        )
        assert page3 == {"invoices": [], "last_cursor": None}

        fresh = payee.list_invoices({"statuses": ["Open"], "limit": hex(10)})
        assert [i["invoice"]["data"]["payment_hash"] for i in fresh["invoices"]] == [
            h0,
            h1,
            h2,
            h4,
            h5,
        ]
        assert fresh["last_cursor"] is None

    # TEST-MAP: INV-LIST-07
    def test_list_invoices_hold_invoice_restart_recovery_and_settlement(self):
        """
        1. 建立通道 fiber2 -> fiber1（出站建连方 fiber1 作为待重启收款方，避免 tentacle 监听端口 TIME_WAIT），在 fiber1 创建 1 张 Open 持单与 2 张 Received 持单（其中 1 张 expiry=3s，进入 Received 后等过 expiry）。
        2. 优雅重启收款方 fiber1 并主动重连对端 fiber2，通过 list_invoices(statuses=["Open","Received"]) 找回全部 3 张滞留待处理持单。
        3. 分别对两张 Received 持单执行 settle_invoice 与 cancel_invoice，核对付款方状态、通道余额转移及列表状态迁移。
        """
        # 1. 拓扑：fiber2 --(500 CKB, 公开)--> fiber1；fiber1 在 setup 中为出站连接方，重启不触发 P2P 监听端口 TIME_WAIT。
        channel_id = self.open_channel(
            self.fiber2,
            self.fiber1,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        before_payer = int(get_channel(self.fiber2, channel_id)["local_balance"], 16)
        before_payee = int(get_channel(self.fiber1, channel_id)["local_balance"], 16)

        payee = self.fiber1.get_client()
        payer = self.fiber2.get_client()

        pre_open = self.generate_random_preimage()
        hash_open = calculate_payment_hash(pre_open, "sha256")
        payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-07 open hold",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hash_open,
                "hash_algorithm": "sha256",
            }
        )

        settle_amount = 2 * CKB
        pre_settle = self.generate_random_preimage()
        hash_settle = calculate_payment_hash(pre_settle, "sha256")
        inv_settle = payee.new_invoice(
            {
                "amount": hex(settle_amount),
                "currency": "Fibd",
                "description": "list-invoices-07 received settle",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hash_settle,
                "hash_algorithm": "sha256",
            }
        )

        pre_cancel = self.generate_random_preimage()
        hash_cancel = calculate_payment_hash(pre_cancel, "sha256")
        inv_cancel = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "list-invoices-07 received past expiry cancel",
                "expiry": hex(3),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hash_cancel,
                "hash_algorithm": "sha256",
            }
        )

        payer.send_payment({"invoice": inv_settle["invoice_address"]})
        payer.send_payment({"invoice": inv_cancel["invoice_address"]})
        self.wait_invoice_state(self.fiber1, hash_settle, "Received", 120, 0.5)
        self.wait_invoice_state(self.fiber1, hash_cancel, "Received", 120, 0.5)
        time.sleep(3.5)  # 使 inv_cancel 越过 expiry=3s 但仍为 Received

        # 2. 先由对端主动断开再停机重启 fiber1（避免监听端口 TIME_WAIT），重连后仅靠 list_invoices 一次性找回全部滞留待处理持单。
        payer.disconnect_peer({"pubkey": self.fiber1.get_pubkey()})
        self.fiber1.stop()
        _wait_p2p_port_bindable(self.fiber1)
        start_fiber(self.fiber1, peers=(self.fiber2,))
        self.wait_for_channel_state(
            self.fiber1.get_client(),
            self.fiber2.get_pubkey(),
            "ChannelReady",
            timeout=120,
            channel_id=channel_id,
        )

        recovered = payee.list_invoices({"statuses": ["Open", "Received"]})
        assert recovered["last_cursor"] is None
        recovered_map = {
            item["invoice"]["data"]["payment_hash"]: item["status"]
            for item in recovered["invoices"]
        }
        assert recovered_map == {
            hash_open: "Open",
            hash_settle: "Received",
            hash_cancel: "Received",
        }

        # 3. 结算 hash_settle、取消过 expiry 的 hash_cancel，核对列表迁移与账本余额。
        payee.settle_invoice(
            {"payment_hash": hash_settle, "payment_preimage": pre_settle}
        )
        self.wait_invoice_state(self.fiber1, hash_settle, "Paid", 120, 1)
        self.wait_payment_state(self.fiber2, hash_settle, "Success", 120)

        payee.cancel_invoice({"payment_hash": hash_cancel})
        self.wait_invoice_state(self.fiber1, hash_cancel, "Cancelled", 60, 1)
        self.wait_payment_state(self.fiber2, hash_cancel, "Failed", 120)

        for peer in (self.fiber1, self.fiber2):
            self.wait_channel_tlcs_settled(peer, channel_id, timeout=120)
        assert (
            int(get_channel(self.fiber2, channel_id)["local_balance"], 16)
            == before_payer - settle_amount
        )
        assert (
            int(get_channel(self.fiber1, channel_id)["local_balance"], 16)
            == before_payee + settle_amount
        )

        assert payee.list_invoices({"statuses": ["Received"]}) == {
            "invoices": [],
            "last_cursor": None,
        }
        assert [
            i["invoice"]["data"]["payment_hash"]
            for i in payee.list_invoices({"statuses": ["Paid"]})["invoices"]
        ] == [hash_settle]
        assert [
            i["invoice"]["data"]["payment_hash"]
            for i in payee.list_invoices({"statuses": ["Cancelled"]})["invoices"]
        ] == [hash_cancel]
        assert [
            i["invoice"]["data"]["payment_hash"]
            for i in payee.list_invoices({"statuses": ["Open"]})["invoices"]
        ] == [hash_open]
