"""Final-hop refusal route history regressions (nervosnetwork/fiber#1752, nervosnetwork/fiber#1884)."""

import time

from framework.basic_fiber import FiberTest
from framework.util import ckb_hash


class TestFinalHopHistory(FiberTest):
    # 按测试方法单调递增端口，避免 tentacle 0.7.8（默认关闭 SO_REUSEADDR）
    # 在 Linux 下跨用例复用固定 P2P 端口时撞上 TIME_WAIT。
    _port_offset = 0

    def setup_method(self, method):
        offset = type(self)._port_offset
        type(self)._port_offset += 10
        self.fiber1_rpc_port = 8700 + offset
        self.fiber1_p2p_port = 8701 + offset
        self.fiber2_rpc_port = 8702 + offset
        self.fiber2_p2p_port = 8703 + offset
        self.extra_fiber_rpc_port = 8704 + offset
        self.extra_fiber_p2p_port = 8706 + offset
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
