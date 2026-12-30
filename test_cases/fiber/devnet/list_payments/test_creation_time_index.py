"""nervosnetwork/fiber#1945: list_invoices 与 list_payments 创建时间索引、统一分页、满页 EOF、未知字段拒绝与并发重试回归。"""

import concurrent.futures
import hashlib
import threading
import time

import pytest
import requests

from framework.basic_fiber import FiberTest
from framework.basic_share_fiber import SharedFiberTest
from framework.helper.fiber_ops import calculate_payment_hash

CKB = 100_000_000
HOLD_FINAL_EXPIRY_DELTA = 16 * 60 * 60 * 1000
U64_MAX = (1 << 64) - 1
U64_MAX_PLUS_1 = 1 << 64
U64_MAX_PLUS_2 = (1 << 64) + 1
U128_MAX = (1 << 128) - 1


def _raw_rpc(url, method, params, headers=None, timeout=30):
    """发送原始 JSON-RPC 请求并返回 (http_status, json_body)，用于核对精确错误码与消息。"""
    req_headers = {"content-type": "application/json"}
    if headers:
        req_headers.update(headers)
    resp = requests.post(
        url,
        json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params},
        headers=req_headers,
        timeout=timeout,
    )
    return resp.status_code, resp.json()


def _drain_pages(call_fn, base_params, items_key, max_pages=200):
    """按 last_cursor 翻尽全部页，返回 (items, [(page_len, last_cursor), ...])。"""
    cursor = None
    items = []
    pages = []
    for _ in range(max_pages):
        params = dict(base_params)
        if cursor is not None:
            params["after"] = cursor
        res = call_fn(params)
        batch = res[items_key]
        pages.append((len(batch), res["last_cursor"]))
        items.extend(batch)
        cursor = res["last_cursor"]
        if cursor is None:
            return items, pages
    raise AssertionError(f"pagination did not terminate within {max_pages} pages")


