"""nervosnetwork/fiber#1945: fnn-cli 双列表命令（含 u128 时间边界与废弃参数拒绝）及 BiscuitAuth 权限/租户边界回归。"""

import subprocess
import time

import pytest
import requests

from framework.basic_fiber import FiberTest
from framework.fnn_cli import FnnCli

CKB = 100_000_000
U64_MAX_PLUS_1 = 1 << 64

# 复用 test_cases/fiber/BiscuitAuth/test_auth.py 的固定测试 Ed25519 公钥，零外部 biscuit CLI 依赖。
BISCUIT_PUBLIC_KEY = (
    "ed25519/383faaf0aff783efe70479ff34d645ba0d3d729e541b55b17d6344c551bcb1cd"
)
# read("invoices");
TOKEN_READ_INVOICES = (
    "EoEBChcKCGludm9pY2VzGAMiCQoHCAASAxiACBIkCAASIOeiSORODV-UwBYIOYh2nzjSAUlZg"
    "PH9EGB4siLnckkQGkCYwAeFrE0pb9ZGDWVOF9MQfUJz58ZOuF34xFC1icBhNE6fsoVEDnnRQk"
    "TnOQno00fEK25Y9kloZZFc9k_ku2UOIiIKIEEb30sgju9SG2GO1ku_kXRcfGh5fnvMnvMMbNVTDkOB"
)
# read("payments");
TOKEN_READ_PAYMENTS = (
    "EoEBChcKCHBheW1lbnRzGAMiCQoHCAASAxiACBIkCAASIKmiaz9hs5BQE3pKJDQmwkV_fqsHe"
    "fOKpBUOkrDQUtWSGkDNS4yeY3nqhewY3gZNkXwzda38DEarVs4HGykJVhSQz3evwhx4RgpHfg"
    "Nh6MWH7gc5aG6Zc1BRgKN3mKfnbqEJIiIKIEyZUEWkiyYhOXCzxgNPYktHb7EeR-Oe2XbCzxprgZdi"
)
# read("lsp");
TOKEN_READ_LSP = (
    "EnwKEgoDbHNwGAMiCQoHCAASAxiACBIkCAASIEKl7Wtufb6EphUQS7WdWA8xL6d6cFhjYvjg2"
    "WN6tp8cGkD1fj6uxDs0GN0rE-Df6gG8oybFMgdsaHPipTudBF2rd76V06eszHCepy15R9iJo_"
    "yQsNtrnt6sG45mH_SJoWAKIiIKIDuUC_GdG8nPPksHiiGhChTU9c92gJZMKPgJKwA-18z8"
)
# read("invoices"); read("payments"); read("lsp");
TOKEN_READ_ALL = (
    "EqYBCjwKCGludm9pY2VzCghwYXltZW50cwoDbHNwGAMiCQoHCAASAxiACCIJCgcIABIDGIEII"
    "gkKBwgAEgMYgggSJAgAEiB8TSQYfbk_lOjNjdU5VKSwbIs5-PtDhw6sPmOmex4yqhpAneFMXy"
    "doaPPb7opo3WCxQTolYBiNLa9v3qj6Wd8bqwNC4w0HEQSl3V3qH1g9scmf8XUGXdjIcrJeHiO"
    "4SEe5BCIiCiC4f5-DyA79cQ8m5-pUeBdaWS1NPphCNw1iCK5_ycEVcg=="
)
# tenant("u1"); read("invoices"); read("payments");
TOKEN_TENANT_U1 = (
    "EqUBCjsKAnUxCghpbnZvaWNlcwoIcGF5bWVudHMYAyIJCgcICBIDGIAIIgkKBwgAEgMYgQgiC"
    "QoHCAASAxiCCBIkCAASIIOHgRFe7gZEMYDdQ2muTCu6sfJH62Hh3OHkbV2jJi15GkCLVzsHpt"
    "C0FhLqyiJH_rgpyedUhV6nlC3-CUx70XJwrxk0Cs7oYjH3fLjqy16k4Yg-_Z3Xk4MR0iagGQW"
    "8Se4EIiIKIOTLzYvhFM8bH2-zZIoUa744OZS-f1WjoeycbsZW2A-j"
)


def _raw_rpc(url, method, params, token=None, timeout=30):
    headers = {"content-type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.post(
        url,
        json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params},
        headers=headers,
        timeout=timeout,
    )
    return resp.status_code, resp.json()


