"""通道转发费率上限与 update_channel 参数校验原子性的长期黑盒回归。

来源：nervosnetwork/fiber#1832，验证 open_channel/accept_channel/update_channel
三入口统一以 u64::MAX 为 tlc_fee_proportional_millionths 上限，以及 update_channel
同时携带 enabled=false 与非法参数时整体拒绝、不部分改写并持久化 enabled 状态。
"""

import pytest

from framework.basic_share_fiber import SharedFiberTest
from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.fiber_rpc import FiberRPCClient
from framework.helper.fiber_ops import wait_for_result

CKB = 100000000
MAX_U64 = (1 << 64) - 1
OVER_MAX_U64 = MAX_U64 + 1


def _get_channel_by_id(client, peer_pubkey: str, channel_id: str) -> dict:
    """查询指定对端下的单个通道记录。"""
    channels = client.list_channels({"pubkey": peer_pubkey})["channels"]
    matched = [ch for ch in channels if ch["channel_id"] == channel_id]
    assert len(matched) == 1, f"期望找到唯一通道 {channel_id}，实际={channels}"
    return matched[0]


def _find_graph_channel(client, channel_outpoint: str):
    """在 graph_channels 中按 channel_outpoint 查找条目，未收录返回 None。"""
    channels = client.graph_channels({"limit": "0x1f4"})["channels"]
    for ch in channels:
        if ch["channel_outpoint"] == channel_outpoint:
            return ch
    return None


def _direction_update(entry: dict, pubkey: str):
    """返回 graph_channels 条目中指定节点方向的更新字段，缺失返回 None。"""
    if entry.get("node1") == pubkey:
        return entry.get("update_info_of_node1")
    if entry.get("node2") == pubkey:
        return entry.get("update_info_of_node2")
    return None