class TestListCreationTimeShared(SharedFiberTest):
    """共享双节点拓扑下的创建时间排序、多状态筛选、u128 时间区间、游标防错与未知字段拒绝回归。"""

    def setUp(self):
        if getattr(TestListCreationTimeShared, "_channel_inited", False):
            return
        # 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)
        self.open_channel(
            self.fiber1,
            self.fiber2,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        TestListCreationTimeShared._channel_inited = True

    # TEST-MAP: LIST-TIME-01
    def test_default_desc_and_asc_ordering_matches_detail_and_isolates_dry_run(self):
        """
        1. 在共享双节点（sender -> receiver）独立时间窗口内，间隔创建多张发票并发起普通、keysend 及持单付款，另执行一次 dry_run 试算付款。
        2. 分别以默认省略 order、order="desc" 与 order="asc" 查询 list_invoices 与 list_payments，核对顺序与逐字段详情一致性。
        3. 验证收款方 list_payments 不包含入站付款，dry_run 试算记录不落库。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；留出独立时间窗后依次建单付款。
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        time.sleep(0.05)
        win_start = int(time.time() * 1000)
        time.sleep(0.02)

        created_invs = []
        for idx in range(2):
            preimage = self.generate_random_preimage()
            expected_hash = calculate_payment_hash(preimage, "sha256")
            inv = receiver.new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"order-normal-{idx}",
                    "expiry": hex(3600),
                    "payment_preimage": preimage,
                    "hash_algorithm": "sha256",
                }
            )
            assert inv["invoice"]["data"]["payment_hash"] == expected_hash
            created_invs.append(
                (
                    expected_hash,
                    int(inv["invoice"]["data"]["timestamp"], 16),
                    inv["invoice_address"],
                )
            )
            time.sleep(0.025)

        hold_preimage = self.generate_random_preimage()
        hold_hash = calculate_payment_hash(hold_preimage, "sha256")
        hold_inv = receiver.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "order-hold",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hold_hash,
                "hash_algorithm": "sha256",
            }
        )
        created_invs.append(
            (
                hold_hash,
                int(hold_inv["invoice"]["data"]["timestamp"], 16),
                hold_inv["invoice_address"],
            )
        )
        time.sleep(0.025)

        created_pays = []
        p_norm = sender.send_payment({"invoice": created_invs[0][2]})
        self.wait_payment_state(self.fiber1, p_norm["payment_hash"], "Success", 60)
        d_norm = sender.get_payment({"payment_hash": p_norm["payment_hash"]})
        created_pays.append((p_norm["payment_hash"], int(d_norm["created_at"], 16)))
        time.sleep(0.025)

        p_ks = sender.send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(1 * CKB),
                "keysend": True,
            }
        )
        self.wait_payment_state(self.fiber1, p_ks["payment_hash"], "Success", 60)
        d_ks = sender.get_payment({"payment_hash": p_ks["payment_hash"]})
        created_pays.append((p_ks["payment_hash"], int(d_ks["created_at"], 16)))
        time.sleep(0.025)

        sender.send_payment({"invoice": hold_inv["invoice_address"]})
        self.wait_invoice_state(self.fiber2, hold_hash, "Received", 60, 1)
        self.wait_payment_state(self.fiber1, hold_hash, "Inflight", 60)
        d_hold = sender.get_payment({"payment_hash": hold_hash})
        created_pays.append((hold_hash, int(d_hold["created_at"], 16)))
        time.sleep(0.025)

        dry_run = sender.send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(1 * CKB),
                "keysend": True,
                "dry_run": True,
            }
        )
        win_end = int(time.time() * 1000) + 50

        # 2. 核对默认省略 order、显式 desc 与 asc 排序及与详情接口逐字段一致。
        inv_range = {
            "created_at_start": hex(win_start),
            "created_at_end": hex(win_end),
            "limit": hex(50),
        }
        inv_def = receiver.list_invoices(inv_range)
        inv_desc = receiver.list_invoices({**inv_range, "order": "desc"})
        inv_asc = receiver.list_invoices({**inv_range, "order": "asc"})

        expected_inv_asc = [h for h, _ts, _addr in created_invs]
        expected_inv_desc = list(reversed(expected_inv_asc))
        assert [i["invoice"]["data"]["payment_hash"] for i in inv_def["invoices"]] == (
            expected_inv_desc
        )
        assert inv_def == inv_desc
        assert [i["invoice"]["data"]["payment_hash"] for i in inv_asc["invoices"]] == (
            expected_inv_asc
        )
        for item in inv_def["invoices"]:
            ph = item["invoice"]["data"]["payment_hash"]
            assert item == receiver.get_invoice({"payment_hash": ph})

        pay_range = {
            "created_at_start": hex(win_start),
            "created_at_end": hex(win_end),
            "limit": hex(50),
        }
        pay_def = sender.list_payments(pay_range)
        pay_desc = sender.list_payments({**pay_range, "order": "desc"})
        pay_asc = sender.list_payments({**pay_range, "order": "asc"})

        expected_pay_asc = [h for h, _ts in created_pays]
        expected_pay_desc = list(reversed(expected_pay_asc))
        assert [p["payment_hash"] for p in pay_def["payments"]] == expected_pay_desc
        assert pay_def == pay_desc
        assert [p["payment_hash"] for p in pay_asc["payments"]] == expected_pay_asc
        for item in pay_def["payments"]:
            assert item == sender.get_payment({"payment_hash": item["payment_hash"]})

        # 3. 验证收款方 list_payments 无入站付款，dry_run 不落库，最后结清持单释放通道锁定。
        assert receiver.list_payments(pay_range)["payments"] == []
        assert dry_run["payment_hash"] not in {
            p["payment_hash"] for p in pay_def["payments"]
        }
        receiver.settle_invoice(
            {"payment_hash": hold_hash, "payment_preimage": hold_preimage}
        )
        self.wait_invoice_state(self.fiber2, hold_hash, "Paid", 60, 1)
        self.wait_payment_state(self.fiber1, hold_hash, "Success", 60)

    # TEST-MAP: LIST-TIME-03
    def test_effective_status_multifilter_lazy_expiry_and_received_hold(self):
        """
        1. 在共享双节点独立时间窗口内构造全 5 态发票（Open、惰性过期 Expired、过 expiry 仍保持 Received 的持单、Paid、Cancelled）及 Inflight/Success/Failed 支付。
        2. 分别以无过滤、单状态、多状态组合与重复状态查询 list_invoices 与 list_payments，验证集合精确一致且无重复项。
        3. 结清在途持单以保持共享通道无残留 TLC 锁定。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；构造 5 态发票与 3 态支付。
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        time.sleep(0.05)
        win_start = int(time.time() * 1000)
        time.sleep(0.02)

        pre_open = self.generate_random_preimage()
        h_open = calculate_payment_hash(pre_open, "sha256")
        receiver.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "status-open-no-expiry",
                "payment_preimage": pre_open,
                "hash_algorithm": "sha256",
            }
        )

        pre_exp = self.generate_random_preimage()
        h_exp = calculate_payment_hash(pre_exp, "sha256")
        receiver.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "status-lazy-expired",
                "expiry": hex(1),
                "payment_preimage": pre_exp,
                "hash_algorithm": "sha256",
            }
        )

        pre_recv = self.generate_random_preimage()
        h_recv = calculate_payment_hash(pre_recv, "sha256")
        inv_recv = receiver.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "status-received-past-expiry",
                "expiry": hex(2),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": h_recv,
                "hash_algorithm": "sha256",
            }
        )
        sender.send_payment({"invoice": inv_recv["invoice_address"]})
        self.wait_invoice_state(self.fiber2, h_recv, "Received", 60, 1)
        self.wait_payment_state(self.fiber1, h_recv, "Inflight", 60)

        pre_paid = self.generate_random_preimage()
        h_paid = calculate_payment_hash(pre_paid, "sha256")
        inv_paid = receiver.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "status-paid",
                "expiry": hex(3600),
                "payment_preimage": pre_paid,
                "hash_algorithm": "sha256",
            }
        )
        sender.send_payment({"invoice": inv_paid["invoice_address"]})
        self.wait_invoice_state(self.fiber2, h_paid, "Paid", 60, 1)
        self.wait_payment_state(self.fiber1, h_paid, "Success", 60)

        pre_cancel = self.generate_random_preimage()
        h_cancel = calculate_payment_hash(pre_cancel, "sha256")
        inv_cancel = receiver.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "status-cancelled",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": h_cancel,
                "hash_algorithm": "sha256",
            }
        )
        sender.send_payment({"invoice": inv_cancel["invoice_address"]})
        self.wait_invoice_state(self.fiber2, h_cancel, "Received", 60, 1)
        receiver.cancel_invoice({"payment_hash": h_cancel})
        self.wait_invoice_state(self.fiber2, h_cancel, "Cancelled", 60, 1)
        self.wait_payment_state(self.fiber1, h_cancel, "Failed", 60)

        win_end = int(time.time() * 1000) + 50
        # 等待短过期发票（1s）与持单发票（2s）双双越过 expiry。
        time.sleep(3.2)

        # 2. 分别检验单状态、多状态与重复状态过滤，确认惰性过期和持单有效状态均精确命中。
        w = {
            "created_at_start": hex(win_start),
            "created_at_end": hex(win_end),
            "limit": hex(50),
        }
        assert {
            i["invoice"]["data"]["payment_hash"]
            for i in receiver.list_invoices({**w, "statuses": ["Open"]})["invoices"]
        } == {h_open}
        assert {
            i["invoice"]["data"]["payment_hash"]
            for i in receiver.list_invoices({**w, "statuses": ["Expired"]})["invoices"]
        } == {h_exp}
        assert {
            i["invoice"]["data"]["payment_hash"]
            for i in receiver.list_invoices({**w, "statuses": ["Received"]})["invoices"]
        } == {h_recv}
        combo_inv = receiver.list_invoices(
            {**w, "statuses": ["Open", "Received", "Open", "Paid"]}
        )["invoices"]
        combo_inv_hashes = [i["invoice"]["data"]["payment_hash"] for i in combo_inv]
        assert len(combo_inv_hashes) == len(set(combo_inv_hashes))
        assert set(combo_inv_hashes) == {h_open, h_recv, h_paid}

        assert {
            p["payment_hash"]
            for p in sender.list_payments({**w, "statuses": ["Inflight"]})["payments"]
        } == {h_recv}
        assert sender.list_payments({**w, "statuses": ["Created"]})["payments"] == []
        combo_pay = sender.list_payments(
            {**w, "statuses": ["Success", "Failed", "Success"]}
        )["payments"]
        combo_pay_hashes = [p["payment_hash"] for p in combo_pay]
        assert len(combo_pay_hashes) == len(set(combo_pay_hashes))
        assert set(combo_pay_hashes) == {h_paid, h_cancel}

        # 3. 结清持单释放共享通道锁定。
        receiver.settle_invoice({"payment_hash": h_recv, "payment_preimage": pre_recv})
        self.wait_invoice_state(self.fiber2, h_recv, "Paid", 60, 1)
        self.wait_payment_state(self.fiber1, h_recv, "Success", 60)

    # TEST-MAP: LIST-TIME-04
    def test_unified_u128_time_range_bounds_and_validation_order(self):
        """
        1. 在不同毫秒时间戳 t1 < t2 < t3 上创建 3 张发票与 3 笔支付。
        2. 验证两接口闭区间 [t1, t2]、单点 [t2, t2]、单边省略、极值 0 / u64::MAX / 2^64 / u128::MAX 及 created_at_start = 2^64（含搭配合法游标）表现一致。
        3. 验证倒挂区间（含两端均大于 u64::MAX）及 created_at_start = 2^64 叠加全部非法参数或非 LSP tenant_id 时仍严格报错，绝不因提前返回空页绕过校验。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；按 t1 < t2 < t3 创建 3 组样本。
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        time.sleep(0.05)

        invs = []
        pays = []
        for idx in range(3):
            pre = self.generate_random_preimage()
            inv = receiver.new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"range-{idx}",
                    "expiry": hex(3600),
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                }
            )
            ih = inv["invoice"]["data"]["payment_hash"]
            its = int(inv["invoice"]["data"]["timestamp"], 16)
            invs.append((ih, its))

            p = sender.send_payment({"invoice": inv["invoice_address"]})
            self.wait_payment_state(self.fiber1, p["payment_hash"], "Success", 60)
            pts = int(
                sender.get_payment({"payment_hash": p["payment_hash"]})["created_at"],
                16,
            )
            pays.append((p["payment_hash"], pts))
            time.sleep(0.04)

        # 2. 验证闭区间、单点、单边省略与 u128 极值（2^64、u128::MAX）在两接口上统一生效。
        (ih1, it1), (ih2, it2), (ih3, it3) = invs
        assert [
            x["invoice"]["data"]["payment_hash"]
            for x in receiver.list_invoices(
                {
                    "created_at_start": hex(it1),
                    "created_at_end": hex(it2),
                    "order": "asc",
                }
            )["invoices"]
        ] == [ih1, ih2]
        assert [
            x["invoice"]["data"]["payment_hash"]
            for x in receiver.list_invoices(
                {"created_at_start": hex(it2), "created_at_end": hex(it2)}
            )["invoices"]
        ] == [ih2]
        assert ih3 in {
            x["invoice"]["data"]["payment_hash"]
            for x in receiver.list_invoices(
                {"created_at_start": hex(it3), "limit": hex(50)}
            )["invoices"]
        }

        (ph1, pt1), (ph2, pt2), (ph3, pt3) = pays
        assert [
            x["payment_hash"]
            for x in sender.list_payments(
                {
                    "created_at_start": hex(pt1),
                    "created_at_end": hex(pt2),
                    "order": "asc",
                }
            )["payments"]
        ] == [ph1, ph2]
        assert [
            x["payment_hash"]
            for x in sender.list_payments(
                {"created_at_start": hex(pt2), "created_at_end": hex(pt2)}
            )["payments"]
        ] == [ph2]

        all_invs = receiver.list_invoices({"limit": hex(500)})["invoices"]
        all_pays = sender.list_payments({"limit": hex(500)})["payments"]
        for end_val in (U64_MAX, U64_MAX_PLUS_1, U128_MAX):
            assert len(
                receiver.list_invoices(
                    {
                        "created_at_start": "0x0",
                        "created_at_end": hex(end_val),
                        "limit": hex(500),
                    }
                )["invoices"]
            ) == len(all_invs)
            assert len(
                sender.list_payments(
                    {
                        "created_at_start": "0x0",
                        "created_at_end": hex(end_val),
                        "limit": hex(500),
                    }
                )["payments"]
            ) == len(all_pays)

        inv_cur_desc = receiver.list_invoices({"limit": "0x1", "order": "desc"})[
            "last_cursor"
        ]
        inv_cur_asc = receiver.list_invoices({"limit": "0x1", "order": "asc"})[
            "last_cursor"
        ]
        pay_cur_desc = sender.list_payments({"limit": "0x1", "order": "desc"})[
            "last_cursor"
        ]
        pay_cur_asc = sender.list_payments({"limit": "0x1", "order": "asc"})[
            "last_cursor"
        ]

        assert receiver.list_invoices({"created_at_start": hex(U64_MAX_PLUS_1)}) == {
            "invoices": [],
            "last_cursor": None,
        }
        assert sender.list_payments({"created_at_start": hex(U64_MAX_PLUS_1)}) == {
            "payments": [],
            "last_cursor": None,
        }
        assert receiver.list_invoices(
            {
                "created_at_start": hex(U64_MAX_PLUS_1),
                "order": "desc",
                "after": inv_cur_desc,
            }
        ) == {"invoices": [], "last_cursor": None}
        assert sender.list_payments(
            {
                "created_at_start": hex(U64_MAX_PLUS_1),
                "order": "desc",
                "after": pay_cur_desc,
            }
        ) == {"payments": [], "last_cursor": None}

        # 3. 核对 created_at_start > u64::MAX 叠加全部非法参数与非 LSP tenant_id 均先报错、绝不绕过校验。
        for url, method, asc_cur in (
            (sender.url, "list_payments", pay_cur_asc),
            (receiver.url, "list_invoices", inv_cur_asc),
        ):
            bad_payloads = [
                {"created_at_start": "0x200", "created_at_end": "0x100"},
                {
                    "created_at_start": hex(U64_MAX_PLUS_1),
                    "created_at_end": hex(U64_MAX),
                },
                {
                    "created_at_start": hex(U64_MAX_PLUS_2),
                    "created_at_end": hex(U64_MAX_PLUS_1),
                },
                {"created_at_start": hex(U64_MAX_PLUS_1), "limit": "0x0"},
                {"created_at_start": hex(U64_MAX_PLUS_1), "statuses": []},
                {"created_at_start": hex(U64_MAX_PLUS_1), "after": "0xdeadbeef"},
                {
                    "created_at_start": hex(U64_MAX_PLUS_1),
                    "order": "desc",
                    "after": asc_cur,
                },
                {"created_at_start": hex(U64_MAX_PLUS_1), "status": "Failed"},
                {"created_at_start": hex(U64_MAX_PLUS_1), "tenant_id": "u1"},
            ]
            for payload in bad_payloads:
                _, body = _raw_rpc(url, method, [payload])
                assert "error" in body, f"{method} accepted invalid {payload}: {body}"

    # TEST-MAP: LIST-TIME-06
    def test_opaque_cursor_rejects_cross_rpc_order_mismatch_and_corruption(self):
        """
        1. 确保双接口至少各有 2 条记录并提取各自的 desc 与 asc 合法不透明游标。
        2. 依次提交跨接口重放、错序重放、旧版 32B 哈希游标、篡改版本号与排序字节、截断/超长字节、空 "0x" 与非法 hex。
        3. 确认全部被明确拒绝且后续正常翻页完全不受影响。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；生成 2 组发票与付款以获取合法游标。
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        for idx in range(2):
            inv = receiver.new_invoice(
                {
                    "amount": hex(1 * CKB),
                    "currency": "Fibd",
                    "description": f"cursor-{idx}",
                    "expiry": hex(3600),
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                }
            )
            p = sender.send_payment({"invoice": inv["invoice_address"]})
            self.wait_payment_state(self.fiber1, p["payment_hash"], "Success", 60)

        inv_desc = receiver.list_invoices({"limit": "0x1", "order": "desc"})[
            "last_cursor"
        ]
        inv_asc = receiver.list_invoices({"limit": "0x1", "order": "asc"})[
            "last_cursor"
        ]
        pay_desc = sender.list_payments({"limit": "0x1", "order": "desc"})[
            "last_cursor"
        ]
        pay_asc = sender.list_payments({"limit": "0x1", "order": "asc"})["last_cursor"]
        assert all(
            c and c.startswith("0x") for c in (inv_desc, inv_asc, pay_desc, pay_asc)
        )

        # 2. 构造 13 组不匹配与篡改游标，全部须返回 JSON-RPC 错误。
        raw_pay = bytes.fromhex(pay_desc[2:])
        bad_version = bytearray(raw_pay)
        bad_version[0] = 2
        bad_order = bytearray(raw_pay)
        bad_order[1] = 0xFF
        truncated = raw_pay[:-1]
        extended = raw_pay + b"\x00"

        bad_cases = [
            (sender.url, "list_payments", {"after": inv_desc}),
            (receiver.url, "list_invoices", {"after": pay_desc}),
            (sender.url, "list_payments", {"order": "asc", "after": pay_desc}),
            (sender.url, "list_payments", {"after": pay_asc}),
            (receiver.url, "list_invoices", {"order": "asc", "after": inv_desc}),
            (receiver.url, "list_invoices", {"after": inv_asc}),
            (sender.url, "list_payments", {"after": "0x" + "11" * 32}),
            (receiver.url, "list_invoices", {"after": "0x" + "11" * 32}),
            (sender.url, "list_payments", {"after": "0x" + bad_version.hex()}),
            (sender.url, "list_payments", {"after": "0x" + bad_order.hex()}),
            (sender.url, "list_payments", {"after": "0x" + truncated.hex()}),
            (sender.url, "list_payments", {"after": "0x" + extended.hex()}),
            (sender.url, "list_payments", {"after": "0x"}),
            (sender.url, "list_payments", {"after": "0xzzzz"}),
        ]
        for url, method, payload in bad_cases:
            _, body = _raw_rpc(url, method, [payload])
            assert "error" in body, f"{method} should reject {payload}, got {body}"

        # 3. 确认后续正常翻页不受影响。
        next_pay = sender.list_payments(
            {"limit": "0x1", "order": "desc", "after": pay_desc}
        )
        next_inv = receiver.list_invoices(
            {"limit": "0x1", "order": "desc", "after": inv_desc}
        )
        assert len(next_pay["payments"]) == 1
        assert len(next_inv["invoices"]) == 1

    # TEST-MAP: LIST-TIME-09
    def test_rejects_unknown_fields_and_invalid_filters_with_null_compat(self):
        """
        1. 确保存在混合状态支付与发票记录。
        2. 提交废弃字段 status 与任意未知字段，验证两接口均返回 JSON-RPC -32602 Invalid params（unknown field）。
        3. 验证空对象 {} 与全可选字段显式 null 正常兼容，同时空 statuses: []、未知状态名与非法 order 均明确报错。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；构造 1 笔成功与 1 笔失败支付。
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()
        inv = receiver.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "unknown-field-seed",
                "expiry": hex(3600),
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        p_ok = sender.send_payment({"invoice": inv["invoice_address"]})
        self.wait_payment_state(self.fiber1, p_ok["payment_hash"], "Success", 60)

        fail_hash = "0x" + hashlib.sha256(b"list-time-09-fail").hexdigest()
        sender.send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(1),
                "payment_hash": fail_hash,
            }
        )
        self.wait_payment_state(self.fiber1, fail_hash, "Failed", 60)

        # 2. 废弃字段 status 与未知字段必须以 -32602 Invalid params 拒绝。
        for url, method, payload in (
            (sender.url, "list_payments", {"status": "Failed"}),
            (sender.url, "list_payments", {"bogus": 1}),
            (receiver.url, "list_invoices", {"status": "Open"}),
            (receiver.url, "list_invoices", {"bogus": 1}),
        ):
            _, body = _raw_rpc(url, method, [payload])
            assert body.get("error", {}).get("code") == -32602, body
            err_text = (
                str(body["error"].get("message", ""))
                + " "
                + str(body["error"].get("data", ""))
            ).lower()
            assert "unknown field" in err_text, body

        # 3. 空对象 {} 与显式 null 可选字段正常受理，非法过滤值全部拒绝。
        null_all = {
            "statuses": None,
            "created_at_start": None,
            "created_at_end": None,
            "order": None,
            "limit": None,
            "after": None,
            "tenant_id": None,
        }
        assert sender.list_payments({}) == sender.list_payments(null_all)
        assert receiver.list_invoices({}) == receiver.list_invoices(null_all)

        for url, method in (
            (sender.url, "list_payments"),
            (receiver.url, "list_invoices"),
        ):
            for bad_payload in (
                {"statuses": []},
                {"statuses": ["NoSuchStatus"]},
                {"order": "sideways"},
                {"limit": "0x0"},
            ):
                _, body = _raw_rpc(url, method, [bad_payload])
                assert "error" in body, f"{method} accepted {bad_payload}: {body}"


class TestListCreationTimeIsolated(FiberTest):
    """独立干净数据目录上的同毫秒决胜、满页/跨批/千条 EOF 与并发重试风暴回归。"""

    def setup_method(self, method):
        offset = 100
        self.fiber1_rpc_port = FiberTest.fiber1_rpc_port + offset
        self.fiber1_p2p_port = FiberTest.fiber1_p2p_port + offset
        self.fiber2_rpc_port = FiberTest.fiber2_rpc_port + offset
        self.fiber2_p2p_port = FiberTest.fiber2_p2p_port + offset
        super().setup_method(method)

    # TEST-MAP: LIST-TIME-02
    def test_same_millisecond_tie_breaking_desc_and_asc_exact_eof(self):
        """
        1. 单节点多线程并发批量创建发票，找到包含至少 3 张发票的同一 Unix 毫秒时间戳。
        2. 在该单点时间窗口内以 limit="0x1" 分别按 desc 与 asc 逐页翻尽，验证按 payment_hash 决胜、无漏无重且末页直接返回 last_cursor: null。
        """
        # 1. 拓扑：单节点 receiver(fiber2)；8 线程并发批量建单以产生同毫秒冲突。
        receiver = self.fiber2.get_client()

        def _create_one(idx):
            pre = "0x" + hashlib.sha256(f"same-ms-tie-{idx}".encode()).hexdigest()
            res = receiver.new_invoice(
                {
                    "amount": hex(1000),
                    "currency": "Fibd",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                    "expiry": hex(3600),
                }
            )
            return (
                res["invoice"]["data"]["payment_hash"],
                int(res["invoice"]["data"]["timestamp"], 16),
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            created = list(pool.map(_create_one, range(160)))

        by_ts = {}
        for payment_hash, ts in created:
            by_ts.setdefault(ts, []).append(payment_hash)
        multi_ts = next((ts for ts, hs in by_ts.items() if len(hs) >= 3), None)
        assert multi_ts is not None, "failed to observe >=3 invoices in same Unix ms"

        # 2. 单点时间窗口内按 limit=1 正倒序翻尽，确认哈希决胜且末页直接收口为 None。
        expected_asc = sorted(by_ts[multi_ts])
        expected_desc = list(reversed(expected_asc))

        desc_items, desc_pages = _drain_pages(
            receiver.list_invoices,
            {
                "created_at_start": hex(multi_ts),
                "created_at_end": hex(multi_ts),
                "order": "desc",
                "limit": "0x1",
            },
            "invoices",
        )
        asc_items, asc_pages = _drain_pages(
            receiver.list_invoices,
            {
                "created_at_start": hex(multi_ts),
                "created_at_end": hex(multi_ts),
                "order": "asc",
                "limit": "0x1",
            },
            "invoices",
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in desc_items] == (
            expected_desc
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in asc_items] == expected_asc
        assert len(desc_pages) == len(expected_desc) and desc_pages[-1][1] is None
        assert len(asc_pages) == len(expected_asc) and asc_pages[-1][1] is None

    # TEST-MAP: LIST-TIME-05
    def test_exact_eof_cross_batch_and_max_scan_pagination(self):
        """
        1. 建双节点通道，验证 list_payments 的无过滤 1/2、15/16 exact-EOF、过滤序列 [M1, N2, N3, M4, M5] 及跨单批（>100 条）不误判 EOF。
        2. 在独立节点上验证 list_invoices 的尾随惰性过期 lookahead exact-EOF、无过滤 15/16 与 500/501 exact-EOF、跨单批（>100 条）与跨千条预算（1,150 间隔 MAX_SCAN=1000 空页续翻），以及默认 15、超 500 截断与 limit=0 拒绝。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；测试 list_payments EOF 与跨批。
        self.open_channel(
            self.fiber1,
            self.fiber2,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        sender = self.fiber1.get_client()

        # 1a. 序列 [M1(Failed), N2(Success), N3(Success), M4(Failed), M5(Failed)]
        seq_hashes = []
        for idx, want_fail in enumerate((True, False, False, True, True)):
            if want_fail:
                fh = "0x" + hashlib.sha256(f"eof-pay-seq-{idx}".encode()).hexdigest()
                sender.send_payment(
                    {
                        "target_pubkey": self.fiber2.get_pubkey(),
                        "amount": hex(1),
                        "payment_hash": fh,
                    }
                )
                self.wait_payment_state(self.fiber1, fh, "Failed", 60)
                seq_hashes.append(fh)
            else:
                p = sender.send_payment(
                    {
                        "target_pubkey": self.fiber2.get_pubkey(),
                        "amount": hex(1_000),
                        "keysend": True,
                    }
                )
                self.wait_payment_state(self.fiber1, p["payment_hash"], "Success", 60)
                seq_hashes.append(p["payment_hash"])
            time.sleep(0.02)

        exp_seq_asc = [seq_hashes[0], seq_hashes[3], seq_hashes[4]]
        for order, exp in (("asc", exp_seq_asc), ("desc", list(reversed(exp_seq_asc)))):
            items, pages = _drain_pages(
                sender.list_payments,
                {"statuses": ["Failed"], "order": order, "limit": "0x1"},
                "payments",
            )
            assert [p["payment_hash"] for p in items] == exp
            assert [cnt for cnt, _ in pages] == [1, 1, 1]
            assert pages[-1][1] is None

        # 1b. 无过滤恰好 15 vs 16 条 exact-EOF
        for _ in range(10):
            p = sender.send_payment(
                {
                    "target_pubkey": self.fiber2.get_pubkey(),
                    "amount": hex(1_000),
                    "keysend": True,
                }
            )
            self.wait_payment_state(self.fiber1, p["payment_hash"], "Success", 60)
        for order in ("desc", "asc"):
            p15 = sender.list_payments({"order": order})
            assert len(p15["payments"]) == 15 and p15["last_cursor"] is None

        p16_tx = sender.send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(1_000),
                "keysend": True,
            }
        )
        self.wait_payment_state(self.fiber1, p16_tx["payment_hash"], "Success", 60)
        for order in ("desc", "asc"):
            pg1 = sender.list_payments({"order": order, "limit": "0xf"})
            assert len(pg1["payments"]) == 15 and pg1["last_cursor"] is not None
            pg2 = sender.list_payments(
                {"order": order, "limit": "0xf", "after": pg1["last_cursor"]}
            )
            assert len(pg2["payments"]) == 1 and pg2["last_cursor"] is None

        # 1c. 跨单批（>100 条）list_payments：[Failed_1, 105 条 Success, Failed_2]
        time.sleep(0.05)
        cb_start = int(time.time() * 1000)
        time.sleep(0.02)
        cb_f1 = "0x" + hashlib.sha256(b"cb-pay-f1").hexdigest()
        sender.send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(1),
                "payment_hash": cb_f1,
            }
        )
        self.wait_payment_state(self.fiber1, cb_f1, "Failed", 60)
        time.sleep(0.02)
        for _wave in range(21):
            wave_hashes = [
                sender.send_payment(
                    {
                        "target_pubkey": self.fiber2.get_pubkey(),
                        "amount": hex(1_000),
                        "keysend": True,
                    }
                )["payment_hash"]
                for _ in range(5)
            ]
            for wh in wave_hashes:
                self.wait_payment_state(self.fiber1, wh, "Success", 60)
        time.sleep(0.02)
        cb_f2 = "0x" + hashlib.sha256(b"cb-pay-f2").hexdigest()
        sender.send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(1),
                "payment_hash": cb_f2,
            }
        )
        self.wait_payment_state(self.fiber1, cb_f2, "Failed", 60)
        cb_end = int(time.time() * 1000) + 10

        for order, exp in (("asc", [cb_f1, cb_f2]), ("desc", [cb_f2, cb_f1])):
            items, pages = _drain_pages(
                sender.list_payments,
                {
                    "statuses": ["Failed"],
                    "created_at_start": hex(cb_start),
                    "created_at_end": hex(cb_end),
                    "order": order,
                    "limit": "0x1",
                },
                "payments",
            )
            assert [p["payment_hash"] for p in items] == exp
            assert pages[0][0] == 1 and pages[0][1] is not None
            assert pages[-1][1] is None

        # 2. 在 receiver(fiber2) 上验证 list_invoices 尾随惰性过期 lookahead、15/16、500/501、>100 与 >1,000（1,150 间隔）EOF。
        receiver = self.fiber2.get_client()
        lazy_t_start = int(time.time() * 1000)
        o1 = receiver.new_invoice(
            {
                "amount": hex(1000),
                "currency": "Fibd",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )["invoice"]["data"]["payment_hash"]
        time.sleep(0.02)
        for _ in range(2):
            receiver.new_invoice(
                {
                    "amount": hex(1000),
                    "currency": "Fibd",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                    "expiry": hex(1),
                }
            )
            time.sleep(0.02)
        lazy_t_end = int(time.time() * 1000) + 10
        time.sleep(2.2)

        for order in ("asc", "desc"):
            res = receiver.list_invoices(
                {
                    "statuses": ["Open"],
                    "created_at_start": hex(lazy_t_start),
                    "created_at_end": hex(lazy_t_end),
                    "order": order,
                    "limit": "0x1",
                }
            )
            assert [x["invoice"]["data"]["payment_hash"] for x in res["invoices"]] == [
                o1
            ]
            assert res["last_cursor"] is None

        # 清理时间窗口外独立节点用于精确计数（15/16、500/501、1,150 间隔 MAX_SCAN=1000）
        bulk_node = self.start_new_fiber(self.generate_account(10000))
        bulk = bulk_node.get_client()

        def _bulk_open(start_idx, count):
            def _one(i):
                pre = "0x" + hashlib.sha256(f"eof-bulk-{i}".encode()).hexdigest()
                bulk.new_invoice(
                    {
                        "amount": hex(1000),
                        "currency": "Fibd",
                        "payment_preimage": pre,
                        "hash_algorithm": "sha256",
                        "expiry": hex(3600),
                    }
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_one, range(start_idx, start_idx + count)))

        m1 = bulk.new_invoice(
            {
                "amount": hex(1000),
                "currency": "Fibd",
                "payment_preimage": "0x" + "a1" * 32,
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )["invoice"]["data"]["payment_hash"]
        bulk.cancel_invoice({"payment_hash": m1})
        time.sleep(0.02)

        # 2a. 精确 15 vs 16 条
        _bulk_open(0, 14)
        for order in ("desc", "asc"):
            r15 = bulk.list_invoices({"order": order})
            assert len(r15["invoices"]) == 15 and r15["last_cursor"] is None
        _bulk_open(14, 1)
        for order in ("desc", "asc"):
            r16_1 = bulk.list_invoices({"order": order, "limit": "0xf"})
            assert len(r16_1["invoices"]) == 15 and r16_1["last_cursor"] is not None
            r16_2 = bulk.list_invoices(
                {"order": order, "limit": "0xf", "after": r16_1["last_cursor"]}
            )
            assert len(r16_2["invoices"]) == 1 and r16_2["last_cursor"] is None

        # 2b. 精确 500 vs 501 条（当前 1 + 15 = 16，再补 484 条达 500）
        _bulk_open(15, 484)
        for order in ("desc", "asc"):
            r500 = bulk.list_invoices({"order": order, "limit": "0x1f4"})
            assert len(r500["invoices"]) == 500 and r500["last_cursor"] is None
        _bulk_open(499, 1)
        for order in ("desc", "asc"):
            r501_1 = bulk.list_invoices({"order": order, "limit": "0x1f4"})
            assert len(r501_1["invoices"]) == 500 and r501_1["last_cursor"] is not None
            r501_2 = bulk.list_invoices(
                {"order": order, "limit": "0x1f4", "after": r501_1["last_cursor"]}
            )
            assert len(r501_2["invoices"]) == 1 and r501_2["last_cursor"] is None

        # 2c. 补足 1,150 条 Open 后追加 m2（Cancelled）-> 验证跨 MAX_SCAN=1000 空页续翻（limit=1）
        _bulk_open(500, 650)
        time.sleep(0.02)
        m2 = bulk.new_invoice(
            {
                "amount": hex(1000),
                "currency": "Fibd",
                "payment_preimage": "0x" + "a2" * 32,
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )["invoice"]["data"]["payment_hash"]
        bulk.cancel_invoice({"payment_hash": m2})

        for order, exp in (("desc", [m2, m1]), ("asc", [m1, m2])):
            items, pages = _drain_pages(
                bulk.list_invoices,
                {"statuses": ["Cancelled"], "order": order, "limit": "0x1"},
                "invoices",
            )
            assert [i["invoice"]["data"]["payment_hash"] for i in items] == exp
            assert any(cnt == 0 and cur is not None for cnt, cur in pages)
            assert pages[-1][1] is None

        # 2d. 默认 limit=15、limit>500 截断为 500、limit=0 报错
        assert len(bulk.list_invoices({})["invoices"]) == 15
        assert len(bulk.list_invoices({"limit": "0x3e8"})["invoices"]) == 500
        assert len(bulk.list_invoices({"limit": hex(U64_MAX)})["invoices"]) == 500
        with pytest.raises(Exception):
            bulk.list_invoices({"limit": "0x0"})

    # TEST-MAP: LIST-TIME-07
    def test_payment_retry_replaces_old_index_and_concurrent_pagination(self):
        """
        1. 建双节点通道；以同一 payment_hash 先欠额触发 Failed（t1），间隔后全额重试至 Success（t2 > t1），验证旧时间戳索引已原子清除且无重复条目。
        2. 对多笔发票发起连续失败重试风暴的同时并发运行高频 desc/asc 分页与有界时间窗 list_payments，确认零报错、无重复且无时间窗越界泄露。
        3. 在分页遍历 Open 发票中途取消后续未翻到的发票并插入新发票，确认不报错、不重复不死循环且重头扫描可见新发票。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；同哈希重试替换旧时间戳索引。
        self.open_channel(
            self.fiber1,
            self.fiber2,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()

        retry_pre = self.generate_random_preimage()
        retry_hash = calculate_payment_hash(retry_pre, "sha256")
        retry_inv = receiver.new_invoice(
            {
                "amount": hex(2_000_000),
                "currency": "Fibd",
                "payment_preimage": retry_pre,
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )
        sender.send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(1),
                "payment_hash": retry_hash,
            }
        )
        self.wait_payment_state(self.fiber1, retry_hash, "Failed", 60)
        t1 = int(sender.get_payment({"payment_hash": retry_hash})["created_at"], 16)
        time.sleep(0.05)

        sender.send_payment({"invoice": retry_inv["invoice_address"]})
        self.wait_payment_state(self.fiber1, retry_hash, "Success", 60)
        t2 = int(sender.get_payment({"payment_hash": retry_hash})["created_at"], 16)
        assert t2 > t1

        all_after = sender.list_payments({"limit": hex(100)})["payments"]
        occurrences = [p for p in all_after if p["payment_hash"] == retry_hash]
        assert len(occurrences) == 1 and occurrences[0]["status"] == "Success"
        assert all_after[0]["payment_hash"] == retry_hash
        at_t1 = sender.list_payments(
            {"created_at_start": hex(t1), "created_at_end": hex(t1)}
        )["payments"]
        assert not any(p["payment_hash"] == retry_hash for p in at_t1)

        # 2. 并发失败重试风暴期间高频翻页 + 有界时间窗核对。
        storm_invs = []
        for _ in range(5):
            pre = self.generate_random_preimage()
            ph = calculate_payment_hash(pre, "sha256")
            inv = receiver.new_invoice(
                {
                    "amount": hex(2_000_000),
                    "currency": "Fibd",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                    "expiry": hex(3600),
                }
            )
            storm_invs.append((ph, inv["invoice_address"]))

        stop_readers = threading.Event()
        reader_errors = []
        scan_counts = {"desc": 0, "asc": 0}
        win_start = int(time.time() * 1000) - 2000

        def _reader(order):
            while not stop_readers.is_set():
                try:
                    cur = None
                    for _ in range(25):
                        params = {"order": order, "limit": "0x3"}
                        if cur is not None:
                            params["after"] = cur
                        code, body = _raw_rpc(sender.url, "list_payments", [params])
                        if code != 200 or "error" in body:
                            reader_errors.append(f"{order} rpc error: {body}")
                            break
                        pays = body["result"]["payments"]
                        ks = [
                            (int(p["created_at"], 16), p["payment_hash"]) for p in pays
                        ]
                        if ks != sorted(ks, reverse=(order == "desc")) or len(
                            {p["payment_hash"] for p in pays}
                        ) != len(pays):
                            reader_errors.append(f"{order} page order/dup: {ks}")
                        cur = body["result"]["last_cursor"]
                        if cur is None:
                            break
                    scan_counts[order] += 1

                    w_end = int(time.time() * 1000) - 50
                    code, body = _raw_rpc(
                        sender.url,
                        "list_payments",
                        [
                            {
                                "order": order,
                                "created_at_start": hex(win_start),
                                "created_at_end": hex(w_end),
                                "limit": "0x64",
                            }
                        ],
                    )
                    if code != 200 or "error" in body:
                        reader_errors.append(f"{order} window error: {body}")
                    else:
                        for p in body["result"]["payments"]:
                            ts = int(p["created_at"], 16)
                            if not (win_start <= ts <= w_end):
                                reader_errors.append(
                                    f"{order} out-of-window {p['payment_hash']} ts={ts}"
                                )
                except Exception as exc:
                    reader_errors.append(f"{order} exception: {exc}")

        threads = [
            threading.Thread(target=_reader, args=(order,), daemon=True)
            for order in ("desc", "asc")
        ]
        for t in threads:
            t.start()
        try:
            for ph, inv_addr in storm_invs:
                sender.send_payment(
                    {
                        "target_pubkey": self.fiber2.get_pubkey(),
                        "amount": hex(1),
                        "payment_hash": ph,
                    }
                )
                self.wait_payment_state(self.fiber1, ph, "Failed", 60)
                time.sleep(0.03)
                sender.send_payment({"invoice": inv_addr})
                self.wait_payment_state(self.fiber1, ph, "Success", 60)
        finally:
            stop_readers.set()
            for t in threads:
                t.join(timeout=10)

        assert reader_errors == [], reader_errors[:5]
        assert scan_counts["desc"] >= 3 and scan_counts["asc"] >= 3
        final_desc, _ = _drain_pages(
            sender.list_payments, {"order": "desc", "limit": "0x4"}, "payments"
        )
        final_asc, _ = _drain_pages(
            sender.list_payments, {"order": "asc", "limit": "0x4"}, "payments"
        )
        desc_hashes = [p["payment_hash"] for p in final_desc]
        asc_hashes = [p["payment_hash"] for p in final_asc]
        assert len(desc_hashes) == len(set(desc_hashes))
        assert desc_hashes == list(reversed(asc_hashes))
        assert all(desc_hashes.count(ph) == 1 for ph, _ in storm_invs)

        # 3. 发票分页中途取消后续 Open 发票并插入新发票。
        time.sleep(0.05)
        inv_win_start = int(time.time() * 1000)
        open_hashes = []
        for idx in range(4):
            inv = receiver.new_invoice(
                {
                    "amount": hex(1000),
                    "currency": "Fibd",
                    "description": f"mid-page-{idx}",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                    "expiry": hex(3600),
                }
            )
            open_hashes.append(inv["invoice"]["data"]["payment_hash"])
            time.sleep(0.02)

        pg1 = receiver.list_invoices(
            {
                "statuses": ["Open"],
                "created_at_start": hex(inv_win_start),
                "order": "asc",
                "limit": "0x2",
            }
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in pg1["invoices"]] == (
            open_hashes[:2]
        )
        assert pg1["last_cursor"] is not None

        # 取消第 3 张并新增第 5 张
        receiver.cancel_invoice({"payment_hash": open_hashes[2]})
        self.wait_invoice_state(self.fiber2, open_hashes[2], "Cancelled", 30, 1)
        new_inv = receiver.new_invoice(
            {
                "amount": hex(1000),
                "currency": "Fibd",
                "description": "mid-page-new",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )
        new_hash = new_inv["invoice"]["data"]["payment_hash"]

        rest, _ = _drain_pages(
            receiver.list_invoices,
            {
                "statuses": ["Open"],
                "created_at_start": hex(inv_win_start),
                "order": "asc",
                "limit": "0x2",
                "after": pg1["last_cursor"],
            },
            "invoices",
        )
        rest_hashes = [i["invoice"]["data"]["payment_hash"] for i in rest]
        assert open_hashes[2] not in rest_hashes
        assert open_hashes[3] in rest_hashes
        assert len(rest_hashes) == len(set(rest_hashes))

        fresh_all = receiver.list_invoices(
            {
                "statuses": ["Open"],
                "created_at_start": hex(inv_win_start),
                "order": "asc",
                "limit": "0x10",
            }
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in fresh_all["invoices"]
        ] == [
            open_hashes[0],
            open_hashes[1],
            open_hashes[3],
            new_hash,
        ]
