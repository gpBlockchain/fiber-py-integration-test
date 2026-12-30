"""send_payment `timeout` 参数与截止时间强制生效的黑盒回归测试。

关联上游 PR: nervosnetwork/fiber#1942（修复 nervosnetwork/fiber#1907）。
"""

import hashlib
import os
import signal
import time

import pytest

from framework.basic_fiber import FiberTest
from framework.basic_share_fiber import SharedFiberTest

CKB = 100_000_000
U64_MAX = (1 << 64) - 1


def _sha256_hex(preimage_hex: str) -> str:
    return (
        "0x"
        + hashlib.sha256(bytes.fromhex(preimage_hex.removeprefix("0x"))).hexdigest()
    )


def _channel_snapshot(fiber, channel_id: str) -> dict:
    channels = fiber.get_client().list_channels({"include_closed": True})["channels"]
    channel = next((c for c in channels if c["channel_id"] == channel_id), None)
    assert channel is not None, f"channel {channel_id} not found on {fiber.client.url}"
    return {
        "state": channel["state"]["state_name"],
        "local": int(channel["local_balance"], 16),
        "remote": int(channel["remote_balance"], 16),
        "offered": int(channel["offered_tlc_balance"], 16),
        "received": int(channel["received_tlc_balance"], 16),
    }


def _list_payment_hashes(fiber, status=None) -> list:
    params = {"limit": hex(100)}
    if status is not None:
        params["statuses"] = [status]
    result = fiber.get_client().list_payments(params)
    return [p["payment_hash"] for p in result["payments"]]


