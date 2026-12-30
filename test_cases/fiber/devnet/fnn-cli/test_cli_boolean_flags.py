"""Black-box regressions for fnn-cli boolean flag parsing and validation.

Covers nervosnetwork/fiber#1937 and nervosnetwork/fiber#1940:
- Bare boolean flags always mean true regardless of RPC omitted defaults.
- Invalid boolean values are rejected client-side before any RPC side effect.
- Explicit true/false and omitted boolean flags preserve expected end-to-end behavior.
"""

import os
import subprocess
import tempfile
import time

import pytest

from framework.basic_share_fiber import SharedFiberTest
from framework.fnn_cli import FnnCli

CKB = 100_000_000


class TestCliBooleanFlags(SharedFiberTest):
    """Verify fnn-cli bare boolean flags, invalid value rejection, and omitted defaults."""

    def setUp(self):
        """One-time baseline channel setup shared across tests in this class."""
        if getattr(TestCliBooleanFlags, "_channel_inited", False):
            return
        self.open_channel(self.fiber1, self.fiber2, 200 * CKB, 100 * CKB)
        channels = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey()}
        )["channels"]
        assert len(channels) == 1, f"expected 1 baseline channel, got {channels}"
        TestCliBooleanFlags._baseline_channel_id = channels[0]["channel_id"]
        TestCliBooleanFlags._channel_inited = True

    def _get_channel(self, fiber, channel_id, include_closed=False):
        params = {"include_closed": include_closed} if include_closed else {}
        for ch in fiber.get_client().list_channels(params)["channels"]:
            if ch["channel_id"] == channel_id:
                return ch
        return None

    def _get_channel_balances(self, channel_id):
        ch1 = self._get_channel(self.fiber1, channel_id)
        ch2 = self._get_channel(self.fiber2, channel_id)
        assert ch1 is not None, f"fiber1 missing channel {channel_id}"
        assert ch2 is not None, f"fiber2 missing channel {channel_id}"
        return (
            int(ch1["local_balance"], 16),
            int(ch1["remote_balance"], 16),
            int(ch2["local_balance"], 16),
            int(ch2["remote_balance"], 16),
        )

    def _run_cli_raw(self, cli, args, *, stdin_text=None, env_override=None):
        cmd = [
            cli.bin_path,
            "--url",
            cli.rpc_url,
            "--output-format",
            "json",
            "--color",
            "never",
            *args,
        ]
        run_env = os.environ.copy()
        if env_override:
            run_env.update(env_override)
        return subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=30,
            env=run_env,
        )

    def _wait_channel_state(
        self, fiber, channel_id, expected_state, *, include_closed=False, timeout=90
    ):
        deadline = time.monotonic() + timeout
        last_state = None
        while time.monotonic() < deadline:
            ch = self._get_channel(fiber, channel_id, include_closed=include_closed)
            if ch is not None:
                last_state = ch["state"]["state_name"]
                if last_state == expected_state:
                    return ch
            time.sleep(1)
        raise AssertionError(
            f"channel {channel_id} did not reach {expected_state} within {timeout}s "
            f"(last_state={last_state})"
        )

    def _wait_channel_field(
        self, fiber, channel_id, field, expected_value, *, timeout=30
    ):
        deadline = time.monotonic() + timeout
        last_value = None
        while time.monotonic() < deadline:
            ch = self._get_channel(fiber, channel_id)
            if ch is not None:
                last_value = ch.get(field)
                if last_value == expected_value:
                    return ch
            time.sleep(0.5)
        raise AssertionError(
            f"channel {channel_id} field {field} did not become {expected_value!r} "
            f"within {timeout}s (last_value={last_value!r})"
        )

    # TEST-MAP: CLI-BOOL-01
    def test_send_payment_bare_dry_run_and_keysend(self):
        """双节点拓扑 fiber1 --(200/100 CKB 公开通道)--> fiber2，验证付款命令裸布尔开关。

        1. 在 fiber2 创建 1 CKB 普通发票并记录双端通道初始余额。
        2. 通过 fnn-cli 依次执行尾置裸 --dry-run、前置裸 --dry-run --invoice 及显式 --dry-run=true，
           断言双端余额不变、fiber1 无付款会话、fiber2 发票保持 Open。
        3. 省略 --dry-run 执行真实付款，再新建 1 CKB 发票以显式 --dry-run false 付款，
           验证双端发票变为 Paid 且余额各精确转移 1 CKB。
        4. 使用裸 --keysend 发起 1 CKB 无发票付款，验证成功且双端余额精确转移 1 CKB。
        """
        # 1. 在 fiber2 创建 1 CKB 发票并记录双端基础通道余额。
        cli1 = FnnCli(f"http://127.0.0.1:{self.fiber1.rpc_port}")
        channel_id = self._baseline_channel_id
        amount = 1 * CKB

        inv1 = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "bare dry-run invoice",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        inv1_addr = inv1["invoice_address"]
        inv1_hash = inv1["invoice"]["data"]["payment_hash"]
        f1_local_0, f1_remote_0, f2_local_0, f2_remote_0 = self._get_channel_balances(
            channel_id
        )

        # 2. 尾置裸 --dry-run、前置裸 --dry-run 与显式 --dry-run=true 均不得扣款或创建付款会话。
        dry_run_cmds = [
            ["payment", "send_payment", "--invoice", inv1_addr, "--dry-run"],
            ["payment", "send_payment", "--dry-run", "--invoice", inv1_addr],
            ["payment", "send_payment", "--invoice", inv1_addr, "--dry-run=true"],
        ]
        for args in dry_run_cmds:
            dry_result = cli1._run_json(args)
            assert dry_result["payment_hash"] == inv1_hash
            with pytest.raises(Exception):
                self.fiber1.get_client().get_payment({"payment_hash": inv1_hash})
            assert (
                self.fiber2.get_client().get_invoice({"payment_hash": inv1_hash})[
                    "status"
                ]
                == "Open"
            )
            assert self._get_channel_balances(channel_id) == (
                f1_local_0,
                f1_remote_0,
                f2_local_0,
                f2_remote_0,
            )

        # 3. 省略 --dry-run 与显式 --dry-run false 分别支付两张 1 CKB 发票并双端对账。
        pay_omitted = cli1._run_json(
            ["payment", "send_payment", "--invoice", inv1_addr]
        )
        assert pay_omitted["payment_hash"] == inv1_hash
        self.wait_payment_state(self.fiber1, inv1_hash, "Success")
        self.wait_invoice_state(self.fiber2, inv1_hash, "Paid")
        assert self._get_channel_balances(channel_id) == (
            f1_local_0 - amount,
            f1_remote_0 + amount,
            f2_local_0 + amount,
            f2_remote_0 - amount,
        )

        inv2 = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "explicit dry-run false invoice",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        inv2_addr = inv2["invoice_address"]
        inv2_hash = inv2["invoice"]["data"]["payment_hash"]
        pay_explicit_false = cli1._run_json(
            ["payment", "send_payment", "--invoice", inv2_addr, "--dry-run", "false"]
        )
        assert pay_explicit_false["payment_hash"] == inv2_hash
        self.wait_payment_state(self.fiber1, inv2_hash, "Success")
        self.wait_invoice_state(self.fiber2, inv2_hash, "Paid")
        assert self._get_channel_balances(channel_id) == (
            f1_local_0 - 2 * amount,
            f1_remote_0 + 2 * amount,
            f2_local_0 + 2 * amount,
            f2_remote_0 - 2 * amount,
        )

        # 4. 裸 --keysend 发起 1 CKB 真实付款，验证终态 Success 且双端余额精确变动。
        target_pubkey = self.fiber2.get_client().node_info()["pubkey"]
        keysend_result = cli1._run_json(
            [
                "payment",
                "send_payment",
                "--target-pubkey",
                target_pubkey,
                "--amount",
                str(amount),
                "--keysend",
            ]
        )
        keysend_hash = keysend_result["payment_hash"]
        self.wait_payment_state(self.fiber1, keysend_hash, "Success")
        assert self._get_channel_balances(channel_id) == (
            f1_local_0 - 3 * amount,
            f1_remote_0 + 3 * amount,
            f2_local_0 + 3 * amount,
            f2_remote_0 - 3 * amount,
        )

    # TEST-MAP: CLI-BOOL-02
    def test_invalid_boolean_values_rejected_without_node_side_effects(self):
        """双节点拓扑 fiber1 --(200/100 CKB 公开通道)--> fiber2，验证非法布尔值在 CLI 侧被拦截。

        1. 在 fiber2 创建 1 CKB 发票并记录双端余额、通道数量及基础通道启用状态。
        2. 分别向 send_payment、open_channel、update_channel 传入非法布尔值，
           确认每条命令均非零退出并提示合法值 true/false。
        3. 在隔离 HOME 下通过交互式 REPL 执行裸 --dry-run 与 --dry-run yes，
           验证前者返回试算结果、后者报错提示 true/false。
        4. 双端核对发票保持 Open、无付款会话、余额与通道数不变、基础通道保持启用。
        """
        # 1. 创建 1 CKB 发票并记录操作前双端快照。
        cli1 = FnnCli(f"http://127.0.0.1:{self.fiber1.rpc_port}")
        channel_id = self._baseline_channel_id
        amount = 1 * CKB

        inv = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "invalid bool rejection invoice",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        inv_addr = inv["invoice_address"]
        inv_hash = inv["invoice"]["data"]["payment_hash"]
        balances_before = self._get_channel_balances(channel_id)
        f1_ch_count_before = len(
            self.fiber1.get_client().list_channels({"include_closed": True})["channels"]
        )
        f2_ch_count_before = len(
            self.fiber2.get_client().list_channels({"include_closed": True})["channels"]
        )
        assert self._get_channel(self.fiber1, channel_id)["enabled"] is True

        # 2. 单次命令行传入各类非法布尔值均须在 CLI 参数解析阶段报错拒绝。
        invalid_commands = [
            ["payment", "send_payment", "--invoice", inv_addr, "--dry-run", "yes"],
            ["payment", "send_payment", "--invoice", inv_addr, "--dry-run=1"],
            ["payment", "send_payment", "--invoice", inv_addr, "--dry-run", "TRUE"],
            ["payment", "send_payment", "--invoice", inv_addr, "--dry-run", "off"],
            ["payment", "send_payment", "--invoice", inv_addr, "--dry-run", ""],
            [
                "channel",
                "open_channel",
                "--pubkey",
                self.fiber2.get_pubkey(),
                "--funding-amount",
                str(100 * CKB),
                "--public",
                "no",
            ],
            [
                "channel",
                "update_channel",
                "--channel-id",
                channel_id,
                "--enabled",
                "off",
            ],
        ]
        for args in invalid_commands:
            res = self._run_cli_raw(cli1, args)
            assert res.returncode != 0, f"expected failure for {args}, got exit 0"
            assert (
                "true" in res.stderr and "false" in res.stderr
            ), f"expected possible values true/false in stderr for {args}, got: {res.stderr}"

        # 3. 交互式 REPL 路径：裸 --dry-run 返回试算结果，非法 --dry-run yes 被拦截报错。
        repl_script = (
            f"payment send_payment --invoice {inv_addr} --dry-run\n"
            f"payment send_payment --invoice {inv_addr} --dry-run yes\n"
            "quit\n"
        )
        with tempfile.TemporaryDirectory() as tmp_home:
            repl_res = self._run_cli_raw(
                cli1,
                ["--no-banner"],
                stdin_text=repl_script,
                env_override={"HOME": tmp_home},
            )
        assert repl_res.returncode == 0, f"REPL failed unexpectedly: {repl_res.stderr}"
        assert (
            inv_hash in repl_res.stdout
        ), f"REPL bare --dry-run missing hash: {repl_res.stdout}"
        assert (
            "invalid value 'yes'" in repl_res.stderr
            and "true" in repl_res.stderr
            and "false" in repl_res.stderr
        ), f"REPL did not reject '--dry-run yes' cleanly: {repl_res.stderr}"

        # 4. 双端独立验证零副作用：无付款会话、发票 Open、余额/通道数/启用状态均未改变。
        with pytest.raises(Exception):
            self.fiber1.get_client().get_payment({"payment_hash": inv_hash})
        assert (
            self.fiber2.get_client().get_invoice({"payment_hash": inv_hash})["status"]
            == "Open"
        )
        assert self._get_channel_balances(channel_id) == balances_before
        assert (
            len(
                self.fiber1.get_client().list_channels({"include_closed": True})[
                    "channels"
                ]
            )
            == f1_ch_count_before
        )
        assert (
            len(
                self.fiber2.get_client().list_channels({"include_closed": True})[
                    "channels"
                ]
            )
            == f2_ch_count_before
        )
        assert self._get_channel(self.fiber1, channel_id)["enabled"] is True

    # TEST-MAP: CLI-BOOL-03
    def test_channel_bare_bool_flags_and_omitted_enabled(self):
        """双节点拓扑 fiber1 -> fiber2 另开专用私密单向通道，验证通道命令裸开关与省略行为。

        1. 通过 fnn-cli 以显式 --public false 与裸 --one-way 新建 200 CKB 专用通道，
           待双端进入 ChannelReady 后核对双端 is_public 为 False、is_one_way 为 True。
        2. 在公开基础通道上依次用 --enabled false 禁用、省略 --enabled 仅改费率 2000、
           裸 --enabled 重新启用，核对每步 enabled 与费率生效且省略时不误启用已禁用通道
           （结束前恢复原费率与启用态，避免影响同测试类其他用例）。
        3. 对专用通道执行裸 shutdown_channel --force（不传关闭脚本与费率），
           待 fiber1 确认 Closed（UNCOOPERATIVE_LOCAL）且关闭交易上链后，
           验证默认 list_channels 排除之而裸 --include-closed 包含之，
           且 fiber2 未发生合作关闭、双端共享基础通道维持 ChannelReady。
        """
        # 1. 使用显式 --public false 与裸 --one-way 创建专用通道并在双端核对属性。
        cli1 = FnnCli(f"http://127.0.0.1:{self.fiber1.rpc_port}")
        existing_ids = {
            ch["channel_id"]
            for ch in self.fiber1.get_client().list_channels({"include_closed": True})[
                "channels"
            ]
        }
        open_res = cli1._run_json(
            [
                "channel",
                "open_channel",
                "--pubkey",
                self.fiber2.get_pubkey(),
                "--funding-amount",
                str(200 * CKB),
                "--public",
                "false",
                "--one-way",
            ]
        )
        assert "temporary_channel_id" in open_res

        deadline = time.monotonic() + 90
        dedicated_channel_id = None
        while time.monotonic() < deadline:
            for ch in self.fiber1.get_client().list_channels({})["channels"]:
                if (
                    ch["channel_id"] not in existing_ids
                    and ch["state"]["state_name"] == "ChannelReady"
                ):
                    dedicated_channel_id = ch["channel_id"]
                    break
            if dedicated_channel_id is not None:
                break
            time.sleep(1)
        assert (
            dedicated_channel_id is not None
        ), "dedicated one-way channel did not reach ChannelReady"

        ch1 = self._wait_channel_state(
            self.fiber1, dedicated_channel_id, "ChannelReady"
        )
        ch2 = self._wait_channel_state(
            self.fiber2, dedicated_channel_id, "ChannelReady"
        )
        assert ch1["is_public"] is False and ch2["is_public"] is False
        assert ch1["is_one_way"] is True and ch2["is_one_way"] is True

        # 2. 在公开基础通道上验证 --enabled false、省略 --enabled 改费率保持禁用、裸 --enabled 恢复启用。
        baseline_id = self._baseline_channel_id
        baseline_before = self._get_channel(self.fiber1, baseline_id)
        orig_fee = int(baseline_before["tlc_fee_proportional_millionths"], 16)
        try:
            cli1._run_json(
                [
                    "channel",
                    "update_channel",
                    "--channel-id",
                    baseline_id,
                    "--enabled",
                    "false",
                ]
            )
            self._wait_channel_field(self.fiber1, baseline_id, "enabled", False)

            cli1._run_json(
                [
                    "channel",
                    "update_channel",
                    "--channel-id",
                    baseline_id,
                    "--tlc-fee-proportional-millionths",
                    "2000",
                ]
            )
            ch_after_fee = self._wait_channel_field(
                self.fiber1,
                baseline_id,
                "tlc_fee_proportional_millionths",
                hex(2000),
            )
            assert ch_after_fee["enabled"] is False

            cli1._run_json(
                [
                    "channel",
                    "update_channel",
                    "--channel-id",
                    baseline_id,
                    "--enabled",
                ]
            )
            self._wait_channel_field(self.fiber1, baseline_id, "enabled", True)
        finally:
            cli1._run_json(
                [
                    "channel",
                    "update_channel",
                    "--channel-id",
                    baseline_id,
                    "--enabled",
                    "true",
                    "--tlc-fee-proportional-millionths",
                    str(orig_fee),
                ]
            )
            self._wait_channel_field(self.fiber1, baseline_id, "enabled", True)
            self._wait_channel_field(
                self.fiber1,
                baseline_id,
                "tlc_fee_proportional_millionths",
                hex(orig_fee),
            )

        # 3. 裸 shutdown_channel --force 强关专用通道，验证链上确认并对照默认与裸 --include-closed 列表。
        cli1._run_json(
            [
                "channel",
                "shutdown_channel",
                "--channel-id",
                dedicated_channel_id,
                "--force",
            ]
        )
        ch1_closed = self._wait_channel_state(
            self.fiber1,
            dedicated_channel_id,
            "Closed",
            include_closed=True,
            timeout=120,
        )
        ch1_flags = ch1_closed["state"].get("state_flags") or ""
        assert (
            "UNCOOPERATIVE_LOCAL" in ch1_flags
        ), f"expected UNCOOPERATIVE_LOCAL close flags, got {ch1_closed['state']}"
        shutdown_tx_hash = ch1_closed.get("shutdown_transaction_hash")
        assert shutdown_tx_hash, f"missing shutdown_transaction_hash: {ch1_closed}"
        tx_status = self.node.getClient().get_transaction(shutdown_tx_hash)[
            "tx_status"
        ]["status"]
        assert tx_status == "committed", f"force-close tx not committed: {tx_status}"

        ch2_view = self._get_channel(
            self.fiber2, dedicated_channel_id, include_closed=True
        )
        assert ch2_view is not None
        ch2_flags = ch2_view["state"].get("state_flags") or ""
        assert (
            "COOPERATIVE" not in ch2_flags
        ), f"fiber2 should not report COOPERATIVE close: {ch2_view['state']}"

        default_list = cli1._run_json(["channel", "list_channels"])
        default_ids = {ch["channel_id"] for ch in default_list["channels"]}
        assert dedicated_channel_id not in default_ids
        assert self._baseline_channel_id in default_ids

        include_closed_list = cli1._run_json(
            ["channel", "list_channels", "--include-closed"]
        )
        include_closed_by_id = {
            ch["channel_id"]: ch for ch in include_closed_list["channels"]
        }
        assert dedicated_channel_id in include_closed_by_id
        assert (
            include_closed_by_id[dedicated_channel_id]["state"]["state_name"]
            == "Closed"
        )
        assert (
            self._get_channel(self.fiber1, self._baseline_channel_id)["state"][
                "state_name"
            ]
            == "ChannelReady"
        )
        assert (
            self._get_channel(self.fiber2, self._baseline_channel_id)["state"][
                "state_name"
            ]
            == "ChannelReady"
        )
