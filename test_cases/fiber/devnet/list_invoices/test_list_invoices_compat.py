"""nervosnetwork/fiber#1892 / nervosnetwork/fiber#1945: v0.10.1 旧数据目录原地升级迁移回填、回滚拒启与新旧节点混跑兼容回归。"""

import socket
import time

import pytest

from framework.basic_fiber import FiberTest
from framework.helper.channel_upgrade import migrate_stopped_store
from framework.helper.fiber_ops import (
    FiberExitedBeforeRpc,
    calculate_payment_hash,
    get_channel,
    start_with_confirm,
)
from framework.test_fiber import FiberConfigPath

CKB = 100_000_000
HOLD_FINAL_EXPIRY_DELTA = 16 * 60 * 60 * 1000


def _wait_p2p_port_bindable(fiber, timeout=75):
    """等待待升级节点的 P2P 监听端口彻底退出 TIME_WAIT 并可重新绑定。"""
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


def _sort_keys(ts_map: dict, descending: bool = True) -> list:
    return [
        h
        for h, _ts in sorted(
            ts_map.items(), key=lambda kv: (kv[1], kv[0]), reverse=descending
        )
    ]


class TestListInvoicesUpgradeCompat(FiberTest):
    """验证从 v0.10.1 原地升级迁移至 CURRENT_DEV 后按创建时间读取历史发票、新旧双向互通及回滚拒启。"""

    fiber_version = FiberConfigPath.V0101_DEV

    def setup_method(self, method):
        # 使用独立端口偏移，避免紧接前序测试类复用刚关闭的 P2P 监听端口触发 TIME_WAIT AddrInUse。
        offset = 200
        self.fiber1_rpc_port = FiberTest.fiber1_rpc_port + offset
        self.fiber1_p2p_port = FiberTest.fiber1_p2p_port + offset
        self.fiber2_rpc_port = FiberTest.fiber2_rpc_port + offset
        self.fiber2_p2p_port = FiberTest.fiber2_p2p_port + offset
        super().setup_method(method)

    # TEST-MAP: INV-LIST-11
    def test_list_invoices_upgrade_from_v0101_and_mixed_version_interop(self):
        """
        1. 两个 v0.10.1 节点建立公开通道（出站建连方 fiber1 作为待升级收款方，避免 tentacle 监听端口 TIME_WAIT），在 fiber1 上间隔创建覆盖全部 5 态的 6 张发票，并确认旧节点调用 list_invoices 返回 Method not found 且不影响通道。
        2. 优雅停机收款方 fiber1 并原地迁移升级为 CURRENT_DEV（回填 20261230000001 创建时间索引），出站重连 fiber2 后验证 list_invoices 按创建时间倒序与正序无遗漏返回全部 6 张历史发票且与 get_invoice 一致。
        3. 在升级后的 fiber1 上结清升级前遗留的 Received 持单，再与保留的 v0.10.1 节点 fiber2 双向完成普通付款并确认旧节点拒绝 list_invoices 仍不破坏通道。
        4. 停机 fiber1 并尝试用 v0.10.1 二进制回滚启动已迁移数据目录，验证明确报版本过新（20261230000001）并拒绝启动。
        """
        # 1. 拓扑：fiber2(v0.10.1) --(500 CKB, 公开)--> fiber1(v0.10.1)；fiber1 为出站连接方，原地升级不触发监听端口 TIME_WAIT。
        channel_id = self.open_channel(
            self.fiber2,
            self.fiber1,
            500 * CKB,
            0,
            other_config={"public": True},
        )
        before_payer = int(get_channel(self.fiber2, channel_id)["local_balance"], 16)
        before_payee = int(get_channel(self.fiber1, channel_id)["local_balance"], 16)

        payer = self.fiber2.get_client()
        payee = self.fiber1.get_client()

        with pytest.raises(Exception) as exc_info:
            payee.list_invoices({})
        assert "Method not found" in str(exc_info.value), exc_info.value

        pre_open_normal = self.generate_random_preimage()
        hash_open_normal = calculate_payment_hash(pre_open_normal, "sha256")
        inv_open_normal = payee.new_invoice(
            {
                "amount": hex(1 * CKB),
                "currency": "Fibd",
                "description": "v0101 open normal",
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
                "description": "v0101 open hold",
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
                "description": "v0101 expired",
                "expiry": hex(1),
                "payment_preimage": pre_expired,
                "hash_algorithm": "sha256",
            }
        )
        time.sleep(0.02)

        hold_amount = 2 * CKB
        pre_received = self.generate_random_preimage()
        hash_received = calculate_payment_hash(pre_received, "sha256")
        inv_received = payee.new_invoice(
            {
                "amount": hex(hold_amount),
                "currency": "Fibd",
                "description": "v0101 received hold",
                "expiry": hex(3600),
                "final_expiry_delta": hex(HOLD_FINAL_EXPIRY_DELTA),
                "payment_hash": hash_received,
                "hash_algorithm": "sha256",
            }
        )
        time.sleep(0.02)

        paid_amount = 3 * CKB
        pre_paid = self.generate_random_preimage()
        hash_paid = calculate_payment_hash(pre_paid, "sha256")
        inv_paid = payee.new_invoice(
            {
                "amount": hex(paid_amount),
                "currency": "Fibd",
                "description": "v0101 paid",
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
                "description": "v0101 cancelled",
                "expiry": hex(3600),
                "payment_preimage": pre_cancelled,
                "hash_algorithm": "sha256",
            }
        )

        ts_by_hash = {
            inv["invoice"]["data"]["payment_hash"]: int(
                inv["invoice"]["data"]["timestamp"], 16
            )
            for inv in (
                inv_open_normal,
                inv_open_hold,
                inv_expired,
                inv_received,
                inv_paid,
                inv_cancelled,
            )
        }

        payer.send_payment({"invoice": inv_received["invoice_address"]})
        self.wait_invoice_state(self.fiber1, hash_received, "Received", 120, 1)

        payer.send_payment({"invoice": inv_paid["invoice_address"]})
        self.wait_invoice_state(self.fiber1, hash_paid, "Paid", 120, 1)
        self.wait_payment_state(self.fiber2, hash_paid, "Success", 120)

        payee.cancel_invoice({"payment_hash": hash_cancelled})
        self.wait_invoice_state(self.fiber1, hash_cancelled, "Cancelled", 30, 1)

        self.wait_invoice_state(self.fiber1, hash_expired, "Expired", 15, 0.5)

        expected_pre_upgrade = {
            hash_open_normal: "Open",
            hash_open_hold: "Open",
            hash_expired: "Expired",
            hash_received: "Received",
            hash_paid: "Paid",
            hash_cancelled: "Cancelled",
        }

        # 2. 先由对端断开连接再停机收款方 fiber1 并原地迁移升级为 CURRENT_DEV，验证全部 6 张历史发票按创建时间完整可读。
        payer.disconnect_peer({"pubkey": self.fiber1.get_pubkey()})
        self.fiber1.stop()
        _wait_p2p_port_bindable(self.fiber1)
        migrate_stopped_store(self.fiber1, FiberConfigPath.CURRENT_DEV)
        self.fiber1.connect_peer(self.fiber2)
        self.wait_for_channel_state(
            self.fiber1.get_client(),
            self.fiber2.get_pubkey(),
            "ChannelReady",
            timeout=120,
            channel_id=channel_id,
        )

        all_upgraded = payee.list_invoices({"limit": hex(50)})
        assert all_upgraded["last_cursor"] is None, all_upgraded
        assert [
            i["invoice"]["data"]["payment_hash"] for i in all_upgraded["invoices"]
        ] == _sort_keys(ts_by_hash, descending=True)
        for item in all_upgraded["invoices"]:
            payment_hash = item["invoice"]["data"]["payment_hash"]
            assert item["status"] == expected_pre_upgrade[payment_hash]
            assert item == payee.get_invoice({"payment_hash": payment_hash})

        all_upgraded_asc = payee.list_invoices({"order": "asc", "limit": hex(50)})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in all_upgraded_asc["invoices"]
        ] == _sort_keys(ts_by_hash, descending=False)

        pending_upgraded = payee.list_invoices({"statuses": ["Open", "Received"]})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in pending_upgraded["invoices"]
        ] == _sort_keys(
            {
                h: ts_by_hash[h]
                for h in (hash_open_normal, hash_open_hold, hash_received)
            },
            descending=True,
        )

        expired_upgraded = payee.list_invoices({"statuses": ["Expired"]})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in expired_upgraded["invoices"]
        ] == [hash_expired]

        # 3. 结清旧版 Received 持单，并在 v0.10.1 与 CURRENT_DEV 间双向完成新付款。
        payee.settle_invoice(
            {"payment_hash": hash_received, "payment_preimage": pre_received}
        )
        self.wait_invoice_state(self.fiber1, hash_received, "Paid", 120, 1)
        self.wait_payment_state(self.fiber2, hash_received, "Success", 120)

        for peer in (self.fiber1, self.fiber2):
            self.wait_channel_tlcs_settled(peer, channel_id, timeout=120)
        expected_payer = before_payer - paid_amount - hold_amount
        expected_payee = before_payee + paid_amount + hold_amount
        assert (
            int(get_channel(self.fiber2, channel_id)["local_balance"], 16)
            == expected_payer
        )
        assert (
            int(get_channel(self.fiber1, channel_id)["local_balance"], 16)
            == expected_payee
        )

        assert payee.list_invoices({"statuses": ["Received"]}) == {
            "invoices": [],
            "last_cursor": None,
        }

        # 新旧节点双向混跑付款：v0.10.1 -> CURRENT_DEV 与 CURRENT_DEV -> v0.10.1
        forward_amount = 1 * CKB
        pre_fwd = self.generate_random_preimage()
        hash_fwd = calculate_payment_hash(pre_fwd, "sha256")
        inv_fwd = payee.new_invoice(
            {
                "amount": hex(forward_amount),
                "currency": "Fibd",
                "description": "mixed v0101 to current",
                "expiry": hex(3600),
                "payment_preimage": pre_fwd,
                "hash_algorithm": "sha256",
            }
        )
        ts_by_hash[hash_fwd] = int(inv_fwd["invoice"]["data"]["timestamp"], 16)
        payer.send_payment({"invoice": inv_fwd["invoice_address"]})
        self.wait_invoice_state(self.fiber1, hash_fwd, "Paid", 120, 1)
        self.wait_payment_state(self.fiber2, hash_fwd, "Success", 120)

        reverse_amount = 1 * CKB
        pre_rev = self.generate_random_preimage()
        hash_rev = calculate_payment_hash(pre_rev, "sha256")
        inv_rev = payer.new_invoice(
            {
                "amount": hex(reverse_amount),
                "currency": "Fibd",
                "description": "mixed current to v0101",
                "expiry": hex(3600),
                "payment_preimage": pre_rev,
                "hash_algorithm": "sha256",
            }
        )
        payee.send_payment({"invoice": inv_rev["invoice_address"]})
        self.wait_invoice_state(self.fiber2, hash_rev, "Paid", 120, 1)
        self.wait_payment_state(self.fiber1, hash_rev, "Success", 120)

        with pytest.raises(Exception) as old_exc:
            payer.list_invoices({})
        assert "Method not found" in str(old_exc.value), old_exc.value
        assert (
            get_channel(self.fiber2, channel_id)["state"]["state_name"]
            == "ChannelReady"
        )

        paid_after = payee.list_invoices({"statuses": ["Paid"], "limit": hex(50)})
        assert [
            i["invoice"]["data"]["payment_hash"] for i in paid_after["invoices"]
        ] == _sort_keys(
            {h: ts_by_hash[h] for h in (hash_paid, hash_received, hash_fwd)},
            descending=True,
        )

        # 4. 回滚保护：停机后尝试用旧版 v0.10.1 启动已迁移数据目录，必须拒绝启动且不破坏已迁移库。
        payer.disconnect_peer({"pubkey": self.fiber1.get_pubkey()})
        self.fiber1.stop()
        _wait_p2p_port_bindable(self.fiber1)
        self.fiber1.fiber_config_enum = FiberConfigPath.V0101_DEV
        with pytest.raises(FiberExitedBeforeRpc) as rollback_exc:
            start_with_confirm(self.fiber1, confirm="y", timeout=30)
        assert rollback_exc.value.returncode != 0

        # 验证回滚失败后仍可正常用 CURRENT_DEV 重启并无损读取全部已付发票。
        _wait_p2p_port_bindable(self.fiber1)
        self.fiber1.fiber_config_enum = FiberConfigPath.CURRENT_DEV
        start_with_confirm(self.fiber1, confirm="y", timeout=60)
        restarted_paid = self.fiber1.get_client().list_invoices(
            {"statuses": ["Paid"], "limit": hex(50)}
        )
        assert [
            i["invoice"]["data"]["payment_hash"] for i in restarted_paid["invoices"]
        ] == _sort_keys(
            {h: ts_by_hash[h] for h in (hash_paid, hash_received, hash_fwd)},
            descending=True,
        )