class TestChannelParamBoundsAndAtomicity(SharedFiberTest):
    """验证转发费率 u64::MAX 上限与 update_channel 失败原子性。"""

    fiber1_rpc_port = 8760
    fiber1_p2p_port = 8761
    fiber2_rpc_port = 8762
    fiber2_p2p_port = 8763
    extra_fiber_rpc_port = 8764
    extra_fiber_p2p_port = 8770

    # TEST-MAP: CHLC-02
    def test_tlc_fee_proportional_millionths_u64_max_bounds_across_channel_rpcs(self):
        """
        1. 在 open_channel 传入 u64::MAX + 1，确认返回超限错误且双端无新增通道或待接受记录。
        2. 发起低于自动接受门槛的手动通道并在 accept_channel 传入 u64::MAX + 1，确认拒绝且双端保留待接受 offer；改传 u64::MAX 接受并确认双端进入 ChannelReady 且费率精确保存。
        3. 对已就绪通道调用 update_channel 传入 u64::MAX + 1，确认拒绝且原费率不变；改传 u64::MAX 成功并核对双端 graph_channels 精确收敛至 0xffffffffffffffff。
        """
        # 拓扑：A (fiber1) --[public CKB]--> B (fiber2)
        # 1. open_channel 传入 u64::MAX + 1 必须被拒绝且双端不产生挂起通道。
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        pubkey_a = self.fiber1.get_pubkey()
        pubkey_b = self.fiber2.get_pubkey()
        before_a = {
            c["channel_id"]
            for c in client_a.list_channels(
                {"pubkey": pubkey_b, "include_closed": True}
            )["channels"]
        }
        before_b = {
            c["channel_id"]
            for c in client_b.list_channels(
                {"pubkey": pubkey_a, "include_closed": True}
            )["channels"]
        }

        with pytest.raises(Exception) as exc_open:
            client_a.open_channel(
                {
                    "pubkey": pubkey_b,
                    "funding_amount": hex(200 * CKB),
                    "public": True,
                    "tlc_fee_proportional_millionths": hex(OVER_MAX_U64),
                }
            )
        assert "exceeds maximum allowed value" in str(exc_open.value)
        assert {
            c["channel_id"]
            for c in client_a.list_channels(
                {"pubkey": pubkey_b, "include_closed": True}
            )["channels"]
        } == before_a
        assert {
            c["channel_id"]
            for c in client_b.list_channels(
                {"pubkey": pubkey_a, "include_closed": True}
            )["channels"]
        } == before_b

        # 2. 手动通道在 accept_channel 校验 u64::MAX + 1 拒绝、u64::MAX 放行。
        opened = client_a.open_channel(
            {
                "pubkey": pubkey_b,
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB),
                "public": True,
                "tlc_fee_proportional_millionths": hex(1000),
            }
        )
        temp_id = opened["temporary_channel_id"]
        wait_for_result(
            "B 收到待接受通道 offer",
            lambda: any(
                c["channel_id"] == temp_id
                for c in client_b.list_channels(
                    {"pubkey": pubkey_a, "only_pending": True}
                )["channels"]
            ),
            timeout=15,
        )

        with pytest.raises(Exception) as exc_accept:
            client_b.accept_channel(
                {
                    "temporary_channel_id": temp_id,
                    "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB + 50 * CKB),
                    "tlc_fee_proportional_millionths": hex(OVER_MAX_U64),
                }
            )
        assert "exceeds maximum allowed value" in str(exc_accept.value)
        assert any(
            c["channel_id"] == temp_id
            for c in client_b.list_channels({"pubkey": pubkey_a, "only_pending": True})[
                "channels"
            ]
        ), "accept_channel 费率超限报错后应保留待接受 offer"

        accepted = client_b.accept_channel(
            {
                "temporary_channel_id": temp_id,
                "funding_amount": hex(DEFAULT_MIN_DEPOSIT_CKB + 50 * CKB),
                "tlc_fee_proportional_millionths": hex(MAX_U64),
            }
        )
        channel_id = accepted["channel_id"]
        self.wait_for_channel_state(
            self.fiber1.get_client(), pubkey_b, "ChannelReady", channel_id=channel_id
        )
        self.wait_for_channel_state(
            self.fiber2.get_client(), pubkey_a, "ChannelReady", channel_id=channel_id
        )
        ch_a = _get_channel_by_id(client_a, pubkey_b, channel_id)
        ch_b = _get_channel_by_id(client_b, pubkey_a, channel_id)
        assert ch_a["tlc_fee_proportional_millionths"] == hex(1000)
        assert ch_b["tlc_fee_proportional_millionths"] == hex(MAX_U64)
        outpoint = ch_a["channel_outpoint"]

        # 3. update_channel 校验 u64::MAX + 1 拒绝、u64::MAX 放行并同步双端路由图。
        with pytest.raises(Exception) as exc_update:
            client_a.update_channel(
                {
                    "channel_id": channel_id,
                    "tlc_fee_proportional_millionths": hex(OVER_MAX_U64),
                }
            )
        assert "exceeds maximum allowed value" in str(exc_update.value)
        assert _get_channel_by_id(client_a, pubkey_b, channel_id)[
            "tlc_fee_proportional_millionths"
        ] == hex(1000)

        client_a.update_channel(
            {
                "channel_id": channel_id,
                "tlc_fee_proportional_millionths": hex(MAX_U64),
            }
        )
        assert _get_channel_by_id(client_a, pubkey_b, channel_id)[
            "tlc_fee_proportional_millionths"
        ] == hex(MAX_U64)
        for label, client in (("A", client_a), ("B", client_b)):
            wait_for_result(
                f"{label} graph_channels 双方向均反映 u64::MAX 费率",
                lambda c=client: (
                    (ch := _find_graph_channel(c, outpoint)) is not None
                    and (ua := _direction_update(ch, pubkey_a)) is not None
                    and (ub := _direction_update(ch, pubkey_b)) is not None
                    and ua["fee_rate"] == hex(MAX_U64)
                    and ub["fee_rate"] == hex(MAX_U64)
                ),
                timeout=30,
            )

    # TEST-MAP: CHLC-03
    def test_update_channel_invalid_params_preserve_enabled_atomically(self):
        """
        1. A 与 B 开通公开 CKB 通道并确认双端进入 ChannelReady 且 enabled 为 true。
        2. A 调用 update_channel 同时传入 enabled=false 与非法 tlc_expiry_delta=0x1，确认调用失败且本端 list_channels 与双端 graph_channels 中 enabled 均保持 true。
        3. A 再次调用 update_channel 同时传入 enabled=false 与超限 tlc_fee_proportional_millionths=u64::MAX+1，确认调用失败且 enabled 与原费率均保持不变。
        4. 通过该通道由 A 向 B 发起 1 CKB 发票付款，确认付款成功且双端余额守恒，证明通道未被静默禁用。
        """
        # 拓扑：A (fiber1) --[public CKB 200 CKB]--> B (fiber2)
        # 1. A-B 开通公开 CKB 通道并确认双端就绪与图同步完成。
        client_a = FiberRPCClient(self.fiber1.get_client().url, try_count=1, timeout=10)
        client_b = FiberRPCClient(self.fiber2.get_client().url, try_count=1, timeout=10)
        pubkey_a = self.fiber1.get_pubkey()
        pubkey_b = self.fiber2.get_pubkey()
        channel_id = self.open_channel(
            self.fiber1,
            self.fiber2,
            200 * CKB,
            0,
            fiber1_fee=1000,
            fiber2_fee=1000,
        )
        ch_a_init = _get_channel_by_id(client_a, pubkey_b, channel_id)
        ch_b_init = _get_channel_by_id(client_b, pubkey_a, channel_id)
        assert ch_a_init["enabled"] is True
        assert ch_b_init["enabled"] is True
        orig_expiry = ch_a_init["tlc_expiry_delta"]
        orig_fee = ch_a_init["tlc_fee_proportional_millionths"]
        outpoint = ch_a_init["channel_outpoint"]

        for label, client in (("A", client_a), ("B", client_b)):
            wait_for_result(
                f"{label} graph_channels 收录已启用通道",
                lambda c=client: (
                    (ch := _find_graph_channel(c, outpoint)) is not None
                    and (ua := _direction_update(ch, pubkey_a)) is not None
                    and ua["enabled"] is True
                ),
                timeout=30,
            )

        # 2. 同时传 enabled=False 与非法 tlc_expiry_delta=0x1，必须原子拒绝。
        with pytest.raises(Exception):
            client_a.update_channel(
                {
                    "channel_id": channel_id,
                    "enabled": False,
                    "tlc_expiry_delta": "0x1",
                }
            )
        ch_a_after_1 = _get_channel_by_id(client_a, pubkey_b, channel_id)
        assert ch_a_after_1["enabled"] is True
        assert ch_a_after_1["tlc_expiry_delta"] == orig_expiry
        assert ch_a_after_1["tlc_fee_proportional_millionths"] == orig_fee
        for client in (client_a, client_b):
            ch_graph = _find_graph_channel(client, outpoint)
            assert _direction_update(ch_graph, pubkey_a)["enabled"] is True

        # 3. 同时传 enabled=False 与超限 tlc_fee_proportional_millionths=u64::MAX+1，必须原子拒绝。
        with pytest.raises(Exception) as exc_fee:
            client_a.update_channel(
                {
                    "channel_id": channel_id,
                    "enabled": False,
                    "tlc_fee_proportional_millionths": hex(OVER_MAX_U64),
                }
            )
        assert "exceeds maximum allowed value" in str(exc_fee.value)
        ch_a_after_2 = _get_channel_by_id(client_a, pubkey_b, channel_id)
        assert ch_a_after_2["enabled"] is True
        assert ch_a_after_2["tlc_expiry_delta"] == orig_expiry
        assert ch_a_after_2["tlc_fee_proportional_millionths"] == orig_fee
        for client in (client_a, client_b):
            ch_graph = _find_graph_channel(client, outpoint)
            assert _direction_update(ch_graph, pubkey_a)["enabled"] is True

        # 4. 通过该通道发起 1 CKB 发票付款，验证双端余额精确转移且通道可用。
        before_a_local = int(ch_a_after_2["local_balance"], 16)
        before_b_local = int(
            _get_channel_by_id(client_b, pubkey_a, channel_id)["local_balance"], 16
        )
        pay_amount = 1 * CKB
        invoice = client_b.new_invoice(
            {
                "amount": hex(pay_amount),
                "currency": "Fibd",
                "description": "CHLC-03 atomicity payment verification",
                "payment_preimage": self.generate_random_preimage(),
                "hash_algorithm": "sha256",
            }
        )
        router = client_a.build_router(
            {
                "amount": hex(pay_amount),
                "hops_info": [
                    {
                        "pubkey": pubkey_b,
                        "channel_outpoint": outpoint,
                    }
                ],
                "final_tlc_expiry_delta": hex(24 * 3600 * 1000),
            }
        )
        payment = client_a.send_payment_with_router(
            {
                "router": router["router_hops"],
                "invoice": invoice["invoice_address"],
            }
        )
        self.wait_payment_state(self.fiber1, payment["payment_hash"], "Success")
        for node in (self.fiber1, self.fiber2):
            self.wait_channel_tlcs_settled(node, channel_id)

        assert (
            client_b.get_invoice({"payment_hash": payment["payment_hash"]})["status"]
            == "Paid"
        )
        after_a_local = int(
            _get_channel_by_id(client_a, pubkey_b, channel_id)["local_balance"], 16
        )
        after_b_local = int(
            _get_channel_by_id(client_b, pubkey_a, channel_id)["local_balance"], 16
        )
        assert before_a_local - after_a_local == pay_amount
        assert after_b_local - before_b_local == pay_amount
