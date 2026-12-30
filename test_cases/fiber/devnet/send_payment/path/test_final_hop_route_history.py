"""Route history regressions for final-hop refusals and amount-0 failure recovery (nervosnetwork/fiber#1752, #1884, #1889)."""

import re
import time

from framework.basic_fiber import FiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient, FiberRPCTransportError
from framework.helper.channel_upgrade import migrate_stopped_store
from framework.test_fiber import FiberConfigPath
from framework.util import ckb_hash

V0101_VERSION = (0, 10, 1, 1, 0)
V0110_RC3_VERSION = (0, 11, 0, 0, 3)


def _parse_semver(version_text):
    match = re.search(
        r"(\d+)\.(\d+)\.(\d+)(?:-rc\.?(\d+)|-([0-9A-Za-z.-]+))?", version_text or ""
    )
    assert match is not None, f"unparseable version string: {version_text!r}"
    major, minor, patch = (int(match.group(i)) for i in (1, 2, 3))
    if match.group(4) is not None:
        return (major, minor, patch, 0, int(match.group(4)))
    if match.group(5) is not None:
        return (major, minor, patch, -1, 0)
    return (major, minor, patch, 1, 0)


class TestFinalHopHistory(FiberTest):
    # 按测试方法单调递增端口（独占 30100 段，步长 20），避免 tentacle 0.7.8
    # （默认关闭 SO_REUSEADDR）在 Linux 下跨用例复用固定 P2P 端口时撞上 TIME_WAIT，
    # 同时避开本机 30000/30001 及同目录 8800+、同作业 8720+ 端口。
    _port_offset = 0

    def setup_method(self, method):
        offset = type(self)._port_offset
        type(self)._port_offset += 20
        self.fiber1_rpc_port = 30100 + offset
        self.fiber1_p2p_port = 30101 + offset
        self.fiber2_rpc_port = 30102 + offset
        self.fiber2_p2p_port = 30103 + offset
        self.extra_fiber_rpc_port = 30104 + offset
        self.extra_fiber_p2p_port = 30110 + offset
        super().setup_method(method)

    # TEST-MAP: FHP-01
    def test_bad_final_amount_only_penalizes_last_channel(self):
        """
        1. 建立唯一上游 A-B 和两条并行末跳 B-C，确认两条末跳均可路由。
        2. 用金额不足的非 MPP invoice hash 指定 BC1 支付，检查末跳错误且无余额结算。
        3. 用新 hash 自动支付，检查经 A-B、BC2 成功，BC1 余额不变。
        """
        amount = 100000000

        # 1. 建立并检查三条公共通道及两条可用的指定路由。
        fiber3 = self.start_new_fiber(self.generate_account(10000))
        self.open_channel(self.fiber1, self.fiber2, 300 * amount, 0, 0, 0)
        self.open_channel(self.fiber2, fiber3, 300 * amount, 0, 0, 0)
        self.open_channel(self.fiber2, fiber3, 300 * amount, 0, 0, 0)

        deadline = time.time() + 120
        while time.time() < deadline:
            ab = self.fiber1.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            bc = self.fiber2.get_client().list_channels(
                {"pubkey": fiber3.get_pubkey()}
            )["channels"]
            if (
                len(ab) == 1
                and len(bc) == 2
                and all(
                    channel["state"]["state_name"] == "ChannelReady"
                    for channel in ab + bc
                )
            ):
                break
            time.sleep(1)
        else:
            assert (
                False
            ), f"expected one ready A-B and two ready B-C channels: {ab}, {bc}"

        self.wait_graph_channels_sync(self.fiber1, 3)
        ab_outpoint = ab[0]["channel_outpoint"]
        bc_outpoints = [channel["channel_outpoint"] for channel in bc]
        assert len(set(bc_outpoints)) == 2
        for bc_outpoint in bc_outpoints:
            route = self.fiber1.get_client().build_router(
                {
                    "amount": hex(amount),
                    "hops_info": [
                        {
                            "pubkey": self.fiber2.get_pubkey(),
                            "channel_outpoint": ab_outpoint,
                        },
                        {
                            "pubkey": fiber3.get_pubkey(),
                            "channel_outpoint": bc_outpoint,
                        },
                    ],
                }
            )["router_hops"]
            assert [hop["channel_outpoint"] for hop in route] == [
                ab_outpoint,
                bc_outpoint,
            ]

        before_ab = int(ab[0]["local_balance"], 16)
        before_bc = {
            channel["channel_outpoint"]: int(channel["local_balance"], 16)
            for channel in bc
        }

        # 2. 固定 BC1 制造收款金额错误，等失败 TLC 清理后检查无结算。
        payment_hash = ckb_hash(self.generate_random_preimage())
        fiber3.get_client().new_invoice(
            {
                "amount": hex(2 * amount),
                "currency": "Fibd",
                "description": "PR-1752 final amount attribution",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )
        bad_route = self.fiber1.get_client().build_router(
            {
                "amount": hex(amount),
                "hops_info": [
                    {
                        "pubkey": self.fiber2.get_pubkey(),
                        "channel_outpoint": ab_outpoint,
                    },
                    {
                        "pubkey": fiber3.get_pubkey(),
                        "channel_outpoint": bc_outpoints[0],
                    },
                ],
            }
        )["router_hops"]
        bad_payment = self.fiber1.get_client().send_payment_with_router(
            {
                "payment_hash": payment_hash,
                "invoice": None,
                "keysend": False,
                "router": bad_route,
            }
        )
        assert bad_payment["payment_hash"] == payment_hash
        self.wait_payment_state(self.fiber1, payment_hash, "Failed", timeout=120)
        failed = self.fiber1.get_client().get_payment({"payment_hash": payment_hash})
        assert "FinalIncorrectTlcAmount" in (failed.get("failed_error") or ""), failed
        self.wait_invoice_state(fiber3, payment_hash, "Open")

        deadline = time.time() + 60
        while time.time() < deadline:
            ab = self.fiber1.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            bc = self.fiber2.get_client().list_channels(
                {"pubkey": fiber3.get_pubkey()}
            )["channels"]
            if all(
                int(channel["offered_tlc_balance"], 16) == 0
                and int(channel["received_tlc_balance"], 16) == 0
                and all(
                    "RemoveAckConfirmed" in tlc["status"].values()
                    for tlc in channel["pending_tlcs"]
                )
                for channel in ab + bc
            ):
                break
            time.sleep(1)
        else:
            assert False, f"failed payment left unsettled TLCs: {ab}, {bc}"
        assert int(ab[0]["local_balance"], 16) == before_ab
        assert {
            channel["channel_outpoint"]: int(channel["local_balance"], 16)
            for channel in bc
        } == before_bc

        # 3. 新的自动路由支付必须保留 A-B，并改走 BC2。
        good_payment = self.fiber1.get_client().send_payment(
            {
                "target_pubkey": fiber3.get_pubkey(),
                "amount": hex(amount),
                "keysend": True,
                "max_fee_rate": hex(1000000000000000),
            }
        )
        assert good_payment["payment_hash"] != payment_hash
        self.wait_payment_state(
            self.fiber1, good_payment["payment_hash"], "Success", timeout=120
        )

        deadline = time.time() + 60
        while time.time() < deadline:
            ab = self.fiber1.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            bc = self.fiber2.get_client().list_channels(
                {"pubkey": fiber3.get_pubkey()}
            )["channels"]
            after_bc = {
                channel["channel_outpoint"]: int(channel["local_balance"], 16)
                for channel in bc
            }
            if (
                int(ab[0]["local_balance"], 16) == before_ab - amount
                and after_bc[bc_outpoints[0]] == before_bc[bc_outpoints[0]]
                and after_bc[bc_outpoints[1]] == before_bc[bc_outpoints[1]] - amount
            ):
                break
            time.sleep(1)
        else:
            assert False, f"successful payment did not settle on BC2: {ab}, {bc}"

        after_bc = {
            channel["channel_outpoint"]: int(channel["local_balance"], 16)
            for channel in bc
        }
        assert int(ab[0]["local_balance"], 16) == before_ab - amount
        assert after_bc[bc_outpoints[0]] == before_bc[bc_outpoints[0]]
        assert after_bc[bc_outpoints[1]] == before_bc[bc_outpoints[1]] - amount

    # TEST-MAP: FHP-02
    def test_bad_final_expiry_only_penalizes_last_channel(self):
        """
        1. 建立唯一上游 A-B 和两条并行末跳 B-C，确认两条末跳均可路由。
        2. 用要求 14 天最终到期的非 MPP invoice hash 指定 BC1 支付，检查末跳错误且无结算。
        3. 用新 hash 自动支付，检查经 A-B、BC2 成功，BC1 余额不变。
        """
        amount = 100000000

        # 1. 建立并检查三条公共通道及两条可用的指定路由。
        fiber3 = self.start_new_fiber(self.generate_account(10000))
        self.open_channel(self.fiber1, self.fiber2, 300 * amount, 0, 0, 0)
        self.open_channel(self.fiber2, fiber3, 300 * amount, 0, 0, 0)
        self.open_channel(self.fiber2, fiber3, 300 * amount, 0, 0, 0)

        deadline = time.time() + 120
        while time.time() < deadline:
            ab = self.fiber1.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            bc = self.fiber2.get_client().list_channels(
                {"pubkey": fiber3.get_pubkey()}
            )["channels"]
            if (
                len(ab) == 1
                and len(bc) == 2
                and all(
                    channel["state"]["state_name"] == "ChannelReady"
                    for channel in ab + bc
                )
            ):
                break
            time.sleep(1)
        else:
            assert (
                False
            ), f"expected one ready A-B and two ready B-C channels: {ab}, {bc}"

        self.wait_graph_channels_sync(self.fiber1, 3)
        ab_outpoint = ab[0]["channel_outpoint"]
        bc_outpoints = [channel["channel_outpoint"] for channel in bc]
        assert len(set(bc_outpoints)) == 2
        routes = {}
        for bc_outpoint in bc_outpoints:
            route = self.fiber1.get_client().build_router(
                {
                    "amount": hex(amount),
                    "hops_info": [
                        {
                            "pubkey": self.fiber2.get_pubkey(),
                            "channel_outpoint": ab_outpoint,
                        },
                        {
                            "pubkey": fiber3.get_pubkey(),
                            "channel_outpoint": bc_outpoint,
                        },
                    ],
                }
            )["router_hops"]
            assert [hop["channel_outpoint"] for hop in route] == [
                ab_outpoint,
                bc_outpoint,
            ]
            routes[bc_outpoint] = route

        before_ab = int(ab[0]["local_balance"], 16)
        before_bc = {
            channel["channel_outpoint"]: int(channel["local_balance"], 16)
            for channel in bc
        }

        # 2. 固定 BC1 用较短的默认最终到期支付，等失败 TLC 无未结算余额。
        payment_hash = ckb_hash(self.generate_random_preimage())
        fiber3.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "PR-1752 final expiry attribution",
                "payment_hash": payment_hash,
                "hash_algorithm": "ckb_hash",
                "final_expiry_delta": hex(14 * 24 * 60 * 60 * 1000),
                "allow_mpp": False,
            }
        )
        bad_payment = self.fiber1.get_client().send_payment_with_router(
            {
                "payment_hash": payment_hash,
                "invoice": None,
                "keysend": False,
                "router": routes[bc_outpoints[0]],
            }
        )
        assert bad_payment["payment_hash"] == payment_hash
        self.wait_payment_state(self.fiber1, payment_hash, "Failed", timeout=120)
        failed = self.fiber1.get_client().get_payment({"payment_hash": payment_hash})
        assert "FinalIncorrectExpiryDelta" in (failed.get("failed_error") or ""), failed
        self.wait_invoice_state(fiber3, payment_hash, "Open")

        deadline = time.time() + 60
        while time.time() < deadline:
            ab = self.fiber1.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            bc = self.fiber2.get_client().list_channels(
                {"pubkey": fiber3.get_pubkey()}
            )["channels"]
            if all(
                int(channel["offered_tlc_balance"], 16) == 0
                and int(channel["received_tlc_balance"], 16) == 0
                and all(
                    "RemoveAckConfirmed" in tlc["status"].values()
                    for tlc in channel["pending_tlcs"]
                )
                for channel in ab + bc
            ):
                break
            time.sleep(1)
        else:
            assert False, f"failed payment left unsettled TLCs: {ab}, {bc}"
        assert int(ab[0]["local_balance"], 16) == before_ab
        assert {
            channel["channel_outpoint"]: int(channel["local_balance"], 16)
            for channel in bc
        } == before_bc

        # 3. 新的自动路由支付必须保留 A-B，并改走 BC2。
        good_payment = self.fiber1.get_client().send_payment(
            {
                "target_pubkey": fiber3.get_pubkey(),
                "amount": hex(amount),
                "keysend": True,
                "max_fee_rate": hex(1000000000000000),
            }
        )
        assert good_payment["payment_hash"] != payment_hash
        self.wait_payment_state(
            self.fiber1, good_payment["payment_hash"], "Success", timeout=120
        )

        deadline = time.time() + 60
        while time.time() < deadline:
            ab = self.fiber1.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            bc = self.fiber2.get_client().list_channels(
                {"pubkey": fiber3.get_pubkey()}
            )["channels"]
            after_bc = {
                channel["channel_outpoint"]: int(channel["local_balance"], 16)
                for channel in bc
            }
            if (
                int(ab[0]["local_balance"], 16) == before_ab - amount
                and after_bc[bc_outpoints[0]] == before_bc[bc_outpoints[0]]
                and after_bc[bc_outpoints[1]] == before_bc[bc_outpoints[1]] - amount
            ):
                break
            time.sleep(1)
        else:
            assert False, f"successful payment did not settle on BC2: {ab}, {bc}"

        assert int(ab[0]["local_balance"], 16) == before_ab - amount
        assert after_bc[bc_outpoints[0]] == before_bc[bc_outpoints[0]]
        assert after_bc[bc_outpoints[1]] == before_bc[bc_outpoints[1]] - amount

    # TEST-MAP: FHP-03
    def test_direct_final_errors_remain_terminal(self):
        """
        1. 建立两个互不共享付款历史的直连通道，并记录结算余额。
        2. 第一付款方低于 invoice 金额支付，检查金额错误、终态 Failed 和 invoice Open。
        3. 第二付款方用 48 小时到期上限支付 14 天 invoice，检查到期错误和终态 Failed。
        4. 检查两条直连通道仍就绪、无未结算 TLC 且余额不变。
        """
        amount = 100000000

        # 1. 两个付款方分别与同一收款方建立直连通道。
        fiber3 = self.start_new_fiber(self.generate_account(10000))
        self.open_channel(self.fiber1, self.fiber2, 300 * amount, 0, 0, 0)
        self.open_channel(fiber3, self.fiber2, 300 * amount, 0, 0, 0)
        ab = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey()}
        )["channels"]
        cb = fiber3.get_client().list_channels({"pubkey": self.fiber2.get_pubkey()})[
            "channels"
        ]
        assert len(ab) == len(cb) == 1
        assert ab[0]["state"]["state_name"] == "ChannelReady"
        assert cb[0]["state"]["state_name"] == "ChannelReady"
        before_ab = int(ab[0]["local_balance"], 16)
        before_cb = int(cb[0]["local_balance"], 16)

        # 2. 直连金额不足必须由收款节点拒绝并终止支付。
        amount_hash = ckb_hash(self.generate_random_preimage())
        self.fiber2.get_client().new_invoice(
            {
                "amount": hex(2 * amount),
                "currency": "Fibd",
                "description": "PR-1752 direct final amount",
                "payment_hash": amount_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )
        amount_payment = self.fiber1.get_client().send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(amount),
                "payment_hash": amount_hash,
                "keysend": False,
            }
        )
        assert amount_payment["payment_hash"] == amount_hash
        self.wait_payment_state(self.fiber1, amount_hash, "Failed", timeout=120)
        amount_failed = self.fiber1.get_client().get_payment(
            {"payment_hash": amount_hash}
        )
        assert "FinalIncorrectTlcAmount" in (
            amount_failed.get("failed_error") or ""
        ), amount_failed
        self.wait_invoice_state(self.fiber2, amount_hash, "Open")

        # 3. 另一付款方直连支付时，最终到期不足也必须失败且停止。
        expiry_hash = ckb_hash(self.generate_random_preimage())
        self.fiber2.get_client().new_invoice(
            {
                "amount": hex(amount),
                "currency": "Fibd",
                "description": "PR-1752 direct final expiry",
                "payment_hash": expiry_hash,
                "hash_algorithm": "ckb_hash",
                "final_expiry_delta": hex(14 * 24 * 60 * 60 * 1000),
                "allow_mpp": False,
            }
        )
        expiry_payment = fiber3.get_client().send_payment(
            {
                "target_pubkey": self.fiber2.get_pubkey(),
                "amount": hex(amount),
                "payment_hash": expiry_hash,
                "keysend": False,
                "tlc_expiry_limit": hex(48 * 60 * 60 * 1000),
            }
        )
        assert expiry_payment["payment_hash"] == expiry_hash
        self.wait_payment_state(fiber3, expiry_hash, "Failed", timeout=120)
        expiry_failed = fiber3.get_client().get_payment({"payment_hash": expiry_hash})
        assert "FinalIncorrectExpiryDelta" in (
            expiry_failed.get("failed_error") or ""
        ), expiry_failed
        self.wait_invoice_state(self.fiber2, expiry_hash, "Open")

        # 4. 两条直连通道仍就绪，失败未转移余额或留有未结算 TLC。
        deadline = time.time() + 60
        while time.time() < deadline:
            ab = self.fiber1.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            cb = fiber3.get_client().list_channels(
                {"pubkey": self.fiber2.get_pubkey()}
            )["channels"]
            if all(
                int(channel["offered_tlc_balance"], 16) == 0
                and int(channel["received_tlc_balance"], 16) == 0
                and all(
                    "RemoveAckConfirmed" in tlc["status"].values()
                    for tlc in channel["pending_tlcs"]
                )
                for channel in ab + cb
            ):
                break
            time.sleep(1)
        else:
            assert False, f"direct failures left unsettled TLCs: {ab}, {cb}"
        assert ab[0]["state"]["state_name"] == "ChannelReady"
        assert cb[0]["state"]["state_name"] == "ChannelReady"
        assert int(ab[0]["local_balance"], 16) == before_ab
        assert int(cb[0]["local_balance"], 16) == before_cb

    def _wait_direct_channels_settled(self, sender, receiver, expected_count):
        deadline = time.time() + 60
        sender_channels = []
        receiver_channels = []
        while time.time() < deadline:
            sender_channels = sender.get_client().list_channels(
                {"pubkey": receiver.get_pubkey()}
            )["channels"]
            receiver_channels = receiver.get_client().list_channels(
                {"pubkey": sender.get_pubkey()}
            )["channels"]
            if (
                len(sender_channels) == expected_count
                and len(receiver_channels) == expected_count
                and all(
                    channel["state"]["state_name"] == "ChannelReady"
                    and int(channel["offered_tlc_balance"], 16) == 0
                    and int(channel["received_tlc_balance"], 16) == 0
                    and all(
                        "RemoveAckConfirmed" in tlc["status"].values()
                        for tlc in channel["pending_tlcs"]
                    )
                    for channel in sender_channels + receiver_channels
                )
            ):
                return sender_channels, receiver_channels
            time.sleep(1)
        raise AssertionError(
            f"direct channels did not settle cleanly: sender={sender_channels}, receiver={receiver_channels}"
        )

    # TEST-MAP: FHP-04
    def test_direct_final_incorrect_amount_allows_immediate_followup(self):
        """
        1. 建立付款方与收款方之间的公开直连通道（343 CKB），双端确认就绪并记录初始余额。
        2. 收款方创建 1 CKB 非 MPP 发票，付款方不传发票文本仅用 hash 自动支付 0.5 CKB，双端核对金额不符失败、发票保持 Open 且余额不变。
        3. 不断连不重启，收款方新建 0.1 CKB 普通发票，付款方立即执行 dry_run 与真实付款，双端核对路由立即可用、发票 Paid 且余额精确转移 0.1 CKB。
        """
        # 拓扑：sender(fiber1) --[公开直连通道 343 CKB]--> receiver(fiber2)
        ckb = 100_000_000
        sender = self.fiber1
        receiver = self.fiber2

        # 1. 建立公开直连通道，等待图同步并在双端记录初始余额。
        self.open_channel(sender, receiver, 343 * ckb, 0, 0, 0)
        self.wait_graph_channels_sync(sender, 1)
        sender_channels, receiver_channels = self._wait_direct_channels_settled(
            sender, receiver, 1
        )
        before_sender_local = int(sender_channels[0]["local_balance"], 16)
        before_sender_remote = int(sender_channels[0]["remote_balance"], 16)
        before_receiver_local = int(receiver_channels[0]["local_balance"], 16)
        before_receiver_remote = int(receiver_channels[0]["remote_balance"], 16)
        assert before_sender_local == before_receiver_remote
        assert before_sender_remote == before_receiver_local

        # 2. 付款方以低于发票的 0.5 CKB 直连支付，验证末跳报 FinalIncorrectTlcAmount 且双端余额不变。
        bad_hash = ckb_hash(self.generate_random_preimage())
        receiver.get_client().new_invoice(
            {
                "amount": hex(1 * ckb),
                "currency": "Fibd",
                "description": "direct final incorrect amount refusal",
                "payment_hash": bad_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )
        bad_payment = sender.get_client().send_payment(
            {
                "target_pubkey": receiver.get_pubkey(),
                "amount": hex(ckb // 2),
                "payment_hash": bad_hash,
                "keysend": False,
            }
        )
        assert bad_payment["payment_hash"] == bad_hash
        self.wait_payment_state(sender, bad_hash, "Failed", timeout=120)
        failed = sender.get_client().get_payment({"payment_hash": bad_hash})
        assert "FinalIncorrectTlcAmount" in (failed.get("failed_error") or ""), failed
        self.wait_invoice_state(receiver, bad_hash, "Open")

        sender_after_fail, receiver_after_fail = self._wait_direct_channels_settled(
            sender, receiver, 1
        )
        assert int(sender_after_fail[0]["local_balance"], 16) == before_sender_local
        assert int(sender_after_fail[0]["remote_balance"], 16) == before_sender_remote
        assert int(receiver_after_fail[0]["local_balance"], 16) == before_receiver_local
        assert (
            int(receiver_after_fail[0]["remote_balance"], 16) == before_receiver_remote
        )

        # 3. 不断连重连，对收款方新建的 0.1 CKB 普通发票立即 dry_run 与真实付款，双端核对到账与余额守恒。
        good_amount = ckb // 10
        good_preimage = self.generate_random_preimage()
        good_hash = ckb_hash(good_preimage)
        good_invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(good_amount),
                "currency": "Fibd",
                "description": "immediate followup payment after amount refusal",
                "payment_preimage": good_preimage,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )["invoice_address"]

        dry_run = sender.get_client().send_payment(
            {
                "invoice": good_invoice,
                "dry_run": True,
            }
        )
        assert dry_run["payment_hash"] == good_hash

        good_payment = sender.get_client().send_payment({"invoice": good_invoice})
        assert good_payment["payment_hash"] == good_hash
        self.wait_payment_state(sender, good_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, good_hash, "Paid")

        sender_final, receiver_final = self._wait_direct_channels_settled(
            sender, receiver, 1
        )
        assert (
            int(sender_final[0]["local_balance"], 16)
            == before_sender_local - good_amount
        )
        assert (
            int(sender_final[0]["remote_balance"], 16)
            == before_sender_remote + good_amount
        )
        assert (
            int(receiver_final[0]["local_balance"], 16)
            == before_receiver_local + good_amount
        )
        assert (
            int(receiver_final[0]["remote_balance"], 16)
            == before_receiver_remote - good_amount
        )

    # TEST-MAP: FHP-05
    def test_direct_final_incorrect_expiry_allows_immediate_followup(self):
        """
        1. 建立付款方与收款方之间的公开直连通道（343 CKB），双端确认就绪并记录初始余额。
        2. 收款方创建要求 14 天最终到期的 1 CKB 非 MPP 发票，付款方以 48 小时到期上限直连支付，双端核对到期不符失败、发票 Open 且余额不变。
        3. 不断连不重启，收款方新建 0.1 CKB 普通发票，付款方立即执行 dry_run 与真实付款，双端核对路由立即可用、发票 Paid 且余额精确转移 0.1 CKB。
        """
        # 拓扑：sender(fiber1) --[公开直连通道 343 CKB]--> receiver(fiber2)
        ckb = 100_000_000
        sender = self.fiber1
        receiver = self.fiber2

        # 1. 建立公开直连通道，等待图同步并在双端记录初始余额。
        self.open_channel(sender, receiver, 343 * ckb, 0, 0, 0)
        self.wait_graph_channels_sync(sender, 1)
        sender_channels, receiver_channels = self._wait_direct_channels_settled(
            sender, receiver, 1
        )
        before_sender_local = int(sender_channels[0]["local_balance"], 16)
        before_sender_remote = int(sender_channels[0]["remote_balance"], 16)
        before_receiver_local = int(receiver_channels[0]["local_balance"], 16)
        before_receiver_remote = int(receiver_channels[0]["remote_balance"], 16)
        assert before_sender_local == before_receiver_remote
        assert before_sender_remote == before_receiver_local

        # 2. 付款方以 48 小时 tlc_expiry_limit 支付要求 14 天最终到期的发票，验证报 FinalIncorrectExpiryDelta 且双端余额不变。
        bad_hash = ckb_hash(self.generate_random_preimage())
        receiver.get_client().new_invoice(
            {
                "amount": hex(1 * ckb),
                "currency": "Fibd",
                "description": "direct final incorrect expiry refusal",
                "payment_hash": bad_hash,
                "hash_algorithm": "ckb_hash",
                "final_expiry_delta": hex(14 * 24 * 60 * 60 * 1000),
                "allow_mpp": False,
            }
        )
        bad_payment = sender.get_client().send_payment(
            {
                "target_pubkey": receiver.get_pubkey(),
                "amount": hex(1 * ckb),
                "payment_hash": bad_hash,
                "keysend": False,
                "tlc_expiry_limit": hex(48 * 60 * 60 * 1000),
            }
        )
        assert bad_payment["payment_hash"] == bad_hash
        self.wait_payment_state(sender, bad_hash, "Failed", timeout=120)
        failed = sender.get_client().get_payment({"payment_hash": bad_hash})
        assert "FinalIncorrectExpiryDelta" in (failed.get("failed_error") or ""), failed
        self.wait_invoice_state(receiver, bad_hash, "Open")

        sender_after_fail, receiver_after_fail = self._wait_direct_channels_settled(
            sender, receiver, 1
        )
        assert int(sender_after_fail[0]["local_balance"], 16) == before_sender_local
        assert int(sender_after_fail[0]["remote_balance"], 16) == before_sender_remote
        assert int(receiver_after_fail[0]["local_balance"], 16) == before_receiver_local
        assert (
            int(receiver_after_fail[0]["remote_balance"], 16) == before_receiver_remote
        )

        # 3. 不断连重连，对收款方新建的 0.1 CKB 普通发票立即 dry_run 与真实付款，双端核对到账与余额守恒。
        good_amount = ckb // 10
        good_preimage = self.generate_random_preimage()
        good_hash = ckb_hash(good_preimage)
        good_invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(good_amount),
                "currency": "Fibd",
                "description": "immediate followup payment after expiry refusal",
                "payment_preimage": good_preimage,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )["invoice_address"]

        dry_run = sender.get_client().send_payment(
            {
                "invoice": good_invoice,
                "dry_run": True,
            }
        )
        assert dry_run["payment_hash"] == good_hash

        good_payment = sender.get_client().send_payment({"invoice": good_invoice})
        assert good_payment["payment_hash"] == good_hash
        self.wait_payment_state(sender, good_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, good_hash, "Paid")

        sender_final, receiver_final = self._wait_direct_channels_settled(
            sender, receiver, 1
        )
        assert (
            int(sender_final[0]["local_balance"], 16)
            == before_sender_local - good_amount
        )
        assert (
            int(sender_final[0]["remote_balance"], 16)
            == before_sender_remote + good_amount
        )
        assert (
            int(receiver_final[0]["local_balance"], 16)
            == before_receiver_local + good_amount
        )
        assert (
            int(receiver_final[0]["remote_balance"], 16)
            == before_receiver_remote - good_amount
        )

    # TEST-MAP: FHP-06
    def test_parallel_direct_channels_remain_routable_after_final_amount_fail(self):
        """
        1. 在付款方与收款方间建立两条非对称出账余额的公开直连通道 AB1（20 CKB）与 AB2（2 CKB），先经 AB2 成功支付 0.1 CKB 写入路由历史。
        2. 收款方创建 6 CKB 非 MPP 发票，付款方用自动 send_payment 支付 5 CKB（仅 AB1 可承载）触发金额不符，双端核对失败与双通道余额不变。
        3. 不断连重连，付款方先用自动 dry_run 与付款付 3 CKB 普通发票（仅 AB1 可承载）验证 AB1 未被自动寻路拉黑。
        4. 在付款方侧禁用 AB1 并确认收款方侧双通道仍就绪，再用自动 dry_run 与付款付 0.1 CKB 普通发票验证已入历史的 AB2 也未被连带拉黑。
        """
        # 拓扑：sender(fiber1) ==[公开 AB1(20 CKB) / 公开 AB2(2 CKB)]==> receiver(fiber2)
        ckb = 100_000_000
        sender = self.fiber1
        receiver = self.fiber2

        # 1. 建立非对称公开直连通道 AB1（20 CKB）与 AB2（2 CKB），并先经 AB2 成功支付 0.1 CKB 写入路由历史。
        ab1_id = self.open_channel(sender, receiver, 20 * ckb, 0, 0, 0)
        ab2_id = self.open_channel(sender, receiver, 2 * ckb, 0, 0, 0)
        self.wait_graph_channels_sync(sender, 2)

        sender_init, receiver_init = self._wait_direct_channels_settled(
            sender, receiver, 2
        )
        sender_by_id = {ch["channel_id"]: ch for ch in sender_init}
        assert set(sender_by_id.keys()) == {ab1_id, ab2_id}
        ab2_outpoint = sender_by_id[ab2_id]["channel_outpoint"]

        seed_amount = ckb // 10
        seed_route = sender.get_client().build_router(
            {
                "amount": hex(seed_amount),
                "hops_info": [
                    {
                        "pubkey": receiver.get_pubkey(),
                        "channel_outpoint": ab2_outpoint,
                    }
                ],
            }
        )["router_hops"]
        seed_payment = sender.get_client().send_payment_with_router(
            {"keysend": True, "router": seed_route}
        )
        self.wait_payment_state(
            sender, seed_payment["payment_hash"], "Success", timeout=120
        )

        sender_seeded, receiver_seeded = self._wait_direct_channels_settled(
            sender, receiver, 2
        )
        seeded_sender_local = {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in sender_seeded
        }
        seeded_receiver_local = {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in receiver_seeded
        }
        assert seeded_sender_local[ab1_id] == 20 * ckb
        assert seeded_sender_local[ab2_id] == 2 * ckb - seed_amount
        assert seeded_receiver_local[ab1_id] == 0
        assert seeded_receiver_local[ab2_id] == seed_amount

        # 2. 用超过 AB2 余额的 5 CKB 自动支付触发 AB1 末跳金额不符，双端确认失败且余额无变化。
        bad_hash = ckb_hash(self.generate_random_preimage())
        receiver.get_client().new_invoice(
            {
                "amount": hex(6 * ckb),
                "currency": "Fibd",
                "description": "parallel direct channel final amount refusal",
                "payment_hash": bad_hash,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )
        bad_payment = sender.get_client().send_payment(
            {
                "target_pubkey": receiver.get_pubkey(),
                "amount": hex(5 * ckb),
                "payment_hash": bad_hash,
                "keysend": False,
            }
        )
        assert bad_payment["payment_hash"] == bad_hash
        self.wait_payment_state(sender, bad_hash, "Failed", timeout=120)
        failed = sender.get_client().get_payment({"payment_hash": bad_hash})
        assert "FinalIncorrectTlcAmount" in (failed.get("failed_error") or ""), failed
        self.wait_invoice_state(receiver, bad_hash, "Open")

        sender_after_fail, receiver_after_fail = self._wait_direct_channels_settled(
            sender, receiver, 2
        )
        assert {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in sender_after_fail
        } == seeded_sender_local
        assert {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in receiver_after_fail
        } == seeded_receiver_local

        # 3. 不断连重连，自动 dry_run 与付款支付 3 CKB（仅 AB1 可承载），双端验证 AB1 未被自动寻路拉黑。
        ab1_amount = 3 * ckb
        ab1_preimage = self.generate_random_preimage()
        ab1_hash = ckb_hash(ab1_preimage)
        ab1_invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(ab1_amount),
                "currency": "Fibd",
                "description": "verify AB1 unpenalized by automatic routing",
                "payment_preimage": ab1_preimage,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )["invoice_address"]
        dry_ab1 = sender.get_client().send_payment(
            {"invoice": ab1_invoice, "dry_run": True}
        )
        assert dry_ab1["payment_hash"] == ab1_hash
        pay_ab1 = sender.get_client().send_payment({"invoice": ab1_invoice})
        assert pay_ab1["payment_hash"] == ab1_hash
        self.wait_payment_state(sender, ab1_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, ab1_hash, "Paid")

        sender_after_ab1, receiver_after_ab1 = self._wait_direct_channels_settled(
            sender, receiver, 2
        )
        after_ab1_sender_local = {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in sender_after_ab1
        }
        after_ab1_receiver_local = {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in receiver_after_ab1
        }
        assert (
            after_ab1_sender_local[ab1_id] == seeded_sender_local[ab1_id] - ab1_amount
        )
        assert after_ab1_sender_local[ab2_id] == seeded_sender_local[ab2_id]
        assert (
            after_ab1_receiver_local[ab1_id]
            == seeded_receiver_local[ab1_id] + ab1_amount
        )
        assert after_ab1_receiver_local[ab2_id] == seeded_receiver_local[ab2_id]

        # 4. 在付款方侧禁用 AB1，再用自动 dry_run 与付款支付 0.1 CKB，双端验证已入历史的 AB2 也未被连带拉黑。
        sender.get_client().update_channel({"channel_id": ab1_id, "enabled": False})
        deadline = time.time() + 30
        while time.time() < deadline:
            sender_channels = {
                ch["channel_id"]: ch
                for ch in sender.get_client().list_channels(
                    {"pubkey": receiver.get_pubkey()}
                )["channels"]
            }
            if (
                sender_channels[ab1_id]["enabled"] is False
                and sender_channels[ab2_id]["enabled"] is True
            ):
                break
            time.sleep(0.5)
        else:
            raise AssertionError(
                f"AB1 did not become disabled on sender: {sender_channels}"
            )
        receiver_after_disable = receiver.get_client().list_channels(
            {"pubkey": sender.get_pubkey()}
        )["channels"]
        assert len(receiver_after_disable) == 2
        assert all(
            ch["state"]["state_name"] == "ChannelReady" for ch in receiver_after_disable
        ), receiver_after_disable

        ab2_amount = ckb // 10
        ab2_preimage = self.generate_random_preimage()
        ab2_hash = ckb_hash(ab2_preimage)
        ab2_invoice = receiver.get_client().new_invoice(
            {
                "amount": hex(ab2_amount),
                "currency": "Fibd",
                "description": "verify seeded sibling AB2 unpenalized by automatic routing",
                "payment_preimage": ab2_preimage,
                "hash_algorithm": "ckb_hash",
                "allow_mpp": False,
            }
        )["invoice_address"]
        dry_ab2 = sender.get_client().send_payment(
            {"invoice": ab2_invoice, "dry_run": True}
        )
        assert dry_ab2["payment_hash"] == ab2_hash
        pay_ab2 = sender.get_client().send_payment({"invoice": ab2_invoice})
        assert pay_ab2["payment_hash"] == ab2_hash
        self.wait_payment_state(sender, ab2_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, ab2_hash, "Paid")

        sender_after_ab2, receiver_after_ab2 = self._wait_direct_channels_settled(
            sender, receiver, 2
        )
        after_ab2_sender_local = {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in sender_after_ab2
        }
        after_ab2_receiver_local = {
            ch["channel_id"]: int(ch["local_balance"], 16) for ch in receiver_after_ab2
        }
        assert after_ab2_sender_local[ab1_id] == after_ab1_sender_local[ab1_id]
        assert (
            after_ab2_sender_local[ab2_id]
            == after_ab1_sender_local[ab2_id] - ab2_amount
        )
        assert after_ab2_receiver_local[ab1_id] == after_ab1_receiver_local[ab1_id]
        assert (
            after_ab2_receiver_local[ab2_id]
            == after_ab1_receiver_local[ab2_id] + ab2_amount
        )

    def _remaining_budget(self, deadline, stage):
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            raise AssertionError(
                f"{stage}: deadline exhausted before completion "
                f"(remaining={remaining:.2f}s)"
            )
        return remaining

    def _single_shot_client(self, node, *, deadline, stage):
        remaining = self._remaining_budget(deadline, stage)
        return FiberRPCClient(
            node.get_client().url, try_count=1, timeout=min(5.0, remaining)
        )

    def _dial_peer(
        self, caller, target, *, deadline=None, timeout=30, stage="dial_peer"
    ):
        end = deadline if deadline is not None else time.monotonic() + timeout
        target_info = self._single_shot_client(
            target, deadline=end, stage=f"{stage}:target_node_info"
        ).node_info()
        caller_info = self._single_shot_client(
            caller, deadline=end, stage=f"{stage}:caller_node_info"
        ).node_info()
        target_pubkey = target_info["pubkey"]
        caller_pubkey = caller_info["pubkey"]
        target_addr = target_info["addresses"][0].replace("0.0.0.0", "127.0.0.1")
        self._single_shot_client(
            caller, deadline=end, stage=f"{stage}:connect_peer"
        ).connect_peer({"address": target_addr, "save": False})

        caller_peers = []
        target_peers = []
        while time.monotonic() < end:
            caller_peers = (
                self._single_shot_client(
                    caller, deadline=end, stage=f"{stage}:caller_list_peers"
                )
                .list_peers()
                .get("peers")
                or []
            )
            target_peers = (
                self._single_shot_client(
                    target, deadline=end, stage=f"{stage}:target_list_peers"
                )
                .list_peers()
                .get("peers")
                or []
            )
            if any(
                peer.get("pubkey") == target_pubkey for peer in caller_peers
            ) and any(peer.get("pubkey") == caller_pubkey for peer in target_peers):
                return
            remaining = end - time.monotonic()
            if remaining <= 0.5:
                break
            time.sleep(min(0.5, remaining - 0.5))
        raise AssertionError(
            f"{stage}: peer session did not establish before deadline: "
            f"caller_peers={caller_peers}, target_peers={target_peers}"
        )

    def _wait_peer_absent(
        self, node, pubkey, *, deadline=None, timeout=30, stage="wait_peer_absent"
    ):
        end = deadline if deadline is not None else time.monotonic() + timeout
        peers = []
        while time.monotonic() < end:
            peers = (
                self._single_shot_client(node, deadline=end, stage=stage)
                .list_peers()
                .get("peers")
                or []
            )
            if not any(peer.get("pubkey") == pubkey for peer in peers):
                return
            remaining = end - time.monotonic()
            if remaining <= 0.5:
                break
            time.sleep(min(0.5, remaining - 0.5))
        raise AssertionError(
            f"{stage}: peer {pubkey} still present in list_peers at deadline: {peers}"
        )

    def _is_channel_tlcs_settled(self, channel):
        return (
            int(channel["offered_tlc_balance"], 16) == 0
            and int(channel["received_tlc_balance"], 16) == 0
            and all(
                "RemoveAckConfirmed" in tlc["status"].values()
                for tlc in channel["pending_tlcs"]
            )
        )

    def _assert_channel_settled_snapshot(
        self,
        channel,
        expected_local,
        expected_remote,
        *,
        require_ready=True,
        label="",
    ):
        if require_ready:
            assert (
                channel["state"]["state_name"] == "ChannelReady"
            ), f"{label}: unexpected channel state: {channel}"
        assert (
            int(channel["local_balance"], 16) == expected_local
        ), f"{label}: local_balance mismatch: {channel}"
        assert (
            int(channel["remote_balance"], 16) == expected_remote
        ), f"{label}: remote_balance mismatch: {channel}"
        assert self._is_channel_tlcs_settled(
            channel
        ), f"{label}: unsettled TLCs remain: {channel}"

    def _wait_channel_settled_by_id(
        self,
        node,
        peer_pubkey,
        channel_id,
        *,
        deadline=None,
        timeout=60,
        stage="wait_channel_settled",
    ):
        end = deadline if deadline is not None else time.monotonic() + timeout
        matched = None
        while time.monotonic() < end:
            channels = self._single_shot_client(
                node, deadline=end, stage=stage
            ).list_channels({"pubkey": peer_pubkey})["channels"]
            matched = next(
                (ch for ch in channels if ch["channel_id"] == channel_id),
                None,
            )
            if (
                matched is not None
                and matched["state"]["state_name"] == "ChannelReady"
                and self._is_channel_tlcs_settled(matched)
            ):
                if deadline is not None:
                    self._remaining_budget(deadline, f"{stage}:after_return")
                return matched
            remaining = end - time.monotonic()
            if remaining <= 0.5:
                break
            time.sleep(min(0.5, remaining - 0.5))
        raise AssertionError(
            f"{stage}: channel {channel_id} did not settle before deadline: {matched}"
        )

    def _wait_direct_dry_run_ready(
        self, payer, target_pubkey, amount, *, deadline, stage, udt_type_script=None
    ):
        last_err = None
        payload = {
            "target_pubkey": target_pubkey,
            "amount": hex(amount),
            "keysend": True,
            "dry_run": True,
        }
        if udt_type_script is not None:
            payload["udt_type_script"] = udt_type_script
        while time.monotonic() < deadline:
            client = self._single_shot_client(payer, deadline=deadline, stage=stage)
            try:
                res = client.send_payment(payload)
            except (AssertionError, FiberRPCTransportError):
                raise
            except Exception as exc:
                err_lower = str(exc).lower()
                if (
                    "no path found" not in err_lower
                    and "failed to build route" not in err_lower
                ):
                    raise
                last_err = exc
            else:
                assert (
                    isinstance(res, dict)
                    and res.get("payment_hash")
                    and res.get("status") == "Created"
                ), f"{stage}: unexpected direct dry_run response: {res}"
                self._remaining_budget(deadline, f"{stage}:after_return")
                return res
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                break
            time.sleep(min(0.5, remaining - 0.5))
        raise AssertionError(
            f"{stage}: direct hop dry_run did not become routable before deadline: {last_err}"
        )

    def _wait_invoice_state_bounded(
        self, node, payment_hash, expected_status, *, deadline, stage
    ):
        last_invoice = None
        while time.monotonic() < deadline:
            last_invoice = self._single_shot_client(
                node, deadline=deadline, stage=stage
            ).get_invoice({"payment_hash": payment_hash})
            if last_invoice.get("status") == expected_status:
                return last_invoice
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                break
            time.sleep(min(0.5, remaining - 0.5))
        raise AssertionError(
            f"{stage}: invoice {payment_hash} did not reach {expected_status} "
            f"before deadline: {last_invoice}"
        )

    def _assert_no_announced_addrs(
        self, observer, pubkeys, *, deadline=None, stage="check_announced_addrs"
    ):
        if deadline is not None:
            client = self._single_shot_client(observer, deadline=deadline, stage=stage)
        else:
            client = observer.get_client()
        nodes = client.graph_nodes({"limit": hex(100)}).get("nodes", [])
        by_pubkey = {node["pubkey"]: node.get("addresses") or [] for node in nodes}
        for pubkey in pubkeys:
            assert not by_pubkey.get(
                pubkey
            ), f"node {pubkey} unexpectedly announced dialable addresses: {by_pubkey.get(pubkey)}"

    def _get_peer_session_addr(
        self, node, peer_pubkey, *, deadline=None, stage="peer_session_addr"
    ):
        if deadline is not None:
            client = self._single_shot_client(node, deadline=deadline, stage=stage)
        else:
            client = node.get_client()
        peers = client.list_peers().get("peers") or []
        matched = [peer for peer in peers if peer.get("pubkey") == peer_pubkey]
        assert len(matched) == 1 and matched[0].get(
            "address"
        ), f"{stage}: expected single peer session for {peer_pubkey}, got {peers}"
        if deadline is not None:
            self._remaining_budget(deadline, f"{stage}:after_return")
        return matched[0]["address"]

    def _wait_payment_state_bounded(
        self, node, payment_hash, expected_status, *, deadline, stage
    ):
        last_payment = None
        while time.monotonic() < deadline:
            last_payment = self._single_shot_client(
                node, deadline=deadline, stage=stage
            ).get_payment({"payment_hash": payment_hash})
            if last_payment.get("status") == expected_status:
                self._remaining_budget(deadline, f"{stage}:after_return")
                return last_payment
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                break
            time.sleep(min(0.5, remaining - 0.5))
        raise AssertionError(
            f"{stage}: payment {payment_hash} did not reach {expected_status} "
            f"before deadline: {last_payment}"
        )

    def _send_payment_expect_no_path(
        self, sender, payload, *, deadline, label, wall_t0=None, mono_t0=None
    ):
        client = self._single_shot_client(sender, deadline=deadline, stage=label)
        try:
            res = client.send_payment(payload)
        except (AssertionError, FiberRPCTransportError):
            raise
        except Exception as exc:
            assert (
                "no path found" in str(exc).lower()
            ), f"{label}: expected no path found error, got: {exc}"
            assert (
                time.monotonic() <= deadline
            ), f"{label}: no path found returned after cooldown deadline"
            return
        drift_note = ""
        if wall_t0 is not None and mono_t0 is not None:
            wall_elapsed = time.time() - wall_t0
            mono_elapsed = time.monotonic() - mono_t0
            drift_note = (
                f" (wall_elapsed={wall_elapsed:.2f}s, "
                f"mono_elapsed={mono_elapsed:.2f}s, "
                f"drift={wall_elapsed - mono_elapsed:.2f}s)"
            )
        raise AssertionError(f"{label}: expected no path found{drift_note}, got {res}")

    # TEST-MAP: HIST-01
    def test_amount_zero_failure_recovers_after_cooldown_and_clears_on_small_success(
        self,
    ):
        """
        1. 建立 sender --公开(300 CKB)--> relay --私有(200 CKB)--> receiver（A→H、S→H 主动建连且 A/S 不公告可拨地址），经 hop_hints 预热付 0.01 CKB 确认通路。
        2. 停 receiver 后 sender 经 hop_hints 付 0.01 CKB 触发 amount=0 失败，确认失败终态且在线端无结算。
        3. 重启 receiver（S→H）与 sender（A→H），在共享冷却截止时间内先确认单跳 A→H 与 H→S 均已恢复可寻路且账本不变，再于 [t_after+20s, t_before+55s] 内验证双跳 0.01 CKB 的 dry_run 与新发票实付均报 no path found。
        4. 待 >= t_after+62s 后，先后对 0.01 CKB 与 5 CKB 执行 dry_run 验证恢复可寻路，再实付 0.01 CKB 探测成功后立即不等待用新发票实付 5 CKB，核对四端余额精确转移 5.01 CKB 且两张新发票均 Paid。
        """
        # 拓扑：sender(A) --[公开 V2 300 CKB]--> relay(H=fiber2) --[私有 V2 200 CKB]--> receiver(S)
        ckb = 100_000_000
        small_amount = ckb // 100  # 0.01 CKB
        large_amount = 5 * ckb  # 5 CKB
        relay = self.fiber2

        # 1. 启动静默 A/S，A→H、S→H 出站建连并直调 open_channel 建公开 A-H 与私有 H-S，预热付 0.01 CKB 确认通路。
        silent_env = {"FIBER_ANNOUNCE_LISTENING_ADDR": "false"}
        sender = self.start_new_fiber(
            self.generate_account(10000),
            env=silent_env,
        )
        receiver = self.start_new_fiber(
            self.generate_account(10000),
            env=silent_env,
        )
        sender_pubkey = sender.get_pubkey()
        relay_pubkey = relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()

        self._dial_peer(sender, relay)
        self._dial_peer(receiver, relay)
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        sender.get_client().open_channel(
            {
                "pubkey": relay_pubkey,
                "funding_amount": hex(300 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": True,
            }
        )
        ah_id = self.wait_for_new_channel_state(
            sender.get_client(), relay_pubkey, "ChannelReady", set()
        )
        relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(200 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": False,
            }
        )
        hs_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", set()
        )

        ah_sender = self._wait_channel_settled_by_id(
            sender, relay_pubkey, ah_id, timeout=120
        )
        self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id, timeout=120)
        hs_relay = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs_id, timeout=120
        )
        self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id, timeout=120)
        self.wait_graph_channels_sync(sender, 1)
        sender_graph = sender.get_client().graph_channels({"limit": hex(100)})[
            "channels"
        ]
        assert [ch["channel_outpoint"] for ch in sender_graph] == [
            ah_sender["channel_outpoint"]
        ]
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        hs_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": hs_relay["channel_outpoint"],
            "fee_rate": hs_relay["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": hs_relay["tlc_expiry_delta"],
        }

        warmup_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-01 warmup payment",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        warmup_hash = warmup_inv["invoice"]["data"]["payment_hash"]
        warmup_pay = sender.get_client().send_payment(
            {
                "invoice": warmup_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert warmup_pay["payment_hash"] == warmup_hash
        self.wait_payment_state(sender, warmup_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, warmup_hash, "Paid")

        base_ah_s = self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id)
        base_ah_r = self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id)
        base_hs_r = self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id)
        base_hs_c = self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id)
        base_ah_s_local = int(base_ah_s["local_balance"], 16)
        base_ah_s_remote = int(base_ah_s["remote_balance"], 16)
        base_ah_r_local = int(base_ah_r["local_balance"], 16)
        base_ah_r_remote = int(base_ah_r["remote_balance"], 16)
        base_hs_r_local = int(base_hs_r["local_balance"], 16)
        base_hs_r_remote = int(base_hs_r["remote_balance"], 16)
        base_hs_c_local = int(base_hs_c["local_balance"], 16)
        base_hs_c_remote = int(base_hs_c["remote_balance"], 16)
        assert base_ah_s_local == base_ah_r_remote
        assert base_ah_s_remote == base_ah_r_local
        assert base_hs_r_local == base_hs_c_remote
        assert base_hs_r_remote == base_hs_c_local

        # 2. 停 receiver 后发起 0.01 CKB 付款触发 amount=0 失败，记录 [t_before, t_after] 并核对在线端无结算。
        offline_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-01 offline UnknownNextPeer trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        offline_hash = offline_inv["invoice"]["data"]["payment_hash"]
        receiver.stop()
        self._wait_peer_absent(relay, receiver_pubkey, timeout=30)

        t_before = time.monotonic()
        offline_pay = sender.get_client().send_payment(
            {
                "invoice": offline_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert offline_pay["payment_hash"] == offline_hash
        self.wait_payment_state(sender, offline_hash, "Failed", timeout=60)
        t_after = time.monotonic()

        cooldown_cutoff = t_before + 55.0
        fail_ah_s = self._wait_channel_settled_by_id(
            sender,
            relay_pubkey,
            ah_id,
            deadline=cooldown_cutoff,
            stage="HIST-01 offline fail_ah_s",
        )
        fail_ah_r = self._wait_channel_settled_by_id(
            relay,
            sender_pubkey,
            ah_id,
            deadline=cooldown_cutoff,
            stage="HIST-01 offline fail_ah_r",
        )
        self._assert_channel_settled_snapshot(
            fail_ah_s, base_ah_s_local, base_ah_s_remote, label="offline ah_s"
        )
        self._assert_channel_settled_snapshot(
            fail_ah_r, base_ah_r_local, base_ah_r_remote, label="offline ah_r"
        )
        relay_hs_during_stop = next(
            ch
            for ch in self._single_shot_client(
                relay, deadline=cooldown_cutoff, stage="HIST-01 offline hs_r"
            ).list_channels({"pubkey": receiver_pubkey})["channels"]
            if ch["channel_id"] == hs_id
        )
        self._assert_channel_settled_snapshot(
            relay_hs_during_stop,
            base_hs_r_local,
            base_hs_r_remote,
            require_ready=False,
            label="offline hs_r",
        )

        # 3. 重启 receiver 与 sender（沿用 S→H、A→H 拨号），先做单跳可路由正对照，再在 [t_after+20s, t_before+55s] 内验证双跳拒付。
        receiver.start(
            fnn_log_level=self.fnn_log_level,
            timeout=self._remaining_budget(cooldown_cutoff, "HIST-01 receiver.start"),
        )
        self._dial_peer(
            receiver, relay, deadline=cooldown_cutoff, stage="HIST-01 S->H reconnect"
        )
        after_s_hs_r = self._wait_channel_settled_by_id(
            relay,
            receiver_pubkey,
            hs_id,
            deadline=cooldown_cutoff,
            stage="HIST-01 after_s hs_r",
        )
        after_s_hs_c = self._wait_channel_settled_by_id(
            receiver,
            relay_pubkey,
            hs_id,
            deadline=cooldown_cutoff,
            stage="HIST-01 after_s hs_c",
        )
        self._assert_channel_settled_snapshot(
            after_s_hs_r, base_hs_r_local, base_hs_r_remote, label="after_s hs_r"
        )
        self._assert_channel_settled_snapshot(
            after_s_hs_c, base_hs_c_local, base_hs_c_remote, label="after_s hs_c"
        )
        self._wait_direct_dry_run_ready(
            relay,
            receiver_pubkey,
            small_amount,
            deadline=cooldown_cutoff,
            stage="HIST-01 H->S direct dry_run ready",
        )
        self._wait_invoice_state_bounded(
            receiver,
            offline_hash,
            "Open",
            deadline=cooldown_cutoff,
            stage="HIST-01 offline invoice Open",
        )

        sender.stop()
        self._remaining_budget(cooldown_cutoff, "HIST-01 after sender.stop")
        self._wait_peer_absent(
            relay,
            sender_pubkey,
            deadline=cooldown_cutoff,
            stage="HIST-01 sender stop absent",
        )
        sender.start(
            fnn_log_level=self.fnn_log_level,
            timeout=self._remaining_budget(cooldown_cutoff, "HIST-01 sender.start"),
        )
        self._dial_peer(
            sender, relay, deadline=cooldown_cutoff, stage="HIST-01 A->H reconnect"
        )
        after_a_ah_s = self._wait_channel_settled_by_id(
            sender,
            relay_pubkey,
            ah_id,
            deadline=cooldown_cutoff,
            stage="HIST-01 after_a ah_s",
        )
        after_a_ah_r = self._wait_channel_settled_by_id(
            relay,
            sender_pubkey,
            ah_id,
            deadline=cooldown_cutoff,
            stage="HIST-01 after_a ah_r",
        )
        self._assert_channel_settled_snapshot(
            after_a_ah_s, base_ah_s_local, base_ah_s_remote, label="after_a ah_s"
        )
        self._assert_channel_settled_snapshot(
            after_a_ah_r, base_ah_r_local, base_ah_r_remote, label="after_a ah_r"
        )
        restarted_graph = self._single_shot_client(
            sender, deadline=cooldown_cutoff, stage="HIST-01 restarted graph_channels"
        ).graph_channels({"limit": hex(100)})["channels"]
        assert [ch["channel_outpoint"] for ch in restarted_graph] == [
            ah_sender["channel_outpoint"]
        ]
        self._wait_direct_dry_run_ready(
            sender,
            relay_pubkey,
            small_amount,
            deadline=cooldown_cutoff,
            stage="HIST-01 A->H direct dry_run ready",
        )
        self._assert_no_announced_addrs(
            relay,
            [sender_pubkey, receiver_pubkey],
            deadline=cooldown_cutoff,
            stage="HIST-01 restarted announced_addrs",
        )

        cooldown_start = t_after + 20.0
        assert cooldown_start < cooldown_cutoff - 1.0, (
            f"HIST-01: failure duration left no room for 20s..55s cooldown window "
            f"(t_after - t_before={t_after - t_before:.2f}s)"
        )
        self._remaining_budget(cooldown_cutoff, "HIST-01 before cooldown probes")
        if time.monotonic() < cooldown_start:
            time.sleep(cooldown_start - time.monotonic())

        cooldown_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-01 cooldown new_invoice"
        ).new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-01 cooldown rejection check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        cooldown_hash = cooldown_inv["invoice"]["data"]["payment_hash"]
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-01 cooldown dry_run (~20s)",
        )

        # 将真实付款负探针放到冷却窗口后段（t_before + 50s .. 55s），同时覆盖较晚的提前放行回归。
        late_cooldown_start = t_before + 50.0
        assert (
            late_cooldown_start < cooldown_cutoff - 1.0
        ), "HIST-01: invalid late cooldown probe window"
        self._remaining_budget(cooldown_cutoff, "HIST-01 before late cooldown probe")
        if time.monotonic() < late_cooldown_start:
            time.sleep(late_cooldown_start - time.monotonic())

        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
            },
            deadline=cooldown_cutoff,
            label="HIST-01 cooldown real send_payment (~50s)",
        )
        self.wait_invoice_state(receiver, cooldown_hash, "Open")
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id),
            base_ah_s_local,
            base_ah_s_remote,
            label="after_cooldown ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id),
            base_ah_r_local,
            base_ah_r_remote,
            label="after_cooldown ah_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id),
            base_hs_r_local,
            base_hs_r_remote,
            label="after_cooldown hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id),
            base_hs_c_local,
            base_hs_c_remote,
            label="after_cooldown hs_c",
        )

        # 4. 待 >= t_after+62s 后先做 0.01/5 CKB dry_run，再实付 0.01 CKB 探测并立即不等待实付 5 CKB，核对四端余额守恒。
        recovery_time = t_after + 62.0
        if time.monotonic() < recovery_time:
            time.sleep(recovery_time - time.monotonic())

        probe_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-01 post-cooldown small probe",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        probe_hash = probe_inv["invoice"]["data"]["payment_hash"]
        large_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(large_amount),
                "currency": "Fibd",
                "description": "HIST-01 immediate large payment after small probe",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        large_hash = large_inv["invoice"]["data"]["payment_hash"]

        dry_small = sender.get_client().send_payment(
            {
                "invoice": probe_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            }
        )
        assert dry_small["payment_hash"] == probe_hash
        dry_large = sender.get_client().send_payment(
            {
                "invoice": large_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            }
        )
        assert dry_large["payment_hash"] == large_hash

        probe_pay = sender.get_client().send_payment(
            {
                "invoice": probe_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert probe_pay["payment_hash"] == probe_hash
        self.wait_payment_state(sender, probe_hash, "Success", timeout=120)

        # 小额探测成功后立即不等待（且不插入收款端轮询）单次提交 5 CKB 大额实付。
        large_pay = FiberRPCClient(
            sender.get_client().url, try_count=1, timeout=30
        ).send_payment(
            {
                "invoice": large_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert large_pay["payment_hash"] == large_hash
        self.wait_payment_state(sender, large_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, probe_hash, "Paid")
        self.wait_invoice_state(receiver, large_hash, "Paid")

        total_transfer = small_amount + large_amount
        final_ah_s = self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id)
        final_ah_r = self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id)
        final_hs_r = self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id)
        final_hs_c = self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id)
        self._assert_channel_settled_snapshot(
            final_ah_s,
            base_ah_s_local - total_transfer,
            base_ah_s_remote + total_transfer,
            label="final ah_s",
        )
        self._assert_channel_settled_snapshot(
            final_ah_r,
            base_ah_r_local + total_transfer,
            base_ah_r_remote - total_transfer,
            label="final ah_r",
        )
        self._assert_channel_settled_snapshot(
            final_hs_r,
            base_hs_r_local - total_transfer,
            base_hs_r_remote + total_transfer,
            label="final hs_r",
        )
        self._assert_channel_settled_snapshot(
            final_hs_c,
            base_hs_c_local + total_transfer,
            base_hs_c_remote - total_transfer,
            label="final hs_c",
        )

    # TEST-MAP: HIST-02
    def test_nonzero_failure_recorded_after_amount_zero_cooldown(self):
        """
        1. 建立 sender --公开(300 CKB)--> relay --私有(H 侧出账 10 CKB)--> receiver（A→H、S→H 建连且 A/S 静默），确认余额后停 receiver 付 1 CKB 触发 amount=0 失败。
        2. 重启 receiver（S→H），先验证单跳 H→S 可路由且账本不变，在冷却期 [t_after+20s, t_before+55s] 内（含前段 ~20s 与后段 ~50s）验证 1 CKB 的 dry_run 持续报 no path found。
        3. 待 >= t_after+62s 后预建后续发票，先验证 20 CKB dry_run 恢复可寻路，再在统一 55s 预算内发起单分片 20 CKB 实付命中 H-S 10 CKB 余额不足失败，确认失败终态、发票 Open 且四端无结算。
        4. 在同一 <60s 预算内紧接着不等待，验证新发票的 20 CKB / 25 CKB dry_run 与 20 CKB 实付立即报 no path found、无 hop_hints 的 A→H 20 CKB dry_run 仍可寻路，同时新发票 1 CKB 实付立即 Success、发票 Paid 且四端余额精确转移 1 CKB。
        """
        # 拓扑：sender(A) --[公开 V2 300 CKB]--> relay(H=fiber2) --[私有 V2 H 侧 10 CKB]--> receiver(S)
        ckb = 100_000_000
        one_ckb = 1 * ckb
        twenty_ckb = 20 * ckb
        twenty_five_ckb = 25 * ckb
        relay = self.fiber2

        # 1. 建立拓扑并核对 H-S 出账余额为 10 CKB，停 receiver 后付 1 CKB 触发 amount=0 失败。
        silent_env = {"FIBER_ANNOUNCE_LISTENING_ADDR": "false"}
        sender = self.start_new_fiber(self.generate_account(10000), env=silent_env)
        receiver = self.start_new_fiber(self.generate_account(10000), env=silent_env)
        sender_pubkey = sender.get_pubkey()
        relay_pubkey = relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()

        self._dial_peer(sender, relay)
        self._dial_peer(receiver, relay)
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        sender.get_client().open_channel(
            {
                "pubkey": relay_pubkey,
                "funding_amount": hex(300 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": True,
            }
        )
        ah_id = self.wait_for_new_channel_state(
            sender.get_client(), relay_pubkey, "ChannelReady", set()
        )
        temp_hs_id = relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(10 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": False,
            }
        )["temporary_channel_id"]
        pending_deadline = time.monotonic() + 30.0
        while time.monotonic() < pending_deadline:
            pending_channels = self._single_shot_client(
                receiver, deadline=pending_deadline, stage="HIST-02 poll pending HS"
            ).list_channels({"pubkey": relay_pubkey, "only_pending": True})["channels"]
            if any(ch["channel_id"] == temp_hs_id for ch in pending_channels):
                break
            time.sleep(0.5)
        else:
            raise AssertionError(
                f"HIST-02: receiver did not observe pending channel {temp_hs_id} within 30s"
            )
        accepted_hs_id = FiberRPCClient(
            receiver.get_client().url, try_count=1, timeout=15.0
        ).accept_channel(
            {
                "temporary_channel_id": temp_hs_id,
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
            }
        )[
            "channel_id"
        ]
        hs_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", set()
        )
        assert hs_id == accepted_hs_id, (hs_id, accepted_hs_id)

        base_ah_s = self._wait_channel_settled_by_id(
            sender, relay_pubkey, ah_id, timeout=120
        )
        base_ah_r = self._wait_channel_settled_by_id(
            relay, sender_pubkey, ah_id, timeout=120
        )
        base_hs_r = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs_id, timeout=120
        )
        base_hs_c = self._wait_channel_settled_by_id(
            receiver, relay_pubkey, hs_id, timeout=120
        )
        self.wait_graph_channels_sync(sender, 1)
        sender_graph = sender.get_client().graph_channels({"limit": hex(100)})[
            "channels"
        ]
        assert [ch["channel_outpoint"] for ch in sender_graph] == [
            base_ah_s["channel_outpoint"]
        ]
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        base_ah_s_local = int(base_ah_s["local_balance"], 16)
        base_ah_s_remote = int(base_ah_s["remote_balance"], 16)
        base_ah_r_local = int(base_ah_r["local_balance"], 16)
        base_ah_r_remote = int(base_ah_r["remote_balance"], 16)
        base_hs_r_local = int(base_hs_r["local_balance"], 16)
        base_hs_r_remote = int(base_hs_r["remote_balance"], 16)
        base_hs_c_local = int(base_hs_c["local_balance"], 16)
        base_hs_c_remote = int(base_hs_c["remote_balance"], 16)
        assert base_hs_r_local == 10 * ckb
        assert base_hs_c_remote == 10 * ckb

        hs_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": base_hs_r["channel_outpoint"],
            "fee_rate": base_hs_r["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": base_hs_r["tlc_expiry_delta"],
        }

        offline_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-02 offline amount-0 trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        offline_hash = offline_inv["invoice"]["data"]["payment_hash"]
        receiver.stop()
        self._wait_peer_absent(relay, receiver_pubkey, timeout=30)

        t_before = time.monotonic()
        offline_pay = sender.get_client().send_payment(
            {
                "invoice": offline_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert offline_pay["payment_hash"] == offline_hash
        self.wait_payment_state(sender, offline_hash, "Failed", timeout=60)
        t_after = time.monotonic()

        cooldown_cutoff = t_before + 55.0
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                sender,
                relay_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-02 offline ah_s",
            ),
            base_ah_s_local,
            base_ah_s_remote,
            label="HIST-02 offline ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                sender_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-02 offline ah_r",
            ),
            base_ah_r_local,
            base_ah_r_remote,
            label="HIST-02 offline ah_r",
        )
        relay_hs_during_stop = next(
            ch
            for ch in self._single_shot_client(
                relay, deadline=cooldown_cutoff, stage="HIST-02 offline hs_r"
            ).list_channels({"pubkey": receiver_pubkey})["channels"]
            if ch["channel_id"] == hs_id
        )
        self._assert_channel_settled_snapshot(
            relay_hs_during_stop,
            base_hs_r_local,
            base_hs_r_remote,
            require_ready=False,
            label="HIST-02 offline hs_r",
        )

        # 2. 重启 receiver（S→H），验证单跳就绪后在 [t_after+20s, t_before+55s] 内前/后段均验证 1 CKB dry_run 被拒。
        receiver.start(
            fnn_log_level=self.fnn_log_level,
            timeout=self._remaining_budget(cooldown_cutoff, "HIST-02 receiver.start"),
        )
        self._dial_peer(
            receiver, relay, deadline=cooldown_cutoff, stage="HIST-02 S->H reconnect"
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                receiver_pubkey,
                hs_id,
                deadline=cooldown_cutoff,
                stage="HIST-02 after_s hs_r",
            ),
            base_hs_r_local,
            base_hs_r_remote,
            label="HIST-02 after_s hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                receiver,
                relay_pubkey,
                hs_id,
                deadline=cooldown_cutoff,
                stage="HIST-02 after_s hs_c",
            ),
            base_hs_c_local,
            base_hs_c_remote,
            label="HIST-02 after_s hs_c",
        )
        self._wait_direct_dry_run_ready(
            relay,
            receiver_pubkey,
            one_ckb,
            deadline=cooldown_cutoff,
            stage="HIST-02 H->S direct dry_run ready",
        )
        self._wait_direct_dry_run_ready(
            sender,
            relay_pubkey,
            one_ckb,
            deadline=cooldown_cutoff,
            stage="HIST-02 A->H direct dry_run ready",
        )
        self._wait_invoice_state_bounded(
            receiver,
            offline_hash,
            "Open",
            deadline=cooldown_cutoff,
            stage="HIST-02 offline invoice Open",
        )

        cooldown_start = t_after + 20.0
        assert cooldown_start < cooldown_cutoff - 1.0, (
            f"HIST-02: failure duration left no room for 20s..55s cooldown window "
            f"(t_after - t_before={t_after - t_before:.2f}s)"
        )
        self._remaining_budget(cooldown_cutoff, "HIST-02 before early cooldown probe")
        if time.monotonic() < cooldown_start:
            time.sleep(cooldown_start - time.monotonic())

        cooldown_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-02 cooldown new_invoice"
        ).new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-02 cooldown check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-02 cooldown dry_run (~20s)",
        )

        late_cooldown_start = t_before + 50.0
        assert late_cooldown_start < cooldown_cutoff - 1.0
        self._remaining_budget(cooldown_cutoff, "HIST-02 before late cooldown probe")
        if time.monotonic() < late_cooldown_start:
            time.sleep(late_cooldown_start - time.monotonic())
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-02 cooldown dry_run (~50s)",
        )

        # 3. 待 >= t_after+62s 后预建后续发票，先证 20 CKB dry_run 可寻路，再在统一 55s 预算内实付 20 CKB 失败并清账。
        recovery_time = t_after + 62.0
        if time.monotonic() < recovery_time:
            time.sleep(recovery_time - time.monotonic())

        over_inv_1 = receiver.get_client().new_invoice(
            {
                "amount": hex(twenty_ckb),
                "currency": "Fibd",
                "description": "HIST-02 post-cooldown 20 CKB insufficiency trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        over_hash_1 = over_inv_1["invoice"]["data"]["payment_hash"]
        over_inv_2 = receiver.get_client().new_invoice(
            {
                "amount": hex(twenty_ckb),
                "currency": "Fibd",
                "description": "HIST-02 immediate 20 CKB rejection check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        over_hash_2 = over_inv_2["invoice"]["data"]["payment_hash"]
        over_inv_25 = receiver.get_client().new_invoice(
            {
                "amount": hex(twenty_five_ckb),
                "currency": "Fibd",
                "description": "HIST-02 immediate 25 CKB rejection check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        small_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-02 immediate 1 CKB success after nonzero fail",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        small_hash = small_inv["invoice"]["data"]["payment_hash"]
        relay_over_inv = relay.get_client().new_invoice(
            {
                "amount": hex(twenty_ckb),
                "currency": "Fibd",
                "description": "HIST-02 healthy upstream A->H 20 CKB check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
            }
        )
        relay_over_hash = relay_over_inv["invoice"]["data"]["payment_hash"]

        dry_20_before = sender.get_client().send_payment(
            {
                "invoice": over_inv_1["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            }
        )
        assert dry_20_before["payment_hash"] == over_hash_1

        t_nonzero_before = time.monotonic()
        wall_nonzero_before = time.time()
        nonzero_cutoff = t_nonzero_before + 55.0
        over_pay_1 = self._single_shot_client(
            sender, deadline=nonzero_cutoff, stage="HIST-02 send 20 CKB"
        ).send_payment(
            {
                "invoice": over_inv_1["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert over_pay_1["payment_hash"] == over_hash_1
        self._wait_payment_state_bounded(
            sender,
            over_hash_1,
            "Failed",
            deadline=nonzero_cutoff,
            stage="HIST-02 wait 20 CKB Failed",
        )
        self._wait_invoice_state_bounded(
            receiver,
            over_hash_1,
            "Open",
            deadline=nonzero_cutoff,
            stage="HIST-02 over_inv_1 Open",
        )

        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                sender,
                relay_pubkey,
                ah_id,
                deadline=nonzero_cutoff,
                stage="HIST-02 after 20 CKB fail ah_s",
            ),
            base_ah_s_local,
            base_ah_s_remote,
            label="HIST-02 after 20 CKB fail ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                sender_pubkey,
                ah_id,
                deadline=nonzero_cutoff,
                stage="HIST-02 after 20 CKB fail ah_r",
            ),
            base_ah_r_local,
            base_ah_r_remote,
            label="HIST-02 after 20 CKB fail ah_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                receiver_pubkey,
                hs_id,
                deadline=nonzero_cutoff,
                stage="HIST-02 after 20 CKB fail hs_r",
            ),
            base_hs_r_local,
            base_hs_r_remote,
            label="HIST-02 after 20 CKB fail hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                receiver,
                relay_pubkey,
                hs_id,
                deadline=nonzero_cutoff,
                stage="HIST-02 after 20 CKB fail hs_c",
            ),
            base_hs_c_local,
            base_hs_c_remote,
            label="HIST-02 after 20 CKB fail hs_c",
        )

        # 4. 在同一 <60s 预算内，立即验证 20/25 CKB dry_run 与 20 CKB 实付被拒、健康上游 A→H 20 CKB dry_run 仍可寻路，同时 1 CKB 单次实付立即成功且四端账平。
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": over_inv_2["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=nonzero_cutoff,
            label="HIST-02 post-nonzero-fail 20 CKB dry_run",
            wall_t0=wall_nonzero_before,
            mono_t0=t_nonzero_before,
        )
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": over_inv_25["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=nonzero_cutoff,
            label="HIST-02 post-nonzero-fail 25 CKB dry_run",
            wall_t0=wall_nonzero_before,
            mono_t0=t_nonzero_before,
        )
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": over_inv_2["invoice_address"],
                "hop_hints": [hs_hint],
            },
            deadline=nonzero_cutoff,
            label="HIST-02 post-nonzero-fail 20 CKB real send_payment",
            wall_t0=wall_nonzero_before,
            mono_t0=t_nonzero_before,
        )
        upstream_dry_20 = self._single_shot_client(
            sender,
            deadline=nonzero_cutoff,
            stage="HIST-02 upstream A->H 20 CKB dry_run",
        ).send_payment(
            {
                "invoice": relay_over_inv["invoice_address"],
                "dry_run": True,
            }
        )
        assert upstream_dry_20["payment_hash"] == relay_over_hash
        assert upstream_dry_20["status"] == "Created"
        self._remaining_budget(
            nonzero_cutoff, "HIST-02 after upstream A->H 20 CKB dry_run"
        )

        small_pay = self._single_shot_client(
            sender, deadline=nonzero_cutoff, stage="HIST-02 immediate 1 CKB send"
        ).send_payment(
            {
                "invoice": small_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert small_pay["payment_hash"] == small_hash
        self._remaining_budget(nonzero_cutoff, "HIST-02 after immediate 1 CKB send")
        self._wait_payment_state_bounded(
            sender,
            small_hash,
            "Success",
            deadline=nonzero_cutoff,
            stage="HIST-02 immediate 1 CKB Success",
        )
        self.wait_invoice_state(receiver, over_hash_2, "Open")
        self.wait_invoice_state(receiver, small_hash, "Paid")

        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id),
            base_ah_s_local - one_ckb,
            base_ah_s_remote + one_ckb,
            label="HIST-02 final ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id),
            base_ah_r_local + one_ckb,
            base_ah_r_remote - one_ckb,
            label="HIST-02 final ah_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id),
            base_hs_r_local - one_ckb,
            base_hs_r_remote + one_ckb,
            label="HIST-02 final hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id),
            base_hs_c_local + one_ckb,
            base_hs_c_remote - one_ckb,
            label="HIST-02 final hs_c",
        )

    # TEST-MAP: HIST-03
    def test_healthy_equal_weight_private_channel_preferred_after_recovery(self):
        """
        1. 建立 sender --公开(300 CKB)--> relay 及两条等权重（0 费率、相同 tlc_expiry_delta）平行私有通道 HS1/HS2（各 200 CKB）；停 receiver 后仅传 [HS1] 付 1 CKB 触发 amount=0 失败。
        2. 重启 receiver（S→H）恢复双通道就绪并做单跳正对照；在冷却期内验证仅 [HS1] 报无路径（含 ~20s 与 ~50s）、传 [HS1, HS2] 实付 1 CKB 走 HS2 且 HS1 不变。
        3. 确认三通道六端 TLC 全部清账后待 >= t_after+62s，先验证仅 [HS1] 的 dry_run 已恢复可寻路，再按 [HS1, HS2] 顺序传等权重双提示实付 1 CKB，核对仍走健康 HS2、HS1 全程不变。
        """
        # 拓扑：sender(A) --[公开 V2 300 CKB]--> relay(H=fiber2) ==[平行私有 V2 HS1/HS2 各 200 CKB, 0 费率同 expiry]==> receiver(S)
        ckb = 100_000_000
        one_ckb = 1 * ckb
        shared_expiry_delta = 14_400_000
        relay = self.fiber2

        # 1. 建立拓扑与两条等权重平行私有通道 HS1/HS2，停 receiver 后仅传 [HS1] 付 1 CKB 触发失败。
        silent_env = {"FIBER_ANNOUNCE_LISTENING_ADDR": "false"}
        sender = self.start_new_fiber(self.generate_account(10000), env=silent_env)
        receiver = self.start_new_fiber(self.generate_account(10000), env=silent_env)
        sender_pubkey = sender.get_pubkey()
        relay_pubkey = relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()

        self._dial_peer(sender, relay)
        self._dial_peer(receiver, relay)
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        sender.get_client().open_channel(
            {
                "pubkey": relay_pubkey,
                "funding_amount": hex(300 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": True,
            }
        )
        ah_id = self.wait_for_new_channel_state(
            sender.get_client(), relay_pubkey, "ChannelReady", set()
        )
        relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(200 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "tlc_expiry_delta": hex(shared_expiry_delta),
                "public": False,
            }
        )
        hs1_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", set()
        )
        relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(200 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "tlc_expiry_delta": hex(shared_expiry_delta),
                "public": False,
            }
        )
        hs2_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", {hs1_id}
        )
        assert hs1_id != hs2_id

        base_ah_s = self._wait_channel_settled_by_id(
            sender, relay_pubkey, ah_id, timeout=120
        )
        base_ah_r = self._wait_channel_settled_by_id(
            relay, sender_pubkey, ah_id, timeout=120
        )
        base_hs1_r = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs1_id, timeout=120
        )
        base_hs1_c = self._wait_channel_settled_by_id(
            receiver, relay_pubkey, hs1_id, timeout=120
        )
        base_hs2_r = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs2_id, timeout=120
        )
        base_hs2_c = self._wait_channel_settled_by_id(
            receiver, relay_pubkey, hs2_id, timeout=120
        )
        self.wait_graph_channels_sync(sender, 1)
        sender_graph = sender.get_client().graph_channels({"limit": hex(100)})[
            "channels"
        ]
        assert [ch["channel_outpoint"] for ch in sender_graph] == [
            base_ah_s["channel_outpoint"]
        ]
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        assert (
            int(base_hs1_r["tlc_fee_proportional_millionths"], 16)
            == int(base_hs2_r["tlc_fee_proportional_millionths"], 16)
            == 0
        )
        assert int(base_hs1_r["tlc_expiry_delta"], 16) == int(
            base_hs2_r["tlc_expiry_delta"], 16
        )
        hs1_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": base_hs1_r["channel_outpoint"],
            "fee_rate": base_hs1_r["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": base_hs1_r["tlc_expiry_delta"],
        }
        hs2_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": base_hs2_r["channel_outpoint"],
            "fee_rate": base_hs2_r["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": base_hs2_r["tlc_expiry_delta"],
        }

        base_ah_s_l, base_ah_s_r = int(base_ah_s["local_balance"], 16), int(
            base_ah_s["remote_balance"], 16
        )
        base_ah_r_l, base_ah_r_r = int(base_ah_r["local_balance"], 16), int(
            base_ah_r["remote_balance"], 16
        )
        base_hs1_r_l, base_hs1_r_r = int(base_hs1_r["local_balance"], 16), int(
            base_hs1_r["remote_balance"], 16
        )
        base_hs1_c_l, base_hs1_c_r = int(base_hs1_c["local_balance"], 16), int(
            base_hs1_c["remote_balance"], 16
        )
        base_hs2_r_l, base_hs2_r_r = int(base_hs2_r["local_balance"], 16), int(
            base_hs2_r["remote_balance"], 16
        )
        base_hs2_c_l, base_hs2_c_r = int(base_hs2_c["local_balance"], 16), int(
            base_hs2_c["remote_balance"], 16
        )

        offline_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-03 HS1 offline amount-0 trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        offline_hash = offline_inv["invoice"]["data"]["payment_hash"]
        receiver.stop()
        self._wait_peer_absent(relay, receiver_pubkey, timeout=30)

        t_before = time.monotonic()
        offline_pay = sender.get_client().send_payment(
            {
                "invoice": offline_inv["invoice_address"],
                "hop_hints": [hs1_hint],
            }
        )
        assert offline_pay["payment_hash"] == offline_hash
        self.wait_payment_state(sender, offline_hash, "Failed", timeout=60)
        t_after = time.monotonic()

        cooldown_cutoff = t_before + 55.0
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                sender,
                relay_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 offline ah_s",
            ),
            base_ah_s_l,
            base_ah_s_r,
            label="HIST-03 offline ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                sender_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 offline ah_r",
            ),
            base_ah_r_l,
            base_ah_r_r,
            label="HIST-03 offline ah_r",
        )
        relay_hs_during_stop = {
            ch["channel_id"]: ch
            for ch in self._single_shot_client(
                relay, deadline=cooldown_cutoff, stage="HIST-03 offline hs_r"
            ).list_channels({"pubkey": receiver_pubkey})["channels"]
        }
        self._assert_channel_settled_snapshot(
            relay_hs_during_stop[hs1_id],
            base_hs1_r_l,
            base_hs1_r_r,
            require_ready=False,
            label="HIST-03 offline hs1_r",
        )
        self._assert_channel_settled_snapshot(
            relay_hs_during_stop[hs2_id],
            base_hs2_r_l,
            base_hs2_r_r,
            require_ready=False,
            label="HIST-03 offline hs2_r",
        )

        # 2. 重启 receiver（S→H），冷却期内验证仅 [HS1] 报无路径、传 [HS1, HS2] 实付 1 CKB 走 HS2。
        receiver.start(
            fnn_log_level=self.fnn_log_level,
            timeout=self._remaining_budget(cooldown_cutoff, "HIST-03 receiver.start"),
        )
        self._dial_peer(
            receiver, relay, deadline=cooldown_cutoff, stage="HIST-03 S->H reconnect"
        )
        for ch_id, r_exp, c_exp, tag in (
            (hs1_id, (base_hs1_r_l, base_hs1_r_r), (base_hs1_c_l, base_hs1_c_r), "HS1"),
            (hs2_id, (base_hs2_r_l, base_hs2_r_r), (base_hs2_c_l, base_hs2_c_r), "HS2"),
        ):
            self._assert_channel_settled_snapshot(
                self._wait_channel_settled_by_id(
                    relay,
                    receiver_pubkey,
                    ch_id,
                    deadline=cooldown_cutoff,
                    stage=f"HIST-03 after_s {tag}_r",
                ),
                r_exp[0],
                r_exp[1],
                label=f"HIST-03 after_s {tag}_r",
            )
            self._assert_channel_settled_snapshot(
                self._wait_channel_settled_by_id(
                    receiver,
                    relay_pubkey,
                    ch_id,
                    deadline=cooldown_cutoff,
                    stage=f"HIST-03 after_s {tag}_c",
                ),
                c_exp[0],
                c_exp[1],
                label=f"HIST-03 after_s {tag}_c",
            )
        self._wait_direct_dry_run_ready(
            relay,
            receiver_pubkey,
            one_ckb,
            deadline=cooldown_cutoff,
            stage="HIST-03 H->S direct dry_run ready",
        )
        self._wait_direct_dry_run_ready(
            sender,
            relay_pubkey,
            one_ckb,
            deadline=cooldown_cutoff,
            stage="HIST-03 A->H direct dry_run ready",
        )
        self._wait_invoice_state_bounded(
            receiver,
            offline_hash,
            "Open",
            deadline=cooldown_cutoff,
            stage="HIST-03 offline invoice Open",
        )

        cooldown_start = t_after + 20.0
        assert cooldown_start < cooldown_cutoff - 1.0
        self._remaining_budget(cooldown_cutoff, "HIST-03 before cooldown checks")
        if time.monotonic() < cooldown_start:
            time.sleep(cooldown_start - time.monotonic())

        cd_hs1_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-03 cd hs1 new_invoice"
        ).new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-03 cooldown HS1 only check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cd_hs1_inv["invoice_address"],
                "hop_hints": [hs1_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-03 cooldown HS1-only dry_run (~20s)",
        )

        cd_dual_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-03 cd dual new_invoice"
        ).new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-03 cooldown dual hint routes via HS2",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        cd_dual_hash = cd_dual_inv["invoice"]["data"]["payment_hash"]
        cd_dual_pay = self._single_shot_client(
            sender, deadline=cooldown_cutoff, stage="HIST-03 cd dual send_payment"
        ).send_payment(
            {
                "invoice": cd_dual_inv["invoice_address"],
                "hop_hints": [hs1_hint, hs2_hint],
            }
        )
        assert cd_dual_pay["payment_hash"] == cd_dual_hash
        self.wait_payment_state(
            sender,
            cd_dual_hash,
            "Success",
            timeout=int(
                max(
                    1,
                    self._remaining_budget(
                        cooldown_cutoff, "HIST-03 cd dual payment wait"
                    ),
                )
            ),
        )
        self._wait_invoice_state_bounded(
            receiver,
            cd_dual_hash,
            "Paid",
            deadline=cooldown_cutoff,
            stage="HIST-03 cd dual invoice Paid",
        )

        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                sender,
                relay_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 after cd dual ah_s",
            ),
            base_ah_s_l - one_ckb,
            base_ah_s_r + one_ckb,
            label="HIST-03 after cd dual ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                sender_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 after cd dual ah_r",
            ),
            base_ah_r_l + one_ckb,
            base_ah_r_r - one_ckb,
            label="HIST-03 after cd dual ah_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                receiver_pubkey,
                hs1_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 after cd dual hs1_r",
            ),
            base_hs1_r_l,
            base_hs1_r_r,
            label="HIST-03 after cd dual hs1_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                receiver,
                relay_pubkey,
                hs1_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 after cd dual hs1_c",
            ),
            base_hs1_c_l,
            base_hs1_c_r,
            label="HIST-03 after cd dual hs1_c",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                receiver_pubkey,
                hs2_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 after cd dual hs2_r",
            ),
            base_hs2_r_l - one_ckb,
            base_hs2_r_r + one_ckb,
            label="HIST-03 after cd dual hs2_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                receiver,
                relay_pubkey,
                hs2_id,
                deadline=cooldown_cutoff,
                stage="HIST-03 after cd dual hs2_c",
            ),
            base_hs2_c_l + one_ckb,
            base_hs2_c_r - one_ckb,
            label="HIST-03 after cd dual hs2_c",
        )

        late_cooldown_start = t_before + 50.0
        assert late_cooldown_start < cooldown_cutoff - 1.0
        self._remaining_budget(cooldown_cutoff, "HIST-03 before late cooldown probe")
        if time.monotonic() < late_cooldown_start:
            time.sleep(late_cooldown_start - time.monotonic())
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cd_hs1_inv["invoice_address"],
                "hop_hints": [hs1_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-03 cooldown HS1-only dry_run (~50s)",
        )

        # 3. 确认双通道已清账，待 >= t_after+62s 后先证仅 [HS1] dry_run 恢复，再按 [HS1, HS2] 顺序实付仍走 HS2。
        recovery_time = t_after + 62.0
        if time.monotonic() < recovery_time:
            time.sleep(recovery_time - time.monotonic())

        rec_hs1_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-03 post-cooldown HS1 recovered dry_run",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        rec_hs1_dry = sender.get_client().send_payment(
            {
                "invoice": rec_hs1_inv["invoice_address"],
                "hop_hints": [hs1_hint],
                "dry_run": True,
            }
        )
        assert (
            rec_hs1_dry["payment_hash"]
            == rec_hs1_inv["invoice"]["data"]["payment_hash"]
        )

        rec_dual_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(one_ckb),
                "currency": "Fibd",
                "description": "HIST-03 post-cooldown dual hint still prefers HS2",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        rec_dual_hash = rec_dual_inv["invoice"]["data"]["payment_hash"]
        rec_dual_pay = sender.get_client().send_payment(
            {
                "invoice": rec_dual_inv["invoice_address"],
                "hop_hints": [hs1_hint, hs2_hint],
            }
        )
        assert rec_dual_pay["payment_hash"] == rec_dual_hash
        self.wait_payment_state(sender, rec_dual_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, rec_dual_hash, "Paid")

        two_ckb = 2 * one_ckb
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id),
            base_ah_s_l - two_ckb,
            base_ah_s_r + two_ckb,
            label="HIST-03 final ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id),
            base_ah_r_l + two_ckb,
            base_ah_r_r - two_ckb,
            label="HIST-03 final ah_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, receiver_pubkey, hs1_id),
            base_hs1_r_l,
            base_hs1_r_r,
            label="HIST-03 final hs1_r (unchanged)",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(receiver, relay_pubkey, hs1_id),
            base_hs1_c_l,
            base_hs1_c_r,
            label="HIST-03 final hs1_c (unchanged)",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, receiver_pubkey, hs2_id),
            base_hs2_r_l - two_ckb,
            base_hs2_r_r + two_ckb,
            label="HIST-03 final hs2_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(receiver, relay_pubkey, hs2_id),
            base_hs2_c_l + two_ckb,
            base_hs2_c_r - two_ckb,
            label="HIST-03 final hs2_c",
        )

    # TEST-MAP: HIST-04
    def test_high_decimal_xudt_amount_zero_failure_recovers_after_cooldown(self):
        """
        1. 同发行者给 sender 与 relay 铸足同一 type_script 的 XUDT 并备足 CKB 预留，直调 open_channel 建公开 A-H(10^19) 与私有 H-S(10^19) 零费率通道并核对实际通道 UDT 余额，预热付 10^18 XUDT。
        2. 停 receiver 后付 10^18 XUDT 触发 amount=0 失败，确认失败终态且在线端 XUDT 余额不变。
        3. 重启 receiver（S→H），确认单跳 XUDT 可路由且账本不变，在冷却期 [t_after+20s, t_before+55s] 内（含 ~20s 与 ~50s）验证 10^18 XUDT dry_run 报 no path found。
        4. 待 >= t_after+62s 后，在小额实付清零前先对 10^18 与 2*10^18 执行 dry_run 验证高小数位大数值直接恢复，再实付 10^17 小额探测成功后立即单次实付 2*10^18，核对四端 XUDT 精确转移 2.1*10^18 且两张新发票 Paid。
        """
        # 拓扑：sender(A) --[公开 XUDT 10^19]--> relay(H=fiber2) --[私有 XUDT 10^19]--> receiver(S)
        udt_channel_funding = 10**19
        udt_mint_amount = 2 * 10**19
        udt_one = 10**18
        udt_small = 10**17
        udt_large = 2 * 10**18
        relay = self.fiber2
        issuer_privkey = self.fiber1.account_private
        udt_script = self.get_account_udt_script(issuer_privkey)

        # 1. 铸造同一 type_script 的 XUDT 给 A、H 并直调 open_channel 建零费率 XUDT 通道，预热付 10^18。
        silent_env = {"FIBER_ANNOUNCE_LISTENING_ADDR": "false"}
        sender = self.start_new_fiber(
            self.generate_account(10000, issuer_privkey, udt_mint_amount),
            env=silent_env,
        )
        self.faucet(relay.account_private, 0, issuer_privkey, udt_mint_amount)
        receiver = self.start_new_fiber(self.generate_account(10000), env=silent_env)
        sender_pubkey = sender.get_pubkey()
        relay_pubkey = relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()

        self._dial_peer(sender, relay)
        self._dial_peer(receiver, relay)
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        sender.get_client().open_channel(
            {
                "pubkey": relay_pubkey,
                "funding_amount": hex(udt_channel_funding),
                "funding_udt_type_script": udt_script,
                "tlc_fee_proportional_millionths": hex(0),
                "public": True,
            }
        )
        ah_id = self.wait_for_new_channel_state(
            sender.get_client(), relay_pubkey, "ChannelReady", set()
        )
        relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(udt_channel_funding),
                "funding_udt_type_script": udt_script,
                "tlc_fee_proportional_millionths": hex(0),
                "public": False,
            }
        )
        hs_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", set()
        )

        init_ah_s = self._wait_channel_settled_by_id(
            sender, relay_pubkey, ah_id, timeout=120
        )
        init_ah_r = self._wait_channel_settled_by_id(
            relay, sender_pubkey, ah_id, timeout=120
        )
        init_hs_r = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs_id, timeout=120
        )
        init_hs_c = self._wait_channel_settled_by_id(
            receiver, relay_pubkey, hs_id, timeout=120
        )
        assert init_ah_s["channel_outpoint"] == init_ah_r["channel_outpoint"]
        assert init_hs_r["channel_outpoint"] == init_hs_c["channel_outpoint"]
        self._assert_channel_settled_snapshot(
            init_ah_s, udt_channel_funding, 0, label="HIST-04 init ah_s"
        )
        self._assert_channel_settled_snapshot(
            init_ah_r, 0, udt_channel_funding, label="HIST-04 init ah_r"
        )
        self._assert_channel_settled_snapshot(
            init_hs_r, udt_channel_funding, 0, label="HIST-04 init hs_r"
        )
        self._assert_channel_settled_snapshot(
            init_hs_c, 0, udt_channel_funding, label="HIST-04 init hs_c"
        )
        self.wait_graph_channels_sync(sender, 1)
        sender_graph = sender.get_client().graph_channels({"limit": hex(100)})[
            "channels"
        ]
        assert [ch["channel_outpoint"] for ch in sender_graph] == [
            init_ah_s["channel_outpoint"]
        ]
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        hs_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": init_hs_r["channel_outpoint"],
            "fee_rate": init_hs_r["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": init_hs_r["tlc_expiry_delta"],
        }

        warmup_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(udt_one),
                "currency": "Fibd",
                "description": "HIST-04 XUDT warmup",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        warmup_hash = warmup_inv["invoice"]["data"]["payment_hash"]
        warmup_pay = sender.get_client().send_payment(
            {
                "invoice": warmup_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert warmup_pay["payment_hash"] == warmup_hash
        self.wait_payment_state(sender, warmup_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, warmup_hash, "Paid")

        base_ah_s = self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id)
        base_ah_r = self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id)
        base_hs_r = self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id)
        base_hs_c = self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id)
        self._assert_channel_settled_snapshot(
            base_ah_s,
            udt_channel_funding - udt_one,
            udt_one,
            label="HIST-04 post-warmup ah_s",
        )
        self._assert_channel_settled_snapshot(
            base_ah_r,
            udt_one,
            udt_channel_funding - udt_one,
            label="HIST-04 post-warmup ah_r",
        )
        self._assert_channel_settled_snapshot(
            base_hs_r,
            udt_channel_funding - udt_one,
            udt_one,
            label="HIST-04 post-warmup hs_r",
        )
        self._assert_channel_settled_snapshot(
            base_hs_c,
            udt_one,
            udt_channel_funding - udt_one,
            label="HIST-04 post-warmup hs_c",
        )
        base_ah_s_l, base_ah_s_r = udt_channel_funding - udt_one, udt_one
        base_ah_r_l, base_ah_r_r = udt_one, udt_channel_funding - udt_one
        base_hs_r_l, base_hs_r_r = udt_channel_funding - udt_one, udt_one
        base_hs_c_l, base_hs_c_r = udt_one, udt_channel_funding - udt_one

        # 2. 停 receiver 后付 10^18 XUDT 触发 amount=0 失败并核对在线端无结算。
        offline_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(udt_one),
                "currency": "Fibd",
                "description": "HIST-04 XUDT offline trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        offline_hash = offline_inv["invoice"]["data"]["payment_hash"]
        receiver.stop()
        self._wait_peer_absent(relay, receiver_pubkey, timeout=30)

        t_before = time.monotonic()
        offline_pay = sender.get_client().send_payment(
            {
                "invoice": offline_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert offline_pay["payment_hash"] == offline_hash
        self.wait_payment_state(sender, offline_hash, "Failed", timeout=60)
        t_after = time.monotonic()

        cooldown_cutoff = t_before + 55.0
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                sender,
                relay_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-04 offline ah_s",
            ),
            base_ah_s_l,
            base_ah_s_r,
            label="HIST-04 offline ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                sender_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-04 offline ah_r",
            ),
            base_ah_r_l,
            base_ah_r_r,
            label="HIST-04 offline ah_r",
        )
        relay_hs_during_stop = next(
            ch
            for ch in self._single_shot_client(
                relay, deadline=cooldown_cutoff, stage="HIST-04 offline hs_r"
            ).list_channels({"pubkey": receiver_pubkey})["channels"]
            if ch["channel_id"] == hs_id
        )
        self._assert_channel_settled_snapshot(
            relay_hs_during_stop,
            base_hs_r_l,
            base_hs_r_r,
            require_ready=False,
            label="HIST-04 offline hs_r",
        )

        # 3. 重启 receiver（S→H），单跳 XUDT 正对照后在 [t_after+20s, t_before+55s] 内验证 10^18 dry_run 被拒。
        receiver.start(
            fnn_log_level=self.fnn_log_level,
            timeout=self._remaining_budget(cooldown_cutoff, "HIST-04 receiver.start"),
        )
        self._dial_peer(
            receiver, relay, deadline=cooldown_cutoff, stage="HIST-04 S->H reconnect"
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                receiver_pubkey,
                hs_id,
                deadline=cooldown_cutoff,
                stage="HIST-04 after_s hs_r",
            ),
            base_hs_r_l,
            base_hs_r_r,
            label="HIST-04 after_s hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                receiver,
                relay_pubkey,
                hs_id,
                deadline=cooldown_cutoff,
                stage="HIST-04 after_s hs_c",
            ),
            base_hs_c_l,
            base_hs_c_r,
            label="HIST-04 after_s hs_c",
        )
        self._wait_direct_dry_run_ready(
            relay,
            receiver_pubkey,
            udt_one,
            deadline=cooldown_cutoff,
            stage="HIST-04 H->S XUDT direct dry_run ready",
            udt_type_script=udt_script,
        )
        self._wait_direct_dry_run_ready(
            sender,
            relay_pubkey,
            udt_one,
            deadline=cooldown_cutoff,
            stage="HIST-04 A->H XUDT direct dry_run ready",
            udt_type_script=udt_script,
        )
        self._wait_invoice_state_bounded(
            receiver,
            offline_hash,
            "Open",
            deadline=cooldown_cutoff,
            stage="HIST-04 offline invoice Open",
        )

        cooldown_start = t_after + 20.0
        assert cooldown_start < cooldown_cutoff - 1.0
        self._remaining_budget(cooldown_cutoff, "HIST-04 before cooldown probes")
        if time.monotonic() < cooldown_start:
            time.sleep(cooldown_start - time.monotonic())

        cooldown_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-04 cooldown new_invoice"
        ).new_invoice(
            {
                "amount": hex(udt_one),
                "currency": "Fibd",
                "description": "HIST-04 cooldown 10^18 XUDT check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-04 cooldown 10^18 dry_run (~20s)",
        )

        late_cooldown_start = t_before + 50.0
        assert late_cooldown_start < cooldown_cutoff - 1.0
        self._remaining_budget(cooldown_cutoff, "HIST-04 before late cooldown probe")
        if time.monotonic() < late_cooldown_start:
            time.sleep(late_cooldown_start - time.monotonic())
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-04 cooldown 10^18 dry_run (~50s)",
        )

        # 4. 待 >= t_after+62s 后，先对 10^18 与 2*10^18 执行 dry_run，再实付 10^17 后立即单次实付 2*10^18。
        recovery_time = t_after + 62.0
        if time.monotonic() < recovery_time:
            time.sleep(recovery_time - time.monotonic())

        dry_one_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(udt_one),
                "currency": "Fibd",
                "description": "HIST-04 post-cooldown 10^18 dry_run",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        small_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(udt_small),
                "currency": "Fibd",
                "description": "HIST-04 post-cooldown 10^17 probe",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        large_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(udt_large),
                "currency": "Fibd",
                "description": "HIST-04 post-cooldown 2*10^18 large payment",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "udt_type_script": udt_script,
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        small_hash = small_inv["invoice"]["data"]["payment_hash"]
        large_hash = large_inv["invoice"]["data"]["payment_hash"]

        dry_one = sender.get_client().send_payment(
            {
                "invoice": dry_one_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            }
        )
        assert dry_one["payment_hash"] == dry_one_inv["invoice"]["data"]["payment_hash"]
        dry_large = sender.get_client().send_payment(
            {
                "invoice": large_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            }
        )
        assert dry_large["payment_hash"] == large_hash

        small_pay = sender.get_client().send_payment(
            {
                "invoice": small_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert small_pay["payment_hash"] == small_hash
        self.wait_payment_state(sender, small_hash, "Success", timeout=120)

        large_pay = FiberRPCClient(
            sender.get_client().url, try_count=1, timeout=30
        ).send_payment(
            {
                "invoice": large_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert large_pay["payment_hash"] == large_hash
        self.wait_payment_state(sender, large_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, small_hash, "Paid")
        self.wait_invoice_state(receiver, large_hash, "Paid")

        total_udt = udt_small + udt_large
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id),
            base_ah_s_l - total_udt,
            base_ah_s_r + total_udt,
            label="HIST-04 final ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id),
            base_ah_r_l + total_udt,
            base_ah_r_r - total_udt,
            label="HIST-04 final ah_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id),
            base_hs_r_l - total_udt,
            base_hs_r_r + total_udt,
            label="HIST-04 final hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id),
            base_hs_c_l + total_udt,
            base_hs_c_r - total_udt,
            label="HIST-04 final hs_c",
        )

    # TEST-MAP: HIST-05
    def test_v0101_persisted_amount_zero_history_upgrade_preserves_and_recovers(self):
        """
        1. 建立 A(精确 v0.10.1) --公开 V2(300 CKB)--> H(CURRENT_DEV) 及两条平行私有 V2 通道 HS_old/HS_fresh(各 200 CKB，0 费率同 expiry，A/S 静默且 A→H、S→H 建连)，分别单通道预热 0.01 CKB 并核对六端账本。
        2. 停 S 触发 HS_old 失败并重启 S；待 >= t0_after+65s 时在 v0.10.1 上验证 HS_old 的 dry_run 与实付 0.01 CKB 仍报 no path found（复现 #1881）。
        3. 再停 S 触发 HS_fresh 失败，立即停 A 并经 migrate_stopped_store 原目录迁移启动至 CURRENT_DEV，重连 A→H 与 S→H，核对 A 的 pubkey、版本升级及三通道原 ID/outpoint/六端余额不变。
        4. 在统一冷却窗口 [t1_after+20s, t1_before+55s] 内先验证 HS_old 的 0.01/5 CKB dry_run 通过，再验证 HS_fresh 的 0.01 CKB dry_run 仍报 no path found（证较新旧记录保留）；随后 HS_old 连续实付 0.01 CKB 与 5 CKB。
        5. 待 >= t1_after+62s 后验证 HS_fresh 也恢复 dry_run 与 0.01 CKB 实付成功，三通道六端清账且余额精确守恒。
        """
        # 拓扑：sender(A=v0.10.1→CURRENT_DEV) --[公开 V2 300 CKB]--> relay(H=fiber2) ==[私有 V2 HS_old/HS_fresh 各 200 CKB]==> receiver(S=CURRENT_DEV)
        ckb = 100_000_000
        small_amount = ckb // 100  # 0.01 CKB
        large_amount = 5 * ckb  # 5 CKB
        shared_expiry_delta = 14_400_000
        relay = self.fiber2

        # 1. 启动 v0.10.1 付款方 A 与 CURRENT_DEV 收款方 S，建 A-H 及平行私有通道 HS_old/HS_fresh 并单通道预热。
        silent_env = {"FIBER_ANNOUNCE_LISTENING_ADDR": "false"}
        sender = self.start_new_fiber(
            self.generate_account(10000),
            fiber_version=FiberConfigPath.V0101_DEV,
            env=silent_env,
        )
        receiver = self.start_new_fiber(
            self.generate_account(10000),
            fiber_version=FiberConfigPath.CURRENT_DEV,
            env=silent_env,
        )
        sender_info_v0101 = sender.get_client().node_info()
        assert (
            _parse_semver(sender_info_v0101["version"]) == V0101_VERSION
        ), sender_info_v0101
        sender_pubkey = sender_info_v0101["pubkey"]
        relay_pubkey = relay.get_pubkey()
        receiver_pubkey = receiver.get_pubkey()

        self._dial_peer(sender, relay)
        self._dial_peer(receiver, relay)
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        sender.get_client().open_channel(
            {
                "pubkey": relay_pubkey,
                "funding_amount": hex(300 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": True,
            }
        )
        ah_id = self.wait_for_new_channel_state(
            sender.get_client(), relay_pubkey, "ChannelReady", set()
        )
        relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(200 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "tlc_expiry_delta": hex(shared_expiry_delta),
                "public": False,
            }
        )
        hs_old_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", set()
        )
        relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(200 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "tlc_expiry_delta": hex(shared_expiry_delta),
                "public": False,
            }
        )
        hs_fresh_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", {hs_old_id}
        )
        assert hs_old_id != hs_fresh_id

        init_ah_s = self._wait_channel_settled_by_id(
            sender, relay_pubkey, ah_id, timeout=120
        )
        init_ah_r = self._wait_channel_settled_by_id(
            relay, sender_pubkey, ah_id, timeout=120
        )
        init_hs_old_r = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs_old_id, timeout=120
        )
        init_hs_old_c = self._wait_channel_settled_by_id(
            receiver, relay_pubkey, hs_old_id, timeout=120
        )
        init_hs_fresh_r = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs_fresh_id, timeout=120
        )
        init_hs_fresh_c = self._wait_channel_settled_by_id(
            receiver, relay_pubkey, hs_fresh_id, timeout=120
        )
        self.wait_graph_channels_sync(sender, 1)
        ah_outpoint = init_ah_s["channel_outpoint"]
        hs_old_outpoint = init_hs_old_r["channel_outpoint"]
        hs_fresh_outpoint = init_hs_fresh_r["channel_outpoint"]
        assert ah_outpoint == init_ah_r["channel_outpoint"]
        assert hs_old_outpoint == init_hs_old_c["channel_outpoint"]
        assert hs_fresh_outpoint == init_hs_fresh_c["channel_outpoint"]
        assert [
            ch["channel_outpoint"]
            for ch in sender.get_client().graph_channels({"limit": hex(100)})[
                "channels"
            ]
        ] == [ah_outpoint]
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        init_base = {
            "ah_s": (
                int(init_ah_s["local_balance"], 16),
                int(init_ah_s["remote_balance"], 16),
            ),
            "ah_r": (
                int(init_ah_r["local_balance"], 16),
                int(init_ah_r["remote_balance"], 16),
            ),
            "old_r": (
                int(init_hs_old_r["local_balance"], 16),
                int(init_hs_old_r["remote_balance"], 16),
            ),
            "old_c": (
                int(init_hs_old_c["local_balance"], 16),
                int(init_hs_old_c["remote_balance"], 16),
            ),
            "fresh_r": (
                int(init_hs_fresh_r["local_balance"], 16),
                int(init_hs_fresh_r["remote_balance"], 16),
            ),
            "fresh_c": (
                int(init_hs_fresh_c["local_balance"], 16),
                int(init_hs_fresh_c["remote_balance"], 16),
            ),
        }
        assert init_base["ah_s"] == (300 * ckb, 0)
        assert init_base["ah_r"] == (0, 300 * ckb)
        assert init_base["old_r"] == (200 * ckb, 0)
        assert init_base["old_c"] == (0, 200 * ckb)
        assert init_base["fresh_r"] == (200 * ckb, 0)
        assert init_base["fresh_c"] == (0, 200 * ckb)

        def assert_six_from(ref, delta_old, delta_fresh, *, deadline=None, stage=""):
            delta_total = delta_old + delta_fresh
            checks = (
                (
                    sender,
                    relay_pubkey,
                    ah_id,
                    ah_outpoint,
                    (ref["ah_s"][0] - delta_total, ref["ah_s"][1] + delta_total),
                    "ah_s",
                ),
                (
                    relay,
                    sender_pubkey,
                    ah_id,
                    ah_outpoint,
                    (ref["ah_r"][0] + delta_total, ref["ah_r"][1] - delta_total),
                    "ah_r",
                ),
                (
                    relay,
                    receiver_pubkey,
                    hs_old_id,
                    hs_old_outpoint,
                    (ref["old_r"][0] - delta_old, ref["old_r"][1] + delta_old),
                    "old_r",
                ),
                (
                    receiver,
                    relay_pubkey,
                    hs_old_id,
                    hs_old_outpoint,
                    (ref["old_c"][0] + delta_old, ref["old_c"][1] - delta_old),
                    "old_c",
                ),
                (
                    relay,
                    receiver_pubkey,
                    hs_fresh_id,
                    hs_fresh_outpoint,
                    (
                        ref["fresh_r"][0] - delta_fresh,
                        ref["fresh_r"][1] + delta_fresh,
                    ),
                    "fresh_r",
                ),
                (
                    receiver,
                    relay_pubkey,
                    hs_fresh_id,
                    hs_fresh_outpoint,
                    (
                        ref["fresh_c"][0] + delta_fresh,
                        ref["fresh_c"][1] - delta_fresh,
                    ),
                    "fresh_c",
                ),
            )
            for node, peer_pk, ch_id, expected_outpoint, (exp_l, exp_r), name in checks:
                ch = self._wait_channel_settled_by_id(
                    node, peer_pk, ch_id, deadline=deadline, stage=f"{stage}:{name}"
                )
                assert ch["channel_outpoint"] == expected_outpoint, (stage, name, ch)
                self._assert_channel_settled_snapshot(
                    ch, exp_l, exp_r, label=f"{stage}:{name}"
                )

        hs_old_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": hs_old_outpoint,
            "fee_rate": init_hs_old_r["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": init_hs_old_r["tlc_expiry_delta"],
        }
        hs_fresh_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": hs_fresh_outpoint,
            "fee_rate": init_hs_fresh_r["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": init_hs_fresh_r["tlc_expiry_delta"],
        }

        for label, hint, exp_old, exp_fresh in (
            ("HS_old", hs_old_hint, small_amount, 0),
            ("HS_fresh", hs_fresh_hint, small_amount, small_amount),
        ):
            wu_inv = receiver.get_client().new_invoice(
                {
                    "amount": hex(small_amount),
                    "currency": "Fibd",
                    "description": f"HIST-05 warmup {label}",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                    "allow_mpp": False,
                    "allow_trampoline_routing": True,
                }
            )
            wu_hash = wu_inv["invoice"]["data"]["payment_hash"]
            wu_pay = sender.get_client().send_payment(
                {
                    "invoice": wu_inv["invoice_address"],
                    "hop_hints": [hint],
                }
            )
            assert wu_pay["payment_hash"] == wu_hash
            self.wait_payment_state(sender, wu_hash, "Success", timeout=120)
            self.wait_invoice_state(receiver, wu_hash, "Paid")
            assert_six_from(
                init_base,
                exp_old,
                exp_fresh,
                stage=f"HIST-05 after warmup {label}",
            )

        base = {
            "ah_s": (
                init_base["ah_s"][0] - 2 * small_amount,
                init_base["ah_s"][1] + 2 * small_amount,
            ),
            "ah_r": (
                init_base["ah_r"][0] + 2 * small_amount,
                init_base["ah_r"][1] - 2 * small_amount,
            ),
            "old_r": (
                init_base["old_r"][0] - small_amount,
                init_base["old_r"][1] + small_amount,
            ),
            "old_c": (
                init_base["old_c"][0] + small_amount,
                init_base["old_c"][1] - small_amount,
            ),
            "fresh_r": (
                init_base["fresh_r"][0] - small_amount,
                init_base["fresh_r"][1] + small_amount,
            ),
            "fresh_c": (
                init_base["fresh_c"][0] + small_amount,
                init_base["fresh_c"][1] - small_amount,
            ),
        }

        def assert_six_endpoints(delta_old, delta_fresh, *, deadline=None, stage=""):
            assert_six_from(
                base, delta_old, delta_fresh, deadline=deadline, stage=stage
            )

        # 2. 停 S 触发 HS_old 失败并重启 S，待 >= t0_after+65s 在 v0.10.1 上复现 #1881 阻塞。
        old_offline_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-05 HS_old offline trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        old_offline_hash = old_offline_inv["invoice"]["data"]["payment_hash"]
        receiver.stop()
        self._wait_peer_absent(relay, receiver_pubkey, timeout=30)

        old_offline_pay = sender.get_client().send_payment(
            {
                "invoice": old_offline_inv["invoice_address"],
                "hop_hints": [hs_old_hint],
            }
        )
        assert old_offline_pay["payment_hash"] == old_offline_hash
        self.wait_payment_state(sender, old_offline_hash, "Failed", timeout=60)
        t0_after = time.monotonic()

        receiver.start(fnn_log_level=self.fnn_log_level, timeout=60)
        self._dial_peer(receiver, relay, timeout=30, stage="HIST-05 S->H reconnect 1")
        assert_six_endpoints(0, 0, stage="HIST-05 after HS_old fail")
        self.wait_invoice_state(receiver, old_offline_hash, "Open")
        self._wait_direct_dry_run_ready(
            relay,
            receiver_pubkey,
            small_amount,
            deadline=time.monotonic() + 30.0,
            stage="HIST-05 H->S ready 1",
        )

        old_control_time = t0_after + 65.0
        if time.monotonic() < old_control_time:
            time.sleep(old_control_time - time.monotonic())

        v0101_control_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-05 v0.10.1 65s blocked control",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        v0101_control_hash = v0101_control_inv["invoice"]["data"]["payment_hash"]
        v0101_deadline = time.monotonic() + 30.0
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": v0101_control_inv["invoice_address"],
                "hop_hints": [hs_old_hint],
                "dry_run": True,
            },
            deadline=v0101_deadline,
            label="HIST-05 v0.10.1 >=65s HS_old dry_run",
        )
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": v0101_control_inv["invoice_address"],
                "hop_hints": [hs_old_hint],
            },
            deadline=v0101_deadline,
            label="HIST-05 v0.10.1 >=65s HS_old send_payment",
        )
        self.wait_invoice_state(receiver, v0101_control_hash, "Open")
        assert_six_endpoints(0, 0, stage="HIST-05 after v0.10.1 control")

        # 3. 再停 S 触发 HS_fresh 失败，立即停 A 并原地迁移至 CURRENT_DEV，重连并核对节点身份与原通道不变。
        fresh_offline_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-05 HS_fresh offline trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        fresh_offline_hash = fresh_offline_inv["invoice"]["data"]["payment_hash"]
        receiver.stop()
        self._wait_peer_absent(relay, receiver_pubkey, timeout=30)

        t1_before = time.monotonic()
        fresh_offline_pay = sender.get_client().send_payment(
            {
                "invoice": fresh_offline_inv["invoice_address"],
                "hop_hints": [hs_fresh_hint],
            }
        )
        assert fresh_offline_pay["payment_hash"] == fresh_offline_hash
        self.wait_payment_state(sender, fresh_offline_hash, "Failed", timeout=60)
        t1_after = time.monotonic()

        cooldown_cutoff = t1_before + 55.0
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                sender,
                relay_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-05 fresh fail ah_s",
            ),
            base["ah_s"][0],
            base["ah_s"][1],
            label="HIST-05 fresh fail ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                sender_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-05 fresh fail ah_r",
            ),
            base["ah_r"][0],
            base["ah_r"][1],
            label="HIST-05 fresh fail ah_r",
        )
        relay_hs_fresh_stop = {
            ch["channel_id"]: ch
            for ch in self._single_shot_client(
                relay, deadline=cooldown_cutoff, stage="HIST-05 fresh fail hs_r"
            ).list_channels({"pubkey": receiver_pubkey})["channels"]
        }
        self._assert_channel_settled_snapshot(
            relay_hs_fresh_stop[hs_old_id],
            base["old_r"][0],
            base["old_r"][1],
            require_ready=False,
            label="HIST-05 fresh fail old_r",
        )
        self._assert_channel_settled_snapshot(
            relay_hs_fresh_stop[hs_fresh_id],
            base["fresh_r"][0],
            base["fresh_r"][1],
            require_ready=False,
            label="HIST-05 fresh fail fresh_r",
        )

        sender.stop()
        self._remaining_budget(cooldown_cutoff, "HIST-05 after sender.stop")
        self._wait_peer_absent(
            relay,
            sender_pubkey,
            deadline=cooldown_cutoff,
            stage="HIST-05 sender absent before migrate",
        )
        migrate_stopped_store(
            sender,
            FiberConfigPath.CURRENT_DEV,
            timeout=self._remaining_budget(
                cooldown_cutoff, "HIST-05 before migrate_stopped_store"
            ),
        )
        self._remaining_budget(cooldown_cutoff, "HIST-05 after migrate_stopped_store")

        upgraded_info = self._single_shot_client(
            sender, deadline=cooldown_cutoff, stage="HIST-05 upgraded node_info"
        ).node_info()
        assert upgraded_info["pubkey"] == sender_pubkey
        assert (
            _parse_semver(upgraded_info["version"]) >= V0110_RC3_VERSION
        ), upgraded_info

        self._dial_peer(
            sender, relay, deadline=cooldown_cutoff, stage="HIST-05 upgraded A->H dial"
        )
        receiver.start(
            fnn_log_level=self.fnn_log_level,
            timeout=self._remaining_budget(cooldown_cutoff, "HIST-05 receiver.start 2"),
        )
        self._dial_peer(
            receiver, relay, deadline=cooldown_cutoff, stage="HIST-05 S->H reconnect 2"
        )
        assert_six_endpoints(
            0, 0, deadline=cooldown_cutoff, stage="HIST-05 post-upgrade identity"
        )
        self._wait_invoice_state_bounded(
            receiver,
            fresh_offline_hash,
            "Open",
            deadline=cooldown_cutoff,
            stage="HIST-05 fresh offline invoice Open",
        )
        self._wait_direct_dry_run_ready(
            relay,
            receiver_pubkey,
            small_amount,
            deadline=cooldown_cutoff,
            stage="HIST-05 H->S ready 2",
        )
        self._wait_direct_dry_run_ready(
            sender,
            relay_pubkey,
            small_amount,
            deadline=cooldown_cutoff,
            stage="HIST-05 A->H ready post-upgrade",
        )
        self._assert_no_announced_addrs(
            relay,
            [sender_pubkey, receiver_pubkey],
            deadline=cooldown_cutoff,
            stage="HIST-05 post-upgrade announced_addrs",
        )

        # 4. 在统一冷却窗口 [t1_after+20s, t1_before+55s] 内先证 HS_old 0.01/5 CKB dry_run 通过、再证 HS_fresh 仍被拒，随后 HS_old 连续实付 0.01 与 5 CKB。
        cooldown_start = t1_after + 20.0
        assert cooldown_start < cooldown_cutoff - 1.0, (
            f"HIST-05: fresh failure duration left no room for 20s..55s window "
            f"(t1_after - t1_before={t1_after - t1_before:.2f}s)"
        )
        self._remaining_budget(cooldown_cutoff, "HIST-05 before post-upgrade probes")
        if time.monotonic() < cooldown_start:
            time.sleep(cooldown_start - time.monotonic())

        old_small_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-05 old small new_invoice"
        ).new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-05 post-upgrade HS_old 0.01 CKB",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        old_large_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-05 old large new_invoice"
        ).new_invoice(
            {
                "amount": hex(large_amount),
                "currency": "Fibd",
                "description": "HIST-05 post-upgrade HS_old 5 CKB",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        fresh_cd_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-05 fresh cd new_invoice"
        ).new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-05 post-upgrade HS_fresh cooldown negative control",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )

        old_small_hash = old_small_inv["invoice"]["data"]["payment_hash"]
        old_large_hash = old_large_inv["invoice"]["data"]["payment_hash"]
        dry_old_small = self._single_shot_client(
            sender, deadline=cooldown_cutoff, stage="HIST-05 HS_old small dry_run"
        ).send_payment(
            {
                "invoice": old_small_inv["invoice_address"],
                "hop_hints": [hs_old_hint],
                "dry_run": True,
            }
        )
        assert dry_old_small["payment_hash"] == old_small_hash
        dry_old_large = self._single_shot_client(
            sender, deadline=cooldown_cutoff, stage="HIST-05 HS_old large dry_run"
        ).send_payment(
            {
                "invoice": old_large_inv["invoice_address"],
                "hop_hints": [hs_old_hint],
                "dry_run": True,
            }
        )
        assert dry_old_large["payment_hash"] == old_large_hash
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": fresh_cd_inv["invoice_address"],
                "hop_hints": [hs_fresh_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-05 post-upgrade HS_fresh cooldown dry_run",
        )

        old_small_pay = sender.get_client().send_payment(
            {
                "invoice": old_small_inv["invoice_address"],
                "hop_hints": [hs_old_hint],
            }
        )
        assert old_small_pay["payment_hash"] == old_small_hash
        self.wait_payment_state(sender, old_small_hash, "Success", timeout=120)

        old_large_pay = FiberRPCClient(
            sender.get_client().url, try_count=1, timeout=30
        ).send_payment(
            {
                "invoice": old_large_inv["invoice_address"],
                "hop_hints": [hs_old_hint],
            }
        )
        assert old_large_pay["payment_hash"] == old_large_hash
        self.wait_payment_state(sender, old_large_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, old_small_hash, "Paid")
        self.wait_invoice_state(receiver, old_large_hash, "Paid")
        old_transfer = small_amount + large_amount
        assert_six_endpoints(old_transfer, 0, stage="HIST-05 after HS_old payments")

        # 5. 待 >= t1_after+62s 后验证 HS_fresh 也恢复 dry_run 与 0.01 CKB 实付成功，六端余额守恒。
        fresh_recovery_time = t1_after + 62.0
        if time.monotonic() < fresh_recovery_time:
            time.sleep(fresh_recovery_time - time.monotonic())

        fresh_rec_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-05 post-cooldown HS_fresh recovery",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        fresh_rec_hash = fresh_rec_inv["invoice"]["data"]["payment_hash"]
        dry_fresh_rec = sender.get_client().send_payment(
            {
                "invoice": fresh_rec_inv["invoice_address"],
                "hop_hints": [hs_fresh_hint],
                "dry_run": True,
            }
        )
        assert dry_fresh_rec["payment_hash"] == fresh_rec_hash

        fresh_rec_pay = sender.get_client().send_payment(
            {
                "invoice": fresh_rec_inv["invoice_address"],
                "hop_hints": [hs_fresh_hint],
            }
        )
        assert fresh_rec_pay["payment_hash"] == fresh_rec_hash
        self.wait_payment_state(sender, fresh_rec_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, fresh_rec_hash, "Paid")
        assert_six_endpoints(old_transfer, small_amount, stage="HIST-05 final")

    # TEST-MAP: HIST-06
    def test_current_payer_recovers_amount_zero_failure_with_v0101_relay_and_receiver(
        self,
    ):
        """
        1. 建立 A(CURRENT_DEV) --公开 V2(300 CKB)--> H(精确 v0.10.1) --私有 V2(200 CKB)--> S(精确 v0.10.1)（A/S 静默且 A→H、S→H 建连，普通非 MPP 发票），预热付 0.01 CKB 确认跨版通路。
        2. 停 S(v0.10.1) 后 A 付 0.01 CKB 触发 amount=0 失败，确认失败终态且在线端无结算。
        3. 重启 S(v0.10.1)（S→H），确认单跳可路由且账本不变，在冷却期 [t_after+20s, t_before+55s] 内（含 ~20s 与 ~50s）验证 0.01 CKB dry_run 报 no path found 且 A-H/S-H 连接保持活跃。
        4. 待 >= t_after+62s 后验证 0.01/5 CKB dry_run 恢复，再实付 0.01 CKB 探测后立即单次实付 5 CKB，核对跨版本四端余额精确转移 5.01 CKB 且两张新发票 Paid。
        """
        # 拓扑：sender(A=CURRENT_DEV) --[公开 V2 300 CKB]--> relay(H=v0.10.1) --[私有 V2 200 CKB]--> receiver(S=v0.10.1)
        ckb = 100_000_000
        small_amount = ckb // 100  # 0.01 CKB
        large_amount = 5 * ckb  # 5 CKB

        # 1. 启动 CURRENT_DEV 付款方 A 与 v0.10.1 中继 H / 收款方 S，建公开 A-H 与私有 H-S 并预热 0.01 CKB。
        silent_env = {"FIBER_ANNOUNCE_LISTENING_ADDR": "false"}
        sender = self.start_new_fiber(
            self.generate_account(10000),
            fiber_version=FiberConfigPath.CURRENT_DEV,
            env=silent_env,
        )
        relay = self.start_new_fiber(
            self.generate_account(10000),
            fiber_version=FiberConfigPath.V0101_DEV,
        )
        receiver = self.start_new_fiber(
            self.generate_account(10000),
            fiber_version=FiberConfigPath.V0101_DEV,
            env=silent_env,
        )
        sender_info = sender.get_client().node_info()
        relay_info = relay.get_client().node_info()
        receiver_info = receiver.get_client().node_info()
        assert _parse_semver(sender_info["version"]) >= V0110_RC3_VERSION, sender_info
        assert _parse_semver(relay_info["version"]) == V0101_VERSION, relay_info
        assert _parse_semver(receiver_info["version"]) == V0101_VERSION, receiver_info
        sender_pubkey = sender_info["pubkey"]
        relay_pubkey = relay_info["pubkey"]
        receiver_pubkey = receiver_info["pubkey"]

        self._dial_peer(sender, relay)
        self._dial_peer(receiver, relay)
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        sender.get_client().open_channel(
            {
                "pubkey": relay_pubkey,
                "funding_amount": hex(300 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": True,
            }
        )
        ah_id = self.wait_for_new_channel_state(
            sender.get_client(), relay_pubkey, "ChannelReady", set()
        )
        relay.get_client().open_channel(
            {
                "pubkey": receiver_pubkey,
                "funding_amount": hex(200 * ckb + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(0),
                "public": False,
            }
        )
        hs_id = self.wait_for_new_channel_state(
            relay.get_client(), receiver_pubkey, "ChannelReady", set()
        )

        init_ah_s = self._wait_channel_settled_by_id(
            sender, relay_pubkey, ah_id, timeout=120
        )
        self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id, timeout=120)
        init_hs_r = self._wait_channel_settled_by_id(
            relay, receiver_pubkey, hs_id, timeout=120
        )
        self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id, timeout=120)
        self.wait_graph_channels_sync(sender, 1)
        assert [
            ch["channel_outpoint"]
            for ch in sender.get_client().graph_channels({"limit": hex(100)})[
                "channels"
            ]
        ] == [init_ah_s["channel_outpoint"]]
        self._assert_no_announced_addrs(relay, [sender_pubkey, receiver_pubkey])

        hs_hint = {
            "pubkey": relay_pubkey,
            "channel_outpoint": init_hs_r["channel_outpoint"],
            "fee_rate": init_hs_r["tlc_fee_proportional_millionths"],
            "tlc_expiry_delta": init_hs_r["tlc_expiry_delta"],
        }

        warmup_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-06 mixed-version warmup",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        warmup_hash = warmup_inv["invoice"]["data"]["payment_hash"]
        warmup_pay = sender.get_client().send_payment(
            {
                "invoice": warmup_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert warmup_pay["payment_hash"] == warmup_hash
        self.wait_payment_state(sender, warmup_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, warmup_hash, "Paid")

        base_ah_s = self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id)
        base_ah_r = self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id)
        base_hs_r = self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id)
        base_hs_c = self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id)
        base_ah_s_l, base_ah_s_r = int(base_ah_s["local_balance"], 16), int(
            base_ah_s["remote_balance"], 16
        )
        base_ah_r_l, base_ah_r_r = int(base_ah_r["local_balance"], 16), int(
            base_ah_r["remote_balance"], 16
        )
        base_hs_r_l, base_hs_r_r = int(base_hs_r["local_balance"], 16), int(
            base_hs_r["remote_balance"], 16
        )
        base_hs_c_l, base_hs_c_r = int(base_hs_c["local_balance"], 16), int(
            base_hs_c["remote_balance"], 16
        )

        # 记录停 S 前 A-H 双端原会话地址，用于冷却期保活校验（排除断连后自动重连）。
        ah_sender_session = self._get_peer_session_addr(
            sender, relay_pubkey, stage="HIST-06 init A->H session"
        )
        ah_relay_session = self._get_peer_session_addr(
            relay, sender_pubkey, stage="HIST-06 init H<-A session"
        )

        # 2. 停 S(v0.10.1) 后 A 付 0.01 CKB 触发 amount=0 失败，确认失败终态且在线端无结算。
        offline_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-06 v0.10.1 receiver offline trigger",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        offline_hash = offline_inv["invoice"]["data"]["payment_hash"]
        receiver.stop()
        self._wait_peer_absent(relay, receiver_pubkey, timeout=30)

        t_before = time.monotonic()
        offline_pay = sender.get_client().send_payment(
            {
                "invoice": offline_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert offline_pay["payment_hash"] == offline_hash
        self.wait_payment_state(sender, offline_hash, "Failed", timeout=60)
        t_after = time.monotonic()

        cooldown_cutoff = t_before + 55.0
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                sender,
                relay_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-06 offline ah_s",
            ),
            base_ah_s_l,
            base_ah_s_r,
            label="HIST-06 offline ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                sender_pubkey,
                ah_id,
                deadline=cooldown_cutoff,
                stage="HIST-06 offline ah_r",
            ),
            base_ah_r_l,
            base_ah_r_r,
            label="HIST-06 offline ah_r",
        )
        relay_hs_during_stop = next(
            ch
            for ch in self._single_shot_client(
                relay, deadline=cooldown_cutoff, stage="HIST-06 offline hs_r"
            ).list_channels({"pubkey": receiver_pubkey})["channels"]
            if ch["channel_id"] == hs_id
        )
        self._assert_channel_settled_snapshot(
            relay_hs_during_stop,
            base_hs_r_l,
            base_hs_r_r,
            require_ready=False,
            label="HIST-06 offline hs_r",
        )

        # 3. 重启 S(v0.10.1)（S→H），单跳正对照后在 [t_after+20s, t_before+55s] 内验证 dry_run 被拒且连接不断开。
        receiver.start(
            fnn_log_level=self.fnn_log_level,
            timeout=self._remaining_budget(cooldown_cutoff, "HIST-06 receiver.start"),
        )
        self._dial_peer(
            receiver, relay, deadline=cooldown_cutoff, stage="HIST-06 S->H reconnect"
        )
        sh_receiver_session = self._get_peer_session_addr(
            receiver,
            relay_pubkey,
            deadline=cooldown_cutoff,
            stage="HIST-06 post-restart S->H session",
        )
        sh_relay_session = self._get_peer_session_addr(
            relay,
            receiver_pubkey,
            deadline=cooldown_cutoff,
            stage="HIST-06 post-restart H<-S session",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                relay,
                receiver_pubkey,
                hs_id,
                deadline=cooldown_cutoff,
                stage="HIST-06 after_s hs_r",
            ),
            base_hs_r_l,
            base_hs_r_r,
            label="HIST-06 after_s hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(
                receiver,
                relay_pubkey,
                hs_id,
                deadline=cooldown_cutoff,
                stage="HIST-06 after_s hs_c",
            ),
            base_hs_c_l,
            base_hs_c_r,
            label="HIST-06 after_s hs_c",
        )
        self._wait_direct_dry_run_ready(
            relay,
            receiver_pubkey,
            small_amount,
            deadline=cooldown_cutoff,
            stage="HIST-06 H->S direct dry_run ready",
        )
        self._wait_direct_dry_run_ready(
            sender,
            relay_pubkey,
            small_amount,
            deadline=cooldown_cutoff,
            stage="HIST-06 A->H direct dry_run ready",
        )
        self._wait_invoice_state_bounded(
            receiver,
            offline_hash,
            "Open",
            deadline=cooldown_cutoff,
            stage="HIST-06 offline invoice Open",
        )

        cooldown_start = t_after + 20.0
        assert cooldown_start < cooldown_cutoff - 1.0
        self._remaining_budget(cooldown_cutoff, "HIST-06 before cooldown probes")
        if time.monotonic() < cooldown_start:
            time.sleep(cooldown_start - time.monotonic())

        cooldown_inv = self._single_shot_client(
            receiver, deadline=cooldown_cutoff, stage="HIST-06 cooldown new_invoice"
        ).new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-06 cooldown check",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-06 cooldown dry_run (~20s)",
        )
        assert (
            self._get_peer_session_addr(
                sender,
                relay_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~20s A->H session",
            )
            == ah_sender_session
        )
        assert (
            self._get_peer_session_addr(
                relay,
                sender_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~20s H<-A session",
            )
            == ah_relay_session
        )
        assert (
            self._get_peer_session_addr(
                receiver,
                relay_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~20s S->H session",
            )
            == sh_receiver_session
        )
        assert (
            self._get_peer_session_addr(
                relay,
                receiver_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~20s H<-S session",
            )
            == sh_relay_session
        )

        late_cooldown_start = t_before + 50.0
        assert late_cooldown_start < cooldown_cutoff - 1.0
        self._remaining_budget(cooldown_cutoff, "HIST-06 before late cooldown probe")
        if time.monotonic() < late_cooldown_start:
            time.sleep(late_cooldown_start - time.monotonic())
        self._send_payment_expect_no_path(
            sender,
            {
                "invoice": cooldown_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            },
            deadline=cooldown_cutoff,
            label="HIST-06 cooldown dry_run (~50s)",
        )
        assert (
            self._get_peer_session_addr(
                sender,
                relay_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~50s A->H session",
            )
            == ah_sender_session
        )
        assert (
            self._get_peer_session_addr(
                relay,
                sender_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~50s H<-A session",
            )
            == ah_relay_session
        )
        assert (
            self._get_peer_session_addr(
                receiver,
                relay_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~50s S->H session",
            )
            == sh_receiver_session
        )
        assert (
            self._get_peer_session_addr(
                relay,
                receiver_pubkey,
                deadline=cooldown_cutoff,
                stage="HIST-06 ~50s H<-S session",
            )
            == sh_relay_session
        )

        # 4. 待 >= t_after+62s 后验证 0.01/5 CKB dry_run 与连续实付，核对跨版本四端精确余额守恒。
        recovery_time = t_after + 62.0
        if time.monotonic() < recovery_time:
            time.sleep(recovery_time - time.monotonic())

        probe_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(small_amount),
                "currency": "Fibd",
                "description": "HIST-06 post-cooldown 0.01 CKB probe",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        large_inv = receiver.get_client().new_invoice(
            {
                "amount": hex(large_amount),
                "currency": "Fibd",
                "description": "HIST-06 post-cooldown 5 CKB immediate large payment",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
                "allow_mpp": False,
                "allow_trampoline_routing": True,
            }
        )
        probe_hash = probe_inv["invoice"]["data"]["payment_hash"]
        large_hash = large_inv["invoice"]["data"]["payment_hash"]

        dry_small = sender.get_client().send_payment(
            {
                "invoice": probe_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            }
        )
        assert dry_small["payment_hash"] == probe_hash
        dry_large = sender.get_client().send_payment(
            {
                "invoice": large_inv["invoice_address"],
                "hop_hints": [hs_hint],
                "dry_run": True,
            }
        )
        assert dry_large["payment_hash"] == large_hash

        probe_pay = sender.get_client().send_payment(
            {
                "invoice": probe_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert probe_pay["payment_hash"] == probe_hash
        self.wait_payment_state(sender, probe_hash, "Success", timeout=120)

        large_pay = FiberRPCClient(
            sender.get_client().url, try_count=1, timeout=30
        ).send_payment(
            {
                "invoice": large_inv["invoice_address"],
                "hop_hints": [hs_hint],
            }
        )
        assert large_pay["payment_hash"] == large_hash
        self.wait_payment_state(sender, large_hash, "Success", timeout=120)
        self.wait_invoice_state(receiver, probe_hash, "Paid")
        self.wait_invoice_state(receiver, large_hash, "Paid")

        total_transfer = small_amount + large_amount
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(sender, relay_pubkey, ah_id),
            base_ah_s_l - total_transfer,
            base_ah_s_r + total_transfer,
            label="HIST-06 final ah_s",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, sender_pubkey, ah_id),
            base_ah_r_l + total_transfer,
            base_ah_r_r - total_transfer,
            label="HIST-06 final ah_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(relay, receiver_pubkey, hs_id),
            base_hs_r_l - total_transfer,
            base_hs_r_r + total_transfer,
            label="HIST-06 final hs_r",
        )
        self._assert_channel_settled_snapshot(
            self._wait_channel_settled_by_id(receiver, relay_pubkey, hs_id),
            base_hs_c_l + total_transfer,
            base_hs_c_r - total_transfer,
            label="HIST-06 final hs_c",
        )