def _wait_payment_timed_out_recorded(
    fiber, payment_hash: str, timeout: float = 25.0
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fiber.get_client().get_payment({"payment_hash": payment_hash})
        if last.get("failed_error") and "Payment timed out" in last["failed_error"]:
            return last
        time.sleep(0.5)
    raise AssertionError(
        f"payment {payment_hash} did not record 'Payment timed out' within {timeout}s; last={last}"
    )


def _configure_single_try_clients(*fibers):
    for fiber in fibers:
        client = fiber.get_client()
        client.try_count = 1
        client.timeout = 15


class TestSendPaymentTimeout(SharedFiberTest):
    """共享双节点拓扑下的 send_payment timeout 契约与在途持单回归。"""

    _channel_inited = False
    channel_id = None

    def setup_method(self, method):
        super().setup_method(method)
        _configure_single_try_clients(self.fiber1, self.fiber2)
        if not self.__class__._channel_inited:
            self.__class__.channel_id = self.open_channel(
                self.fiber1, self.fiber2, 500 * CKB, 100 * CKB
            )
            self.wait_channel_tlcs_settled(self.fiber1, self.__class__.channel_id)
            self.wait_channel_tlcs_settled(self.fiber2, self.__class__.channel_id)
            self.__class__._channel_inited = True

    # TEST-MAP: PTO-01
    def test_timeout_zero_dry_run_fail_and_resend(self):
        """
        拓扑：sender (fiber1) — 500/100 CKB 公开通道 — receiver (fiber2)
        1. receiver 创建 10 CKB 普通发票，记录双端通道基线余额。
        2. sender 以 timeout=0 且 dry_run=true 调用 send_payment，确认预估成功且不落盘会话。
        3. sender 以 timeout=0（非 dry_run）调用 send_payment，确认立即报 Payment timed out 且双端无扣款。
        4. sender 对同一发票改用 timeout=60 重新发起支付，确认成功且双端余额精确划转。
        5. 用两张新发票分别验证省略 timeout 与 timeout=u64::MAX 均正常成功。
        """
        sender = self.fiber1
        receiver = self.fiber2
        channel_id = self.__class__.channel_id
        amount = 10 * CKB

        # 1. 创建普通发票并记录双端通道余额基线。
        preimage = self.generate_random_preimage()
        expected_hash = _sha256_hex(preimage)
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "PTO-01 timeout=0 and resend",
                "payment_preimage": preimage,
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )
        assert invoice["invoice"]["data"]["payment_hash"] == expected_hash
        before_sender = _channel_snapshot(sender, channel_id)
        before_receiver = _channel_snapshot(receiver, channel_id)

        # 2. dry_run=true 搭配 timeout=0 正常返回路由，且不持久化付款会话。
        dry_run = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "timeout": hex(0),
                "dry_run": True,
            }
        )
        assert dry_run["payment_hash"] == expected_hash
        with pytest.raises(Exception) as missing_exc:
            sender.get_client().get_payment({"payment_hash": expected_hash})
        assert "Payment session not found" in str(missing_exc.value)
        assert (
            receiver.get_client().get_invoice({"payment_hash": expected_hash})["status"]
            == "Open"
        )
        assert _channel_snapshot(sender, channel_id) == before_sender
        assert _channel_snapshot(receiver, channel_id) == before_receiver

        # 3. 非 dry_run 传 timeout=0 立即以 Payment timed out 失败，不发出 TLC。
        with pytest.raises(Exception) as timeout_exc:
            sender.get_client().send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "timeout": hex(0),
                }
            )
        assert "Payment timed out" in str(timeout_exc.value)

        failed_payment = sender.get_client().get_payment(
            {"payment_hash": expected_hash}
        )
        assert failed_payment["status"] == "Failed"
        assert "Payment timed out" in (failed_payment.get("failed_error") or "")
        assert int(failed_payment["fee"], 16) == 0
        assert expected_hash in _list_payment_hashes(sender, "Failed")
        assert expected_hash not in _list_payment_hashes(sender, "Inflight")
        assert (
            receiver.get_client().get_invoice({"payment_hash": expected_hash})["status"]
            == "Open"
        )
        assert _channel_snapshot(sender, channel_id) == before_sender
        assert _channel_snapshot(receiver, channel_id) == before_receiver

        # 4. 终态 Failed 后对同一发票改用有效 timeout=60 重付并成功。
        retried = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "timeout": hex(60),
            }
        )
        assert retried["payment_hash"] == expected_hash
        self.wait_invoice_state(receiver, expected_hash, "Paid", timeout=60)
        self.wait_payment_state(sender, expected_hash, "Success", timeout=60)
        self.wait_channel_tlcs_settled(
            sender, channel_id, expected_local_balance=before_sender["local"] - amount
        )
        self.wait_channel_tlcs_settled(
            receiver,
            channel_id,
            expected_local_balance=before_receiver["local"] + amount,
        )
        succeeded = sender.get_client().get_payment({"payment_hash": expected_hash})
        assert succeeded["status"] == "Success"
        assert succeeded["payment_preimage"] == preimage
        assert succeeded["failed_error"] is None

        # 5. 验证省略 timeout（默认 None）与 timeout=u64::MAX 均正常成功。
        for label, timeout_opt in (("omitted", None), ("u64_max", hex(U64_MAX))):
            snap_s = _channel_snapshot(sender, channel_id)
            snap_r = _channel_snapshot(receiver, channel_id)
            p_preimage = self.generate_random_preimage()
            p_hash = _sha256_hex(p_preimage)
            inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(CKB),
                    "currency": "Fibd",
                    "description": f"PTO-01 baseline {label}",
                    "payment_preimage": p_preimage,
                    "hash_algorithm": "sha256",
                    "expiry": hex(3600),
                }
            )
            params = {"invoice": inv["invoice_address"]}
            if timeout_opt is not None:
                params["timeout"] = timeout_opt
            pay = sender.get_client().send_payment(params)
            assert pay["payment_hash"] == p_hash
            self.wait_invoice_state(receiver, p_hash, "Paid", timeout=60)
            self.wait_payment_state(sender, p_hash, "Success", timeout=60)
            self.wait_channel_tlcs_settled(
                sender, channel_id, expected_local_balance=snap_s["local"] - CKB
            )
            self.wait_channel_tlcs_settled(
                receiver, channel_id, expected_local_balance=snap_r["local"] + CKB
            )

    # TEST-MAP: PTO-02
    def test_inflight_tlc_past_timeout_stays_inflight_and_settles_late(self):
        """
        拓扑：sender (fiber1) — 500/100 CKB 公开通道 — receiver (fiber2)
        1. receiver 用自选原像的哈希创建 10 CKB 持单发票，记录双端通道基线余额。
        2. sender 以 timeout=4 发起付款，等待 receiver Received 且 sender Inflight。
        3. 等待超过 4s 截止时间，确认 get_payment 记录 Payment timed out 但状态保持 Inflight，
           list_payments(Inflight/Failed) 口径一致，且重复支付同一发票被拒绝。
        4. receiver 迟到调用 settle_invoice，确认双方正常完成结算、failed_error 清空且余额守恒。
        """
        sender = self.fiber1
        receiver = self.fiber2
        channel_id = self.__class__.channel_id
        amount = 10 * CKB

        # 1. 创建持单发票（只提供 payment_hash）并记录基线余额。
        preimage = self.generate_random_preimage()
        payment_hash = _sha256_hex(preimage)
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "PTO-02 hold invoice past timeout",
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
                "final_expiry_delta": hex(16 * 60 * 60 * 1000),
                "expiry": hex(3600),
            }
        )
        before_sender = _channel_snapshot(sender, channel_id)
        before_receiver = _channel_snapshot(receiver, channel_id)

        # 2. 以 timeout=4 发起付款并等待持单在途。
        started = time.monotonic()
        payment = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "timeout": hex(4),
            }
        )
        assert payment["payment_hash"] == payment_hash
        self.wait_invoice_state(receiver, payment_hash, "Received", timeout=60)
        self.wait_payment_state(sender, payment_hash, "Inflight", timeout=60)

        # 3. 截止定时器在 4s 后触发（远早于 60s 周期巡检）：落盘超时错误但对外保持 Inflight。
        timed_out_view = _wait_payment_timed_out_recorded(
            sender, payment_hash, timeout=20.0
        )
        elapsed = time.monotonic() - started
        assert elapsed < 30.0, f"deadline timer took too long: {elapsed:.2f}s"
        assert timed_out_view["status"] == "Inflight"
        assert "Payment timed out" in timed_out_view["failed_error"]
        assert payment_hash in _list_payment_hashes(sender, "Inflight")
        assert payment_hash not in _list_payment_hashes(sender, "Failed")
        assert (
            receiver.get_client().get_invoice({"payment_hash": payment_hash})["status"]
            == "Received"
        )
        # 在途期间重复发送同一发票必须被拒绝，防止双付。
        with pytest.raises(Exception):
            sender.get_client().send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "timeout": hex(60),
                }
            )

        # 4. 超期后收款方迟到结算，付款仍须成功并清空 failed_error。
        receiver.get_client().settle_invoice(
            {"payment_hash": payment_hash, "payment_preimage": preimage}
        )
        self.wait_invoice_state(receiver, payment_hash, "Paid", timeout=60)
        self.wait_payment_state(sender, payment_hash, "Success", timeout=60)
        self.wait_channel_tlcs_settled(
            sender, channel_id, expected_local_balance=before_sender["local"] - amount
        )
        self.wait_channel_tlcs_settled(
            receiver,
            channel_id,
            expected_local_balance=before_receiver["local"] + amount,
        )

        settled = sender.get_client().get_payment({"payment_hash": payment_hash})
        assert settled["status"] == "Success"
        assert settled["payment_preimage"] == preimage
        assert settled["failed_error"] is None
        assert payment_hash in _list_payment_hashes(sender, "Success")
        assert payment_hash not in _list_payment_hashes(sender, "Inflight")
        assert payment_hash not in _list_payment_hashes(sender, "Failed")


