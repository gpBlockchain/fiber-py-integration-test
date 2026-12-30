import time

import pytest

from framework.basic_share_fiber import SharedFiberTest
from framework.fnn_cli import FnnCli


class TestCliInvoice(SharedFiberTest):
    """Test invoice commands via fnn-cli."""

    def test_new_invoice_and_parse(self):
        """Create invoice via CLI, then parse it back."""
        cli2 = FnnCli(f"http://127.0.0.1:{self.fiber2.rpc_port}")
        preimage = self.generate_random_preimage()
        amount = 10 * 100000000

        invoice_result = cli2.new_invoice(
            amount=amount,
            currency="Fibd",
            description="cli test invoice",
            payment_preimage=preimage,
            hash_algorithm="sha256",
        )
        assert "invoice_address" in invoice_result
        invoice_addr = invoice_result["invoice_address"]

        parsed = cli2.parse_invoice(invoice_addr)
        assert "invoice" in parsed
        assert parsed["invoice"]["currency"] == "Fibd"
        assert parsed["invoice"]["amount"] == hex(amount)

    def test_new_invoice_cli_vs_rpc(self):
        """Invoice created via CLI should be retrievable via RPC."""
        cli2 = FnnCli(f"http://127.0.0.1:{self.fiber2.rpc_port}")
        preimage = self.generate_random_preimage()

        invoice_result = cli2.new_invoice(
            amount=5 * 100000000,
            currency="Fibd",
            description="cli-rpc cross test",
            payment_preimage=preimage,
            hash_algorithm="sha256",
        )

        parsed = self.fiber2.get_client().parse_invoice(
            {"invoice": invoice_result["invoice_address"]}
        )
        assert parsed is not None
        assert "invoice" in parsed

        payment_hash = parsed["invoice"]["data"]["payment_hash"]
        got_invoice = self.fiber2.get_client().get_invoice(
            {"payment_hash": payment_hash}
        )
        assert got_invoice["status"] == "Open"

    def test_get_invoice_via_cli(self):
        """Create invoice via RPC, retrieve it via CLI."""
        preimage = self.generate_random_preimage()
        invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(8 * 100000000),
                "currency": "Fibd",
                "description": "rpc created, cli retrieved",
                "payment_preimage": preimage,
                "hash_algorithm": "sha256",
            }
        )
        parsed = self.fiber2.get_client().parse_invoice(
            {"invoice": invoice["invoice_address"]}
        )
        payment_hash = parsed["invoice"]["data"]["payment_hash"]

        cli2 = FnnCli(f"http://127.0.0.1:{self.fiber2.rpc_port}")
        cli_invoice = cli2.get_invoice(payment_hash)
        assert cli_invoice["status"] == "Open"

    def test_cancel_invoice_via_cli(self):
        """Create invoice via RPC, cancel it via CLI."""
        preimage = self.generate_random_preimage()
        invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(3 * 100000000),
                "currency": "Fibd",
                "description": "to be cancelled",
                "payment_preimage": preimage,
                "hash_algorithm": "sha256",
            }
        )
        parsed = self.fiber2.get_client().parse_invoice(
            {"invoice": invoice["invoice_address"]}
        )
        payment_hash = parsed["invoice"]["data"]["payment_hash"]

        cli2 = FnnCli(f"http://127.0.0.1:{self.fiber2.rpc_port}")
        cli2.cancel_invoice(payment_hash)

        cli_invoice = cli2.get_invoice(payment_hash)
        assert cli_invoice["status"] == "Cancelled"

    def test_new_invoice_with_expiry(self):
        """Create invoice with custom expiry via CLI."""
        cli2 = FnnCli(f"http://127.0.0.1:{self.fiber2.rpc_port}")
        preimage = self.generate_random_preimage()

        invoice_result = cli2.new_invoice(
            amount=1 * 100000000,
            currency="Fibd",
            description="expiry test",
            payment_preimage=preimage,
            hash_algorithm="sha256",
            expiry=7200,
        )
        assert "invoice_address" in invoice_result

        parsed = cli2.parse_invoice(invoice_result["invoice_address"])
        attrs = parsed["invoice"]["data"]["attrs"]
        expiry_found = False
        for attr in attrs:
            if isinstance(attr, dict):
                for key in attr:
                    if "expiry" in key.lower() or "Expiry" in key:
                        expiry_found = True
                        break
            if expiry_found:
                break
        assert (
            expiry_found
        ), f"Expiry attribute should be present in parsed invoice, got attrs: {attrs}"

    # TEST-MAP: INV-LIST-09
    def test_list_invoices_via_cli(self):
        """
        1. 在独立时间窗口内通过 fiber2 按间隔依次创建 3 张发票（2 张 Open、1 张 Cancelled）。
        2. 通过 fnn-cli invoice list_invoices 执行无过滤、默认倒序与 --order asc、组合状态与时间区间（含 2^64 上界）及 --limit/--after 分页查询，并与 JSON-RPC 结果逐页比对。
        3. 通过 fnn-cli 提交 --limit 0、--statuses [] 与 --limit 0x2 非法参数，确认均以非零退出码拒绝。
        """
        # 1. 留出独立时间间隔后依次创建 3 张发票，取消第 3 张以构造多状态过滤输入。
        time.sleep(0.05)
        cli2 = FnnCli(f"http://127.0.0.1:{self.fiber2.rpc_port}")
        rpc2 = self.fiber2.get_client()

        created = []
        for idx in range(3):
            inv = rpc2.new_invoice(
                {
                    "amount": hex((idx + 1) * 100000000),
                    "currency": "Fibd",
                    "description": f"cli list_invoices {idx}",
                    "expiry": hex(3600),
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                }
            )
            created.append(
                (
                    inv["invoice"]["data"]["payment_hash"],
                    int(inv["invoice"]["data"]["timestamp"], 16),
                )
            )
            time.sleep(0.025)
        win_start = min(ts for _, ts in created)
        win_end = max(ts for _, ts in created)
        time.sleep(0.05)

        cancelled_hash = created[2][0]
        open_asc = [created[0][0], created[1][0]]
        open_desc = [created[1][0], created[0][0]]
        rpc2.cancel_invoice({"payment_hash": cancelled_hash})
        self.wait_invoice_state(self.fiber2, cancelled_hash, "Cancelled", 30, 1)

        # 2. 通过 fnn-cli 验证无过滤、默认 desc / 显式 asc、u128 时间边界及 --limit 1 / --after 精确 EOF 翻页。
        cli_all = cli2.list_invoices(limit=500)
        cli_all_hashes = {
            i["invoice"]["data"]["payment_hash"] for i in cli_all["invoices"]
        }
        assert {h for h, _ in created}.issubset(cli_all_hashes)

        page1 = cli2.list_invoices(
            statuses=["Open"],
            created_at_start=win_start,
            created_at_end=win_end,
            limit=1,
        )
        rpc_page1 = rpc2.list_invoices(
            {
                "statuses": ["Open"],
                "created_at_start": hex(win_start),
                "created_at_end": hex(win_end),
                "limit": "0x1",
            }
        )
        assert page1 == rpc_page1
        assert [i["invoice"]["data"]["payment_hash"] for i in page1["invoices"]] == [
            open_desc[0]
        ]
        assert isinstance(page1["last_cursor"], str) and page1[
            "last_cursor"
        ].startswith("0x")

        page2 = cli2.list_invoices(
            statuses=["Open"],
            created_at_start=win_start,
            created_at_end=win_end,
            limit=1,
            after=page1["last_cursor"],
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in page2["invoices"]] == [
            open_desc[1]
        ]
        assert page2["last_cursor"] is None

        asc_all = cli2.list_invoices(
            statuses=["Open"],
            created_at_start=win_start,
            created_at_end=win_end,
            order="asc",
            limit=10,
        )
        assert [i["invoice"]["data"]["payment_hash"] for i in asc_all["invoices"]] == (
            open_asc
        )
        assert asc_all["last_cursor"] is None

        u64_gt = 1 << 64
        assert cli2.list_invoices(created_at_start=u64_gt) == {
            "invoices": [],
            "last_cursor": None,
        }
        assert {h for h, _ in created}.issubset(
            {
                i["invoice"]["data"]["payment_hash"]
                for i in cli2.list_invoices(created_at_end=u64_gt, limit=500)[
                    "invoices"
                ]
            }
        )

        # 3. 负向 CLI 参数（limit=0、statuses=[]、十六进制 limit=0x2）均须失败报错。
        for bad_kwargs, expected_substr in (
            ({"limit": 0}, "limit must be positive"),
            ({"statuses": []}, "statuses must not be empty"),
            ({"limit": "0x2"}, "Invalid limit"),
        ):
            with pytest.raises(Exception) as exc_info:
                cli2.list_invoices(**bad_kwargs)
            assert expected_substr in str(exc_info.value), exc_info.value