class TestListCliAndBiscuitAuth(FiberTest):
    """验证 fnn-cli 双列表命令（含 u128 时间边界）与 BiscuitAuth 权限/租户边界。"""

    def setup_method(self, method):
        offset = 400
        self.fiber1_rpc_port = FiberTest.fiber1_rpc_port + offset
        self.fiber1_p2p_port = FiberTest.fiber1_p2p_port + offset
        self.fiber2_rpc_port = FiberTest.fiber2_rpc_port + offset
        self.fiber2_p2p_port = FiberTest.fiber2_p2p_port + offset
        super().setup_method(method)

    # TEST-MAP: LIST-TIME-11
    def test_cli_and_biscuit_auth_for_list_invoices_and_payments(self):
        """
        1. 双节点通道 Ready；创建多张多状态发票并完成多笔付款。
        2. 通过 fnn-cli 调用 invoice list_invoices 与 payment list_payments（含 --statuses、--created-at-start/end 含 2^64、--order、--limit、--after），与 JSON-RPC 对照，并确认旧参数 --status 被 CLI 拒绝。
        3. 开启 Biscuit 鉴权重启发送节点，验证无 token、单权限 token、三权 token 与租户 token 在常规查询及 created_at_start = 2^64 查询下均严格遵守授权与 tenant_id 边界。
        """
        # 1. 拓扑：sender(fiber1) --(500 CKB, 公开)--> receiver(fiber2)；构造多条发票与支付。
        self.open_channel(
            self.fiber1,
            self.fiber2,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        sender = self.fiber1.get_client()
        receiver = self.fiber2.get_client()

        for idx in range(3):
            inv = receiver.new_invoice(
                {
                    "amount": hex(1_000_000),
                    "currency": "Fibd",
                    "description": f"cli-auth-{idx}",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                    "expiry": hex(3600),
                }
            )
            if idx < 2:
                p = sender.send_payment({"invoice": inv["invoice_address"]})
                self.wait_payment_state(self.fiber1, p["payment_hash"], "Success", 60)
            else:
                receiver.cancel_invoice(
                    {"payment_hash": inv["invoice"]["data"]["payment_hash"]}
                )
            time.sleep(0.025)

        # 2. 验证 fnn-cli 双列表命令、u128 时间边界（2^64）与废弃 --status 参数拒绝。
        cli_sender = FnnCli(sender.url)
        cli_receiver = FnnCli(receiver.url)

        cli_p1 = cli_sender.list_payments(
            statuses=["Success", "Failed"], order="asc", limit=1
        )
        rpc_p1 = sender.list_payments(
            {"statuses": ["Success", "Failed"], "order": "asc", "limit": "0x1"}
        )
        assert cli_p1 == rpc_p1
        assert len(cli_p1["payments"]) == 1 and cli_p1["last_cursor"] is not None

        cli_p2 = cli_sender.list_payments(
            statuses=["Success", "Failed"],
            order="asc",
            limit=1,
            after=cli_p1["last_cursor"],
        )
        assert len(cli_p2["payments"]) == 1 and cli_p2["last_cursor"] is None

        cli_p_u128_end = cli_sender.list_payments(
            created_at_end=U64_MAX_PLUS_1, limit=50
        )
        assert len(cli_p_u128_end["payments"]) == 2
        assert cli_sender.list_payments(created_at_start=U64_MAX_PLUS_1) == {
            "payments": [],
            "last_cursor": None,
        }

        cli_i1 = cli_receiver.list_invoices(
            statuses=["Paid", "Cancelled"], order="asc", limit=2
        )
        rpc_i1 = receiver.list_invoices(
            {"statuses": ["Paid", "Cancelled"], "order": "asc", "limit": "0x2"}
        )
        assert cli_i1 == rpc_i1
        assert len(cli_i1["invoices"]) == 2 and cli_i1["last_cursor"] is not None
        cli_i2 = cli_receiver.list_invoices(
            statuses=["Paid", "Cancelled"],
            order="asc",
            limit=2,
            after=cli_i1["last_cursor"],
        )
        assert len(cli_i2["invoices"]) == 1 and cli_i2["last_cursor"] is None
        assert (
            len(
                cli_receiver.list_invoices(created_at_end=U64_MAX_PLUS_1, limit=50)[
                    "invoices"
                ]
            )
            == 3
        )
        assert cli_receiver.list_invoices(created_at_start=U64_MAX_PLUS_1) == {
            "invoices": [],
            "last_cursor": None,
        }

        old_flag = subprocess.run(
            [
                cli_sender.bin_path,
                "--url",
                sender.url,
                "payment",
                "list_payments",
                "--status",
                "Success",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert old_flag.returncode != 0, old_flag.stdout + old_flag.stderr

        # 3. 开启 Biscuit 鉴权重启 sender，核对权限矩阵与 created_at_start = 2^64 不绕过鉴权。
        self.fiber1.stop()
        self.fiber1.start(rpc_biscuit_public_key=BISCUIT_PUBLIC_KEY)
        auth_url = self.fiber1.get_client().url
        u64_gt_hex = hex(U64_MAX_PLUS_1)

        matrix = [
            (None, "list_payments", [{}], False),
            (None, "list_payments", [{"created_at_start": u64_gt_hex}], False),
            (TOKEN_READ_INVOICES, "list_invoices", [{}], True),
            (TOKEN_READ_INVOICES, "list_payments", [{}], False),
            (
                TOKEN_READ_INVOICES,
                "list_payments",
                [{"created_at_start": u64_gt_hex}],
                False,
            ),
            (TOKEN_READ_PAYMENTS, "list_payments", [{}], True),
            (
                TOKEN_READ_PAYMENTS,
                "list_payments",
                [{"created_at_start": u64_gt_hex}],
                True,
            ),
            (TOKEN_READ_PAYMENTS, "list_invoices", [{}], False),
            (TOKEN_READ_PAYMENTS, "list_payments", [{"tenant_id": "u1"}], False),
            (
                TOKEN_READ_PAYMENTS,
                "list_payments",
                [{"tenant_id": "u1", "created_at_start": u64_gt_hex}],
                False,
            ),
            (TOKEN_READ_LSP, "list_payments", [{"tenant_id": "u1"}], False),
            (TOKEN_READ_ALL, "list_payments", [{"tenant_id": "u1"}], False),
            (
                TOKEN_READ_ALL,
                "list_payments",
                [{"tenant_id": "u1", "created_at_start": u64_gt_hex}],
                False,
            ),
            (TOKEN_READ_ALL, "list_invoices", [{"tenant_id": "u1"}], False),
            (TOKEN_TENANT_U1, "list_payments", [{}], False),
            (
                TOKEN_TENANT_U1,
                "list_payments",
                [{"created_at_start": u64_gt_hex}],
                False,
            ),
            (TOKEN_TENANT_U1, "list_invoices", [{}], False),
        ]
        for token, method, params, expect_ok in matrix:
            _code, body = _raw_rpc(auth_url, method, params, token=token)
            assert (
                "result" in body
            ) == expect_ok, (
                f"method={method} params={params} expect_ok={expect_ok} got={body}"
            )
