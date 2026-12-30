"""nervosnetwork/fiber#1892 / nervosnetwork/fiber#1945: list_invoices RPC 长期黑盒回归。"""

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


def _sort_keys(items_map: dict, descending: bool = True) -> list:
    """按 (created_at, payment_hash) 决胜排序返回 payment_hash 列表。"""
    return [
        payment_hash
        for payment_hash, _ts in sorted(
            items_map.items(),
            key=lambda kv: (kv[1], kv[0]),
            reverse=descending,
        )
    ]


class TestListInvoicesShared(SharedFiberTest):
    """共享单通道拓扑验证状态筛选、创建时间排序、惰性过期、时间边界与非法/未知参数校验。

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
        1. 在共享通道 fiber1 -> fiber2 上，由收款方 fiber2 间隔创建覆盖全部 5 种状态的 6 张发票。
        2. 完成对应付款、持单接收、取消及过期等待，确认各发票达到各自预期状态。
        3. 在本用例独立时间窗口内调用无过滤（默认 desc 与 order="asc"）、单状态、多状态与重复状态 list_invoices，核对创建时间排序、集合准确及与 get_invoice 逐字段一致。
        """
        # 1. 拓扑：fiber1 --(500 CKB, 公开)--> fiber2；独立时间隔离后依次创建 6 张覆盖全 5 态的发票。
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
        time.sleep(0.02)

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
        time.sleep(0.02)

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
        time.sleep(0.02)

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
        time.sleep(0.02)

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
        time.sleep(0.02)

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
        ts_by_hash = {
            inv["invoice"]["data"]["payment_hash"]: int(
                inv["invoice"]["data"]["timestamp"], 16
            )
            for inv in created_invoices
        }
        win_start, win_end = min(ts_by_hash.values()), max(ts_by_hash.values())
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

        # 3. 核对窗口内默认倒序与正序、全库无过滤包含、各单状态、多状态及重复状态筛选与 get_invoice 逐字段一致。
        all_in_window = payee.list_invoices(window)
        assert all_in_window["last_cursor"] is None, all_in_window
        got_hashes = [
            item["invoice"]["data"]["payment_hash"]
            for item in all_in_window["invoices"]
        ]
        assert got_hashes == _sort_keys(ts_by_hash, descending=True)
        for item in all_in_window["invoices"]:
            payment_hash = item["invoice"]["data"]["payment_hash"]
            assert item["status"] == expected_statuses[payment_hash]
            detail = payee.get_invoice({"payment_hash": payment_hash})
            assert item == detail

        all_asc = payee.list_invoices({**window, "order": "asc"})
        assert all_asc["last_cursor"] is None
        assert [
            item["invoice"]["data"]["payment_hash"] for item in all_asc["invoices"]
        ] == _sort_keys(ts_by_hash, descending=False)

        unfiltered = payee.list_invoices({"limit": hex(500)})
        unfiltered_keys = [
            (
                int(item["invoice"]["data"]["timestamp"], 16),
                item["invoice"]["data"]["payment_hash"],
            )
            for item in unfiltered["invoices"]
        ]
        assert unfiltered_keys == sorted(unfiltered_keys, reverse=True)
        assert set(expected_statuses.keys()).issubset({h for _ts, h in unfiltered_keys})

        for status_name in ("Open", "Received", "Paid", "Cancelled", "Expired"):
            expected_group = _sort_keys(
                {
                    h: ts_by_hash[h]
                    for h, st in expected_statuses.items()
                    if st == status_name
                },
                descending=True,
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
        ] == _sort_keys(
            {
                h: ts_by_hash[h]
                for h in (hash_open_normal, hash_open_hold, hash_received)
            },
            descending=True,
        )

        dup_page = payee.list_invoices({**window, "statuses": ["Open", "Open"]})
        assert dup_page["last_cursor"] is None
        assert [
            item["invoice"]["data"]["payment_hash"] for item in dup_page["invoices"]
        ] == _sort_keys(
            {h: ts_by_hash[h] for h in (hash_open_normal, hash_open_hold)},
            descending=True,
        )

        # 清理本用例在途持单，释放通道在途槽位。
        payee.cancel_invoice({"payment_hash": hash_received})
        self.wait_invoice_state(self.fiber2, hash_received, "Cancelled", 30, 1)
        self.wait_payment_state(self.fiber1, hash_received, "Failed", 60)

    # TEST-MAP: INV-LIST-02
    def test_list_invoices_lazy_expiry_and_received_hold_past_expiry(self):
        """
        1. 在共享通道 fiber1 -> fiber2 上创建无 expiry 发票、expiry=1s 普通发票与 expiry=3s 持单发票，并在过期前完成持单付款至 Received。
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
        assert expired_page["last_cursor"] is None

        received_page = payee.list_invoices({**window, "statuses": ["Received"]})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in received_page["invoices"]
        ] == [hash_short_hold]
        assert received_page["invoices"][0]["status"] == "Received"
        assert received_page["last_cursor"] is None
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
        2. 分别以 [t2, t2]、[t1+1, t3-1]、单边 start=t2、单边 end=t2、[0, u128::MAX]、未来区间及组合 statuses（默认 desc 与 asc）调用 list_invoices。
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

        # 3. 核对时间范围与 statuses 取交集：[t1, t3] 内默认 desc 为 [h3, h1]，asc 为 [h1, h3]，Cancelled 为 [h2]。
        open_combo_desc = payee.list_invoices(
            {
                "statuses": ["Open"],
                "created_at_start": hex(t1),
                "created_at_end": hex(t3),
            }
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in open_combo_desc["invoices"]
        ] == [h3, h1]
        assert open_combo_desc["last_cursor"] is None

        open_combo_asc = payee.list_invoices(
            {
                "statuses": ["Open"],
                "created_at_start": hex(t1),
                "created_at_end": hex(t3),
                "order": "asc",
            }
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in open_combo_asc["invoices"]
        ] == [h1, h3]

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
        2. 依次发送 limit=0、statuses=[]、start>end、未知状态、未知字段 status/bogus、非法 after、十进制整数、缺失 params 对象、null params 及非 LSP tenant_id 请求。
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

        # 2. 逐项发送非法与未知参数请求并断言精确 JSON-RPC 错误码与错误语义。
        invalid_requests = [
            ([{"limit": "0x0"}], -32000, "limit must be positive"),
            ([{"statuses": []}], -32000, "statuses must not be empty"),
            (
                [{"created_at_start": "0x2", "created_at_end": "0x1"}],
                -32000,
                "created_at_start must not exceed created_at_end",
            ),
            ([{"tenant_id": "tenant-x"}], -32000, "hosted LSP service is not enabled"),
            ([{"after": "0x1234"}], -32000, "invalid"),
            ([{"statuses": ["UnknownStatus"]}], -32602, "Invalid params"),
            ([{"status": "Open"}], -32602, "Invalid params"),
            ([{"bogus": 1}], -32602, "Invalid params"),
            ([{"after": "0xzzzz"}], -32602, "Invalid params"),
            ([{"limit": 10}], -32602, "Invalid params"),
            ([{"created_at_start": 1000}], -32602, "Invalid params"),
            ([], -32602, "Invalid params"),
            ([None], -32602, "Invalid params"),
        ]
        for raw_params, expected_code, expected_msg in invalid_requests:
            body = _raw_list_invoices(payee.url, raw_params)
            assert "error" in body, f"expected error for {raw_params}, got {body}"
            assert body["error"]["code"] == expected_code, (raw_params, body)
            assert expected_msg.lower() in body["error"]["message"].lower(), (
                raw_params,
                body,
            )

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
    """独立空库节点验证默认分页、不透明游标、1,000 条扫描上限、翻页期间突变及持单重启恢复。"""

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
        2. 按时间顺序创建 20 张发票（偶数编号取消为 Cancelled，奇数编号保持 Open）。
        3. 核对默认 limit=15、limit=2 逐页遍历 Open 无重无漏且末页精确 EOF 为 null、指向不匹配 Cancelled 的不透明游标排他续翻，以及拒绝旧版 32 字节原始哈希游标。
        """
        # 1. 验证空库返回空页与空游标。
        payee = self.fiber2.get_client()
        assert payee.list_invoices({}) == {"invoices": [], "last_cursor": None}

        # 2. 按时间顺序创建 20 张确定性哈希发票，偶数取消，奇数保持 Open。
        all_hashes = [_seq_hash(i) for i in range(1, 21)]
        ts_by_hash = {}
        open_hashes = []
        cancelled_hashes = []
        for idx, payment_hash in enumerate(all_hashes, start=1):
            inv = payee.new_invoice(
                {
                    "amount": "0x1",
                    "currency": "Fibd",
                    "expiry": hex(3600),
                    "payment_hash": payment_hash,
                    "hash_algorithm": "sha256",
                }
            )
            ts_by_hash[payment_hash] = int(inv["invoice"]["data"]["timestamp"], 16)
            if idx % 2 == 0:
                payee.cancel_invoice({"payment_hash": payment_hash})
                cancelled_hashes.append(payment_hash)
            else:
                open_hashes.append(payment_hash)
            time.sleep(0.01)

        expected_all_desc = _sort_keys(ts_by_hash, descending=True)
        expected_all_asc = _sort_keys(ts_by_hash, descending=False)
        expected_open_desc = _sort_keys(
            {h: ts_by_hash[h] for h in open_hashes}, descending=True
        )
        expected_open_asc = _sort_keys(
            {h: ts_by_hash[h] for h in open_hashes}, descending=False
        )

        # 3. 验证默认 limit=15、limit=2 精确 EOF 分页、非匹配不透明游标及拒绝旧 32B 哈希游标。
        default_page = payee.list_invoices({})
        assert len(default_page["invoices"]) == 15
        assert [
            i["invoice"]["data"]["payment_hash"] for i in default_page["invoices"]
        ] == expected_all_desc[:15]
        assert isinstance(default_page["last_cursor"], str) and default_page[
            "last_cursor"
        ].startswith("0x")

        collected = []
        cursor = None
        pages = 0
        while True:
            params = {"statuses": ["Open"], "limit": "0x2"}
            if cursor is not None:
                params["after"] = cursor
            page = payee.list_invoices(params)
            pages += 1
            assert (
                pages <= 5
            ), "exact-limit final page must terminate without extra page"
            collected.extend(
                i["invoice"]["data"]["payment_hash"] for i in page["invoices"]
            )
            cursor = page["last_cursor"]
            if cursor is None:
                break
        assert collected == expected_open_desc
        assert pages == 5

        # 获取指向第 18 条（Cancelled）的合法 asc 不透明游标，用于 statuses=["Open"] 应返回第 19 条 Open 并收口 null。
        prefix_18 = payee.list_invoices({"order": "asc", "limit": hex(18)})
        assert prefix_18["invoices"][-1]["invoice"]["data"]["payment_hash"] == (
            expected_all_asc[17]
        )
        assert expected_all_asc[17] in cancelled_hashes
        assert prefix_18["last_cursor"] is not None

        after_cancelled = payee.list_invoices(
            {
                "statuses": ["Open"],
                "order": "asc",
                "limit": "0x5",
                "after": prefix_18["last_cursor"],
            }
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in after_cancelled["invoices"]
        ] == [expected_open_asc[-1]]
        assert after_cancelled["last_cursor"] is None

        # 旧版 32 字节原始哈希游标（0x00..00 与 0xff..ff）均须被不透明游标校验拒绝。
        for legacy_cursor in (ZERO_HASH, MAX_HASH):
            with pytest.raises(Exception):
                payee.list_invoices({"after": legacy_cursor, "limit": hex(50)})

    # TEST-MAP: INV-LIST-05
    def test_list_invoices_sparse_filter_scan_limit_and_cap(self):
        """
        1. 在独立空库节点 fiber2 上先创建 3 张 expiry=3600s 的最旧 Open 发票，再批量创建 1,002 张 expiry=1s 的较新发票并等其惰性过期（共 1,005 张）。
        2. 调用 limit=u64::MAX 的无过滤查询，核对结果被封顶截断为 500 条并返回非空不透明游标。
        3. 以默认 desc、statuses=["Open"], limit="0x2" 连续翻页，核对第 1 页扫描最新 1,000 条后返回空数组但带非空不透明 last_cursor，续翻第 2/3 页完整找回最旧的 3 张 Open 发票并收口为 null。
        """
        # 1. 先创建 3 张最旧 Open 发票，再批量创建 1,002 张 1s 过期发票并等待其过期。
        payee = self.fiber2.get_client()
        session = requests.Session()

        def _create_fast(idx: int, exp_secs: int) -> tuple[str, int]:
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
            inv_data = body["result"]["invoice"]["data"]
            return inv_data["payment_hash"], int(inv_data["timestamp"], 16)

        oldest_open = {}
        for idx in range(1, 4):
            ph, ts = _create_fast(idx, 3600)
            oldest_open[ph] = ts
            time.sleep(0.015)

        for idx in range(4, 1006):
            _create_fast(idx, 1)
        self.wait_invoice_state(self.fiber2, _seq_hash(1005), "Expired", 15, 0.5)

        expected_open_desc = _sort_keys(oldest_open, descending=True)

        # 2. 验证 limit 超过 500（u64::MAX）时封顶截断为 500 条并返回非空不透明游标。
        capped = payee.list_invoices({"limit": U64_MAX_HEX})
        assert len(capped["invoices"]) == 500
        assert isinstance(capped["last_cursor"], str) and capped[
            "last_cursor"
        ].startswith("0x")

        # 3. 验证稀疏过滤耗尽 1,000 条扫描上限返回空页+非空游标，持游标续翻不漏项并精确收口 null。
        page1 = payee.list_invoices({"statuses": ["Open"], "limit": "0x2"})
        assert page1["invoices"] == []
        assert isinstance(page1["last_cursor"], str) and page1[
            "last_cursor"
        ].startswith("0x")

        page2 = payee.list_invoices(
            {
                "statuses": ["Open"],
                "limit": "0x2",
                "after": page1["last_cursor"],
            }
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page2["invoices"]] == (
            expected_open_desc[:2]
        )
        assert page2["last_cursor"] is not None

        page3 = payee.list_invoices(
            {
                "statuses": ["Open"],
                "limit": "0x2",
                "after": page2["last_cursor"],
            }
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page3["invoices"]] == [
            expected_open_desc[2]
        ]
        assert page3["last_cursor"] is None

    # TEST-MAP: INV-LIST-06
    def test_list_invoices_mid_pagination_mutations(self):
        """
        1. 在独立空库节点 fiber2 上按时间顺序创建 4 张 Open 发票 h1..h4，并以 order="asc", limit=2 拉取第 1 页。
        2. 翻页间隙取消尚未翻到的 h3，并新增更新时间戳的新发票 h5。
        3. 持第 1 页游标拉取第 2 页核对仅返回 [h4, h5] 且精确 EOF 返回 last_cursor=null；随后从头扫描验证正倒序全集一致。
        """
        # 1. 按时间顺序创建 h1..h4 四张 Open 发票并以 asc 拉取第 1 页。
        payee = self.fiber2.get_client()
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
            time.sleep(0.02)

        page1 = payee.list_invoices(
            {"statuses": ["Open"], "order": "asc", "limit": "0x2"}
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page1["invoices"]] == [
            h1,
            h2,
        ]
        assert page1["last_cursor"] is not None

        # 2. 在翻页间隙取消 h3 并插入新发票 h5。
        payee.cancel_invoice({"payment_hash": h3})
        self.wait_invoice_state(self.fiber2, h3, "Cancelled", 30, 0.5)
        payee.new_invoice(
            {
                "amount": "0x1",
                "currency": "Fibd",
                "expiry": hex(3600),
                "payment_hash": h5,
                "hash_algorithm": "sha256",
            }
        )

        # 3. 续翻跳过已取消的 h3、包含新单 h5 且精确 EOF 直接返回 last_cursor=null；重头扫描正倒序一致。
        page2 = payee.list_invoices(
            {
                "statuses": ["Open"],
                "order": "asc",
                "limit": "0x2",
                "after": page1["last_cursor"],
            }
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page2["invoices"]] == [
            h4,
            h5,
        ]
        assert page2["last_cursor"] is None

        fresh_asc = payee.list_invoices(
            {"statuses": ["Open"], "order": "asc", "limit": hex(10)}
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in fresh_asc["invoices"]
        ] == [h1, h2, h4, h5]
        assert fresh_asc["last_cursor"] is None

        fresh_desc = payee.list_invoices({"statuses": ["Open"], "limit": hex(10)})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in fresh_desc["invoices"]
        ] == [h5, h4, h2, h1]
        assert fresh_desc["last_cursor"] is None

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