class TestSendPaymentTimeoutRestartAndRetry(FiberTest):
    """隔离拓扑下的付款方重启截止保持与超期停止重试回归。"""

    # 与 SharedFiberTest 类错开端口区间，避免跨类端口残留冲突。
    ckb_rpc_port = 8124
    ckb_p2p_port = 8135
    fiber1_rpc_port = 8248
    fiber1_p2p_port = 8247
    fiber2_rpc_port = 8249
    fiber2_p2p_port = 8250
    extra_fiber_rpc_port = 8261
    extra_fiber_p2p_port = 8412

    # TEST-MAP: PTO-03
    def test_timeout_deadline_survives_payer_restart_and_cancel_fails_cleanly(self):
        """
        拓扑：sender (fiber1) — 500 CKB 公开通道 — receiver (fiber2)
        1. 建立公开通道，receiver 创建 10 CKB 持单发票，记录双端余额基线。
        2. sender 以 timeout=10 发起支付，待 receiver Received、sender Inflight 后记录 created_at。
        3. 停机 sender、等待 3s 后重启并重连 receiver，确认保留原 created_at 且仍为 Inflight。
        4. 等待原 created_at + 10s 截止时间到达，确认不顺延并记录 Payment timed out，
           同时对外状态保持 Inflight。
        5. receiver 取消持单发票，确认双方进入 Failed/Cancelled 且待结算 TLC 清零、余额不变。
        """
        sender = self.fiber1
        receiver = self.fiber2
        _configure_single_try_clients(sender, receiver)
        amount = 10 * CKB

        # 1. 建立双节点公开通道并创建持单发票。
        channel_id = self.open_channel(sender, receiver, 500 * CKB, 0)
        self.wait_channel_tlcs_settled(sender, channel_id)
        self.wait_channel_tlcs_settled(receiver, channel_id)
        before_sender = _channel_snapshot(sender, channel_id)
        before_receiver = _channel_snapshot(receiver, channel_id)

        preimage = self.generate_random_preimage()
        payment_hash = _sha256_hex(preimage)
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "PTO-03 timeout survives payer restart",
                "payment_hash": payment_hash,
                "hash_algorithm": "sha256",
                "final_expiry_delta": hex(16 * 60 * 60 * 1000),
                "expiry": hex(3600),
            }
        )

        # 2. 以 timeout=10 发起付款并等待双方进入在途态。
        sent_at = time.monotonic()
        payment = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "timeout": hex(10),
            }
        )
        assert payment["payment_hash"] == payment_hash
        self.wait_invoice_state(receiver, payment_hash, "Received", timeout=60)
        self.wait_payment_state(sender, payment_hash, "Inflight", timeout=60)
        initial_created_at = sender.get_client().get_payment(
            {"payment_hash": payment_hash}
        )["created_at"]

        # 3. 停机并重启付款方（出站建连方），验证持久化的 created_at 与在途状态保持不变。
        sender.stop()
        time.sleep(3)
        sender.start(fnn_log_level=self.fnn_log_level)
        _configure_single_try_clients(sender)
        sender.connect_peer(receiver)
        self.wait_for_channel_state(
            sender.get_client(),
            receiver.get_pubkey(),
            "ChannelReady",
            timeout=60,
            channel_id=channel_id,
        )
        self.wait_for_channel_state(
            receiver.get_client(),
            sender.get_pubkey(),
            "ChannelReady",
            timeout=60,
            channel_id=channel_id,
        )
        restarted_at = time.monotonic()
        after_restart = sender.get_client().get_payment({"payment_hash": payment_hash})
        assert after_restart["created_at"] == initial_created_at
        assert after_restart["status"] == "Inflight"

        # 4. 等待原截止时间触发（须早于重启后重新计算的 10s，且远早于 60s 周期巡检）。
        timed_out_view = _wait_payment_timed_out_recorded(
            sender, payment_hash, timeout=20.0
        )
        fired_at = time.monotonic()
        assert timed_out_view["status"] == "Inflight"
        assert "Payment timed out" in timed_out_view["failed_error"]
        assert (
            fired_at - restarted_at < 9.5
        ), f"deadline appears extended by restart: sent->{fired_at - sent_at:.2f}s, restart->{fired_at - restarted_at:.2f}s"
        assert payment_hash in _list_payment_hashes(sender, "Inflight")
        assert payment_hash not in _list_payment_hashes(sender, "Failed")
        assert (
            receiver.get_client().get_invoice({"payment_hash": payment_hash})["status"]
            == "Received"
        )

        # 5. 收款方取消持单发票，确认双方进入终态且余额完全恢复。
        receiver.get_client().cancel_invoice({"payment_hash": payment_hash})
        self.wait_invoice_state(receiver, payment_hash, "Cancelled", timeout=60)
        self.wait_payment_state(sender, payment_hash, "Failed", timeout=60)
        self.wait_channel_tlcs_settled(
            sender, channel_id, expected_local_balance=before_sender["local"]
        )
        self.wait_channel_tlcs_settled(
            receiver, channel_id, expected_local_balance=before_receiver["local"]
        )
        final_payment = sender.get_client().get_payment({"payment_hash": payment_hash})
        assert final_payment["status"] == "Failed"
        assert payment_hash in _list_payment_hashes(sender, "Failed")
        assert payment_hash not in _list_payment_hashes(sender, "Inflight")

    # TEST-MAP: PTO-04
    def test_retryable_failure_after_timeout_stops_retry_and_allows_resend(self):
        """
        拓扑：
          sender (fiber1) — 500 CKB — relay_primary (fiber2, fee=0) — 500 CKB — receiver (fiber3)
          sender (fiber1) — 500 CKB — relay_backup  (fiber4, fee=5000) — 500 CKB — receiver (fiber3)
        1. 建立四节点菱形拓扑并同步 4 条公开图通道；由 relay_primary 向 receiver 预付 490 CKB，
           使主路末跳仅剩 10 CKB 出站容量，同时用 dry_run 确认 sender 仍首选 fee=0 的主路。
        2. 暂挂 relay_primary（SIGSTOP），sender 以 timeout=4 发送 20 CKB 普通发票，
           等待超期并落盘 Payment timed out（此时仍 Inflight）后恢复 relay_primary（SIGCONT）。
        3. relay_primary 返回可重试错误 TemporaryChannelFailure，验证 sender 不切备用路径重试、
           付款转为 Failed（Payment timed out）、receiver 发票仍 Open 且四条通道双端余额不变。
        4. 对同一发票不设 timeout 重发，验证 sender 改道 relay_backup 成功，双方发票与四端余额精确更新。
        """
        sender = self.fiber1
        relay_primary = self.fiber2
        receiver = self.start_new_fiber(self.generate_account(1000))
        relay_backup = self.start_new_fiber(self.generate_account(1000))
        _configure_single_try_clients(sender, relay_primary, receiver, relay_backup)

        # 1. 建立主路（relay_primary 费率 0）与备用路（relay_backup 费率 5000）。
        backup_fee_rate = 5000
        ch_sp = self.open_channel(
            sender, relay_primary, 500 * CKB, 0, fiber1_fee=0, fiber2_fee=0
        )
        ch_pr = self.open_channel(
            relay_primary, receiver, 500 * CKB, 0, fiber1_fee=0, fiber2_fee=0
        )
        ch_sb = self.open_channel(
            sender, relay_backup, 500 * CKB, 0, fiber1_fee=0, fiber2_fee=0
        )
        ch_br = self.open_channel(
            relay_backup,
            receiver,
            500 * CKB,
            0,
            fiber1_fee=backup_fee_rate,
            fiber2_fee=backup_fee_rate,
        )
        self.wait_graph_channels_sync(sender, 4, timeout=120)

        # 消耗 relay_primary -> receiver 490 CKB 出站容量，仅留 10 CKB；sender 路由图仍视为主路。
        self.send_payment(relay_primary, receiver, 490 * CKB)
        self.wait_channel_tlcs_settled(relay_primary, ch_pr)
        self.wait_channel_tlcs_settled(receiver, ch_pr)

        amount = 20 * CKB
        preimage = self.generate_random_preimage()
        payment_hash = _sha256_hex(preimage)
        invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "PTO-04 retry stopped after timeout",
                "payment_preimage": preimage,
                "hash_algorithm": "sha256",
                "expiry": hex(3600),
            }
        )

        dry_run = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
                "dry_run": True,
            }
        )
        assert (
            int(dry_run["fee"], 16) == 0
        ), f"expected sender to prefer zero-fee primary path first, got dry_run={dry_run}"

        channel_pairs = [
            ("sender-primary", sender, relay_primary, ch_sp),
            ("primary-receiver", relay_primary, receiver, ch_pr),
            ("sender-backup", sender, relay_backup, ch_sb),
            ("backup-receiver", relay_backup, receiver, ch_br),
        ]
        before = {
            name: (_channel_snapshot(left, cid), _channel_snapshot(right, cid))
            for name, left, right, cid in channel_pairs
        }

        # 2. 暂挂 relay_primary 模拟慢中继，使首笔尝试跨越 4s 截止时间后再返回 TemporaryChannelFailure。
        os.kill(relay_primary.pid, signal.SIGSTOP)
        try:
            payment = sender.get_client().send_payment(
                {
                    "invoice": invoice["invoice_address"],
                    "timeout": hex(4),
                }
            )
            assert payment["payment_hash"] == payment_hash
            timed_out_view = _wait_payment_timed_out_recorded(
                sender, payment_hash, timeout=20.0
            )
            assert timed_out_view["status"] == "Inflight"
        finally:
            os.kill(relay_primary.pid, signal.SIGCONT)

        # 3. relay_primary 恢复并拒收后，sender 不得切向 relay_backup 重试，须以超时失败收口。
        self.wait_payment_state(sender, payment_hash, "Failed", timeout=60)
        failed = sender.get_client().get_payment({"payment_hash": payment_hash})
        assert failed["status"] == "Failed"
        assert "Payment timed out" in (failed.get("failed_error") or "")
        assert int(failed["fee"], 16) == 0
        assert payment_hash in _list_payment_hashes(sender, "Failed")
        assert payment_hash not in _list_payment_hashes(sender, "Inflight")
        assert (
            receiver.get_client().get_invoice({"payment_hash": payment_hash})["status"]
            == "Open"
        )
        for name, left, right, cid in channel_pairs:
            exp_left, exp_right = before[name]
            self.wait_channel_tlcs_settled(
                left, cid, timeout=60, expected_local_balance=exp_left["local"]
            )
            self.wait_channel_tlcs_settled(
                right, cid, timeout=60, expected_local_balance=exp_right["local"]
            )

        # 4. 终态 Failed 后对同一发票不设 timeout 重发，改道 relay_backup 成功且四端余额精确守恒。
        expected_backup_fee = (amount * backup_fee_rate + 999_999) // 1_000_000
        resent = sender.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
            }
        )
        assert resent["payment_hash"] == payment_hash
        self.wait_invoice_state(receiver, payment_hash, "Paid", timeout=60)
        self.wait_payment_state(sender, payment_hash, "Success", timeout=60)

        succeeded = sender.get_client().get_payment({"payment_hash": payment_hash})
        assert succeeded["status"] == "Success"
        assert succeeded["payment_preimage"] == preimage
        assert succeeded["failed_error"] is None
        assert int(succeeded["fee"], 16) == expected_backup_fee

        # 核对主路余额未动、备用路精确扣减/入账本金与中继费。
        self.wait_channel_tlcs_settled(
            sender,
            ch_sp,
            timeout=60,
            expected_local_balance=before["sender-primary"][0]["local"],
        )
        self.wait_channel_tlcs_settled(
            relay_primary,
            ch_sp,
            timeout=60,
            expected_local_balance=before["sender-primary"][1]["local"],
        )
        self.wait_channel_tlcs_settled(
            relay_primary,
            ch_pr,
            timeout=60,
            expected_local_balance=before["primary-receiver"][0]["local"],
        )
        self.wait_channel_tlcs_settled(
            receiver,
            ch_pr,
            timeout=60,
            expected_local_balance=before["primary-receiver"][1]["local"],
        )
        self.wait_channel_tlcs_settled(
            sender,
            ch_sb,
            timeout=60,
            expected_local_balance=before["sender-backup"][0]["local"]
            - amount
            - expected_backup_fee,
        )
        self.wait_channel_tlcs_settled(
            relay_backup,
            ch_sb,
            timeout=60,
            expected_local_balance=before["sender-backup"][1]["local"]
            + amount
            + expected_backup_fee,
        )
        self.wait_channel_tlcs_settled(
            relay_backup,
            ch_br,
            timeout=60,
            expected_local_balance=before["backup-receiver"][0]["local"] - amount,
        )
        self.wait_channel_tlcs_settled(
            receiver,
            ch_br,
            timeout=60,
            expected_local_balance=before["backup-receiver"][1]["local"] + amount,
        )
