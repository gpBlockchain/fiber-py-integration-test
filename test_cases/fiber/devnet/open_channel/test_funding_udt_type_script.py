from decimal import Decimal
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

import pytest

from framework.basic_fiber import FiberTest
from framework.config import (
    ALWAYS_SUCCESS_CONTRACT_PATH,
    DEFAULT_MIN_DEPOSIT_CKB,
    DEFAULT_MIN_DEPOSIT_UDT,
)
from framework.fiber_rpc import FiberRPCClient
from framework.helper.fiber_ops import wait_for_result
from framework.test_fiber import FiberConfigPath
from framework.util import to_big_uint128_le_compatible

CKB = 100_000_000
SECP256K1_LOCK_CODE_HASH = (
    "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8"
)
FUNDING_LOCK_CODE_HASH = (
    "0xe7576045a47bb4cc172ffd0306ce01e232dc43805becb356e58f8bda9df51e26"
)
# Molecule Script 固定开销 53 B（total_size 4 + 3*offset 12 + code_hash 32 + hash_type 1 + args_len 4）
MOLECULE_SCRIPT_OVERHEAD_BYTES = 53
MAX_PUBLIC_UDT_SCRIPT_BYTES = 3 * 1024
PUBLIC_UDT_LIMIT_ARGS_BYTES = (
    MAX_PUBLIC_UDT_SCRIPT_BYTES - MOLECULE_SCRIPT_OVERHEAD_BYTES
)
PUBLIC_UDT_OVER_LIMIT_ARGS_BYTES = PUBLIC_UDT_LIMIT_ARGS_BYTES + 1
OVERSIZED_CA_ARGS_BYTES = 4000
OVERSIZED_CA_SCRIPT_BYTES = MOLECULE_SCRIPT_OVERHEAD_BYTES + OVERSIZED_CA_ARGS_BYTES
# 外层 BroadcastMessage::ChannelAnnouncement 固定字节：
# union tag 4 + table header 48 + (64*3 + 8 + 32 + 36 + 33*2 + 32 + 16) = 434 B
OVERSIZED_CA_OUTER_BYTES = 434 + OVERSIZED_CA_SCRIPT_BYTES
MAX_ANNOUNCEMENT_BYTES = 4 * 1024
CUSTOM_UDT_CELL_CAPACITY_CKB = 3500
OVERSIZED_CA_UDT_CELL_CAPACITY_CKB = 4500
CUSTOM_UDT_MINT_AMOUNT = 5000
CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT = 1000
CUSTOM_UDT_PAYMENT_AMOUNT = 100
LONG_FUNDING_TIMEOUT_SECONDS = 3600
# Secp256k1 外部出资未签名交易的占位 WitnessArgs（65 字节全零 lock 签名）
SECP_SIGHASH_PLACEHOLDER_WITNESS = (
    "0x5500000010000000550000005500000041000000" + "00" * 65
)
PRIVATE_ABSENCE_OBSERVE_SECONDS = 5
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


class TestFundingUdtTypeScript(FiberTest):
    # 同一 pytest 进程内串行或换序执行时，使用仓库未占用的 30500-30999 端口段
    # （低于 Linux 临时端口下限 32768）并按方法单调递增全部 6 个端口，避免 tentacle 0.7.8
    # （默认关闭 SO_REUSEADDR）在跨用例连跑或换序时复用端口触发 TIME_WAIT（AddrInUse）。
    _port_offset = 0

    def setup_method(self, method):
        offset = type(self)._port_offset
        assert offset + 15 <= 250, (
            "TestFundingUdtTypeScript port range 30500-30999 exhausted: "
            f"offset={offset}"
        )
        type(self)._port_offset = offset + 15
        self.fiber1_rpc_port = 30500 + offset
        self.fiber1_p2p_port = 30750 + offset
        self.fiber2_rpc_port = 30501 + offset
        self.fiber2_p2p_port = 30751 + offset
        self.extra_fiber_rpc_port = 30502 + offset
        self.extra_fiber_p2p_port = 30752 + offset
        super().setup_method(method)

    def _deploy_always_success_udt(self):
        tx_hash = self.Contract.deploy_ckb_contract(
            self.Config.ACCOUNT_PRIVATE_1,
            ALWAYS_SUCCESS_CONTRACT_PATH,
            enable_type_id=True,
            api_url=self.node.rpcUrl,
        )
        self.Miner.miner_until_tx_committed(self.node, tx_hash)
        code_hash = self.Contract.get_ckb_contract_codehash(
            tx_hash, 0, enable_type_id=True, api_url=self.node.rpcUrl
        )
        return tx_hash, 0, code_hash

    def _build_custom_udt_fiber_config(
        self, deploy_tx_hash, deploy_index, code_hash, *, auto_accept_amount
    ):
        udt_tx_hash, udt_index = self.udtContract.get_deploy_hash_and_index()
        return {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                udt_tx_hash, udt_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": udt_tx_hash,
            "xudt_cell_deps_index": udt_index,
            "ckb_extra_udt_whitelist": [
                {
                    "name": "ALWAYS_SUCCESS_UDT",
                    "code_hash": code_hash,
                    "hash_type": "type",
                    "args": "0x.*",
                    "cell_dep_tx_hash": deploy_tx_hash,
                    "cell_dep_index": hex(deploy_index),
                    "dep_type": "code",
                    "auto_accept_amount": auto_accept_amount,
                }
            ],
        }

    def _mint_custom_udt_cell(
        self,
        recipient_private_key,
        contract_tx_hash,
        contract_tx_index,
        type_script,
        udt_amount,
        cell_capacity_ckb,
    ):
        """使用显式容量铸造支持大 args 的自定义 UDT cell，绕开 invoke_ckb_contract 的 500 CKB 硬编码上限。"""
        minter_private_key = self.generate_account(cell_capacity_ckb + 500)
        minter_account = self.Ckb_cli.util_key_info_by_private_key(minter_private_key)
        recipient_account = self.Ckb_cli.util_key_info_by_private_key(
            recipient_private_key
        )
        live_cells = self.Ckb_cli.wallet_get_live_cells(
            minter_account["address"]["testnet"], api_url=self.node.rpcUrl
        )["live_cells"]
        assert live_cells, "minter account has no live CKB cells"

        target_capacity = cell_capacity_ckb * CKB
        fee = 20_000
        min_change_capacity = 61 * CKB
        selected_inputs = []
        total_input_capacity = 0
        for cell in live_cells:
            if cell.get("type_hashes") is not None:
                continue
            cell_cap = int(Decimal(cell["capacity"].replace("(CKB)", "").strip()) * CKB)
            selected_inputs.append((cell["tx_hash"], cell["output_index"]))
            total_input_capacity += cell_cap
            if total_input_capacity >= target_capacity + fee + min_change_capacity:
                break
        assert (
            total_input_capacity >= target_capacity + fee
        ), f"insufficient CKB capacity {total_input_capacity} for UDT cell {target_capacity}"

        recipient_lock = {
            "code_hash": SECP256K1_LOCK_CODE_HASH,
            "hash_type": "type",
            "args": recipient_account["lock_arg"],
        }
        minter_lock = {
            "code_hash": SECP256K1_LOCK_CODE_HASH,
            "hash_type": "type",
            "args": minter_account["lock_arg"],
        }
        udt_output = {
            "capacity": hex(target_capacity),
            "lock": recipient_lock,
            "type": type_script,
        }
        change_capacity = total_input_capacity - target_capacity - fee
        with TemporaryDirectory(prefix="ckb-custom-udt-") as directory:
            tx_file = f"{directory}/tx.json"
            self.Ckb_cli.tx_init(tx_file, self.node.rpcUrl)
            self.Ckb_cli.tx_add_multisig_config(
                minter_account["address"]["testnet"], tx_file, self.node.rpcUrl
            )
            for tx_hash, output_index in selected_inputs:
                self.Ckb_cli.tx_add_input(
                    tx_hash, output_index, tx_file, self.node.rpcUrl
                )
            self.Ckb_cli.tx_add_output(
                udt_output, to_big_uint128_le_compatible(udt_amount), tx_file
            )
            if change_capacity >= min_change_capacity:
                self.Ckb_cli.tx_add_output(
                    {"capacity": hex(change_capacity), "lock": minter_lock},
                    "0x",
                    tx_file,
                )
            self.Ckb_cli.tx_add_cell_dep(
                contract_tx_hash, hex(contract_tx_index), tx_file
            )
            signatures = self.Ckb_cli.tx_sign_inputs(
                minter_private_key, tx_file, self.node.rpcUrl
            )
            assert signatures, "failed to sign custom UDT mint tx"
            for sig in signatures:
                self.Ckb_cli.tx_add_signature(
                    sig["lock-arg"], sig["signature"], tx_file, self.node.rpcUrl
                )
            tx_hash = self.Ckb_cli.tx_send(tx_file, self.node.rpcUrl).strip()
        self.Miner.miner_until_tx_committed(self.node, tx_hash)
        return tx_hash

    def _find_channel_by_id(self, client, channel_id, *, include_closed=False):
        channels = client.list_channels({"include_closed": include_closed})["channels"]
        return next((ch for ch in channels if ch["channel_id"] == channel_id), None)

    def _wait_channel_ready_on_both(
        self, opener_client, acceptor_client, udt_script, *, is_public, timeout=120
    ):
        def _ready_pair():
            ch_open = next(
                (
                    ch
                    for ch in opener_client.list_channels({})["channels"]
                    if ch.get("funding_udt_type_script") == udt_script
                    and ch.get("is_public") is is_public
                    and ch["state"]["state_name"] == "ChannelReady"
                ),
                None,
            )
            if ch_open is None:
                return None
            ch_acc = self._find_channel_by_id(acceptor_client, ch_open["channel_id"])
            if (
                ch_acc is None
                or ch_acc["state"]["state_name"] != "ChannelReady"
                or ch_acc.get("is_public") is not is_public
                or ch_acc.get("funding_udt_type_script") != udt_script
            ):
                return None
            return ch_open, ch_acc

        return wait_for_result(
            f"UDT 通道双端进入 ChannelReady (public={is_public})",
            _ready_pair,
            timeout=timeout,
        )

    @pytest.mark.skip("todo")
    def test_funding_udt_type_script_is_empty(self):
        """
        1. funding_udt_type_script is none
            默认为 ckb
        Returns:
        """
        # LinkedTest().test_linked_peer()

    def test_funding_udt_type_script_not_exist(self):
        """
        1. udt script 不在自己节点
            will reject and channel length == 0
        Returns:
        """
        account3_private = self.generate_account(1000)
        self.fiber3 = self.start_new_fiber(
            account3_private, {"ckb_rpc_url": self.node.getClient().url}
        )
        self.fiber3.connect_peer(self.fiber1)
        time.sleep(1)
        self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber3.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        time.sleep(3)
        channels = self.fiber3.get_client().list_channels({})
        assert len(channels["channels"]) == 0

        with pytest.raises(Exception) as exc_info:
            self.fiber3.get_client().open_channel(
                {
                    "pubkey": self.fiber1.get_pubkey(),
                    "funding_amount": hex(1000 * 100000000),
                    "public": True,
                    "funding_udt_type_script": self.get_account_udt_script(
                        self.fiber1.account_private
                    ),
                }
            )
        expected_error_message = "Invalid UDT type script"
        assert expected_error_message in exc_info.value.args[0], (
            f"Expected substring '{expected_error_message}' "
            f"not found in actual string '{exc_info.value.args[0]}'"
        )

    def test_funding_udt_type_script_is_white(self):
        """
        1. funding_udt_type_script 在节点上
        Returns:
        """
        # open chanel for fiber
        account = self.Ckb_cli.util_key_info_by_private_key(
            self.Config.ACCOUNT_PRIVATE_1
        )
        account2 = self.Ckb_cli.util_key_info_by_private_key(
            self.Config.ACCOUNT_PRIVATE_2
        )
        # connect  2 fiber
        self.fiber1.connect_peer(self.fiber2)
        time.sleep(1)
        # open channel
        temporary_channel_id = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(1000 * 100000000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
                # "tlc_fee_proportional_millionths": "0x4B0",
            }
        )
        time.sleep(1)
        self.wait_for_channel_state(
            self.fiber1.get_client(), self.fiber2.get_pubkey(), "ChannelReady", 120
        )
        # transfer
        self.fiber1.get_client().graph_channels()
        self.fiber1.get_client().graph_nodes()
        payment_preimage = self.generate_random_preimage()
        invoice_balance = 100 * 100000000
        invoice = self.fiber2.get_client().new_invoice(
            {
                "amount": hex(invoice_balance),
                "currency": "Fibd",
                "description": "test invoice generated by node2",
                "expiry": "0xe10",
                "final_cltv": "0x28",
                "payment_preimage": payment_preimage,
                "hash_algorithm": "sha256",
                "udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        before_channel = self.fiber1.get_client().list_channels({})

        payment = self.fiber1.get_client().send_payment(
            {
                "invoice": invoice["invoice_address"],
            }
        )
        self.wait_payment_state(self.fiber1, payment["payment_hash"], "Success")
        after_channel = self.fiber1.get_client().list_channels({})
        assert (
            int(before_channel["channels"][0]["local_balance"], 16)
            - int(after_channel["channels"][0]["local_balance"], 16)
            == invoice_balance
        )

        channels = self.fiber1.get_client().list_channels(
            {"pubkey": self.fiber2.get_pubkey()}
        )
        N1N2_CHANNEL_ID = channels["channels"][0]["channel_id"]
        self.fiber1.get_client().graph_channels()

        before_account1 = self.udtContract.list_cell(
            self.node.getClient(), account["lock_arg"], account["lock_arg"]
        )
        before_account2 = self.udtContract.list_cell(
            self.node.getClient(), account["lock_arg"], account2["lock_arg"]
        )
        # shut down
        self.fiber1.get_client().shutdown_channel(
            {
                "channel_id": N1N2_CHANNEL_ID,
                "close_script": self.get_account_script(self.fiber1.account_private),
                "fee_rate": "0x3FC",
            }
        )
        tx_hash = self.wait_and_check_tx_pool_fee(1000, False, 100)
        self.Miner.miner_until_tx_committed(self.node, tx_hash)

        after_account1 = self.udtContract.list_cell(
            self.node.getClient(), account["lock_arg"], account["lock_arg"]
        )
        after_account2 = self.udtContract.list_cell(
            self.node.getClient(), account["lock_arg"], account2["lock_arg"]
        )

        assert after_account1[-1]["balance"] == 90000000000
        assert after_account2[-1]["balance"] == 10000000000
        tx_message = self.get_tx_message(tx_hash)
        if tx_message["output_cells"][1]["udt_capacity"] == 90000000000:
            assert tx_message["output_cells"][1]["udt_capacity"] == 90000000000
            assert (
                tx_message["output_cells"][1]["args"]
                == self.fiber1.get_account()["lock_arg"]
            )
            assert tx_message["output_cells"][0]["udt_capacity"] == 10000000000
            assert (
                tx_message["output_cells"][0]["args"]
                == self.fiber2.get_account()["lock_arg"]
            )
        else:
            assert tx_message["output_cells"][0]["udt_capacity"] == 90000000000
            assert (
                tx_message["output_cells"][0]["args"]
                == self.fiber1.get_account()["lock_arg"]
            )
            assert tx_message["output_cells"][1]["udt_capacity"] == 10000000000
            assert (
                tx_message["output_cells"][1]["args"]
                == self.fiber2.get_account()["lock_arg"]
            )

    # @pytest.mark.skip("https://github.com/nervosnetwork/fiber/pull/720")
    def test_node1_2_udt_gt_u128_max(self):
        self.faucet(
            self.fiber1.account_private,
            0,
            self.fiber2.account_private,
            340282366920938463463374607431768211400,
        )
        self.faucet(
            self.fiber1.account_private, 0, self.fiber2.account_private, 1 * 100000000
        )
        # self.open_channel(self.fiber1, self.fiber2, 340282366920938463463374607431768211400 + 1 - 62 * 100000000, 1,
        #                   1000, 1000,
        #                   self.get_account_udt_script(self.fiber2.account_private))
        temporary_channel = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(340282366920938463463374607431768211400 + 1),
                "tlc_fee_proportional_millionths": hex(1000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        time.sleep(5)
        channel = self.fiber1.get_client().list_channels({})
        print("channel:", channel)
        assert channel["channels"] == []

    def test_amount_eq_u128_max(self):
        self.faucet(
            self.fiber1.account_private,
            0,
            self.fiber2.account_private,
            340282366920938463463374607431768211455,
        )
        self.faucet(
            self.fiber1.account_private, 0, self.fiber2.account_private, 1 * 100000000
        )
        self.open_channel(
            self.fiber1,
            self.fiber2,
            340282366920938463463374607431768211455 - 1 - DEFAULT_MIN_DEPOSIT_CKB,
            1,
            1000,
            1000,
            self.get_account_udt_script(self.fiber2.account_private),
        )
        self.fiber1.get_client().shutdown_channel(
            {
                "channel_id": self.fiber1.get_client().list_channels({})["channels"][0][
                    "channel_id"
                ],
                "close_script": self.get_account_script(self.Config.ACCOUNT_PRIVATE_1),
                "fee_rate": "0x3FC",
            }
        )
        tx_hash = self.wait_and_check_tx_pool_fee(1000, False, 100)
        self.Miner.miner_until_tx_committed(self.node, tx_hash)
        tx_msg = self.get_tx_message(tx_hash)
        print("msg:", tx_msg)
        assert (
            tx_msg["input_cells"][0]["udt_capacity"]
            == 340282366920938463463374607431768211455
        )
        assert {
            "args": self.fiber2.get_account()["lock_arg"],
            "capacity": DEFAULT_MIN_DEPOSIT_UDT,
            "udt_args": self.get_account_udt_script(self.fiber2.account_private)[
                "args"
            ],
            "udt_capacity": 1,
        } in tx_msg["output_cells"]
        assert {
            "args": self.fiber1.get_account()["lock_arg"],
            "capacity": DEFAULT_MIN_DEPOSIT_UDT - tx_msg["fee"],
            "udt_args": self.get_account_udt_script(self.fiber2.account_private)[
                "args"
            ],
            "udt_capacity": 340282366920938463463374607431768211454,
        } in tx_msg["output_cells"]

    def test_node1_add_node2_amount_gt_u128_max(self):
        """
        Returns:
        """
        self.faucet(
            self.fiber2.account_private,
            0,
            self.fiber1.account_private,
            340282366920938463463374607431768211400,
        )
        self.faucet(
            self.fiber1.account_private, 0, self.fiber1.account_private, 1 * 100000000
        )
        temporary_channel = self.fiber1.get_client().open_channel(
            {
                "pubkey": self.fiber2.get_pubkey(),
                "funding_amount": hex(100000000 - 1),
                "tlc_fee_proportional_millionths": hex(1000),
                "public": True,
                "funding_udt_type_script": self.get_account_udt_script(
                    self.fiber1.account_private
                ),
            }
        )
        time.sleep(1)

        with pytest.raises(Exception) as exc_info:
            self.fiber2.get_client().accept_channel(
                {
                    "temporary_channel_id": temporary_channel["temporary_channel_id"],
                    "funding_amount": hex(340282366920938463463374607431768211400 - 1),
                    "tlc_fee_proportional_millionths": hex(1000),
                }
            )
        expected_error_message = "The total UDT funding amount should be less than 340282366920938463463374607431768211455"
        assert expected_error_message in exc_info.value.args[0], (
            f"Expected substring '{expected_error_message}' "
            f"not found in actual string '{exc_info.value.args[0]}'"
        )

    # TEST-MAP: GOSSIP-BND-01
    def test_public_and_private_udt_type_script_size_bounds(self):
        """
        1. 部署 always_success 自定义 UDT 合约并启动三节点（opener、acceptor、空图未连网 observer），为 3072 B（args=3019 B）与 3073 B（args=3020 B）脚本铸造显式足额 UDT cell。
        2. 对 3073 B 分别调用公开 open_channel 与公开 open_channel_with_external_funding，断言均因超 3072 B 报错且双端无残留通道。
        3. 以同参数对 3072 B 调用公开 open_channel_with_external_funding，核对未签名交易输入/输出/占位签名与双端通道创建，随后调用 abandon_channel 验证双端清理与 Closed/FUNDING_ABORTED 历史。
        4. 先后建立 3072 B 私有、3073 B 私有与 3072 B 公开通道并直接执行 100 UDT 付款与余额守恒断言，随后连接空图 observer 完成同步并在有界窗口内复核三端图可见性与 3073 B 公开拒收无残留。
        """
        # 1. 拓扑：opener ↔ acceptor + 独立空图 observer（均为 CURRENT_DEV），部署自定义 UDT 合约并铸造足额 UDT cell。
        deploy_tx_hash, deploy_index, udt_code_hash = self._deploy_always_success_udt()
        script_3072_public = {
            "code_hash": udt_code_hash,
            "hash_type": "type",
            "args": "0x" + "11" * PUBLIC_UDT_LIMIT_ARGS_BYTES,
        }
        script_3072_private = {
            "code_hash": udt_code_hash,
            "hash_type": "type",
            "args": "0x" + "12" * PUBLIC_UDT_LIMIT_ARGS_BYTES,
        }
        script_3073 = {
            "code_hash": udt_code_hash,
            "hash_type": "type",
            "args": "0x" + "22" * PUBLIC_UDT_OVER_LIMIT_ARGS_BYTES,
        }
        assert (
            MOLECULE_SCRIPT_OVERHEAD_BYTES
            + len(bytes.fromhex(script_3072_public["args"][2:]))
            == MAX_PUBLIC_UDT_SCRIPT_BYTES
        )
        assert (
            MOLECULE_SCRIPT_OVERHEAD_BYTES
            + len(bytes.fromhex(script_3072_private["args"][2:]))
            == MAX_PUBLIC_UDT_SCRIPT_BYTES
        )
        assert (
            MOLECULE_SCRIPT_OVERHEAD_BYTES + len(bytes.fromhex(script_3073["args"][2:]))
            == MAX_PUBLIC_UDT_SCRIPT_BYTES + 1
        )

        opener_key = self.generate_account(20_000)
        acceptor_key = self.generate_account(20_000)
        observer_key = self.generate_account(1_000)
        external_funder_key = self.generate_account(10_000)

        mint_tx_hashes = {}
        for label, target_key, script in (
            ("opener_3072_public", opener_key, script_3072_public),
            ("opener_3072_private", opener_key, script_3072_private),
            ("opener_3073", opener_key, script_3073),
            ("ext_3072_public", external_funder_key, script_3072_public),
            ("ext_3073", external_funder_key, script_3073),
        ):
            mint_tx_hashes[label] = self._mint_custom_udt_cell(
                target_key,
                deploy_tx_hash,
                deploy_index,
                script,
                CUSTOM_UDT_MINT_AMOUNT,
                CUSTOM_UDT_CELL_CAPACITY_CKB,
            )

        udt_node_config = self._build_custom_udt_fiber_config(
            deploy_tx_hash,
            deploy_index,
            udt_code_hash,
            auto_accept_amount=CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT,
        )
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        opener = self.start_new_fiber(
            opener_key, dict(udt_node_config), env=no_autodial_env
        )
        acceptor = self.start_new_fiber(
            acceptor_key, dict(udt_node_config), env=no_autodial_env
        )
        observer = self.start_new_fiber(
            observer_key, dict(udt_node_config), env=no_autodial_env
        )
        opener_client = FiberRPCClient(opener.get_client().url, try_count=1, timeout=15)
        acceptor_client = FiberRPCClient(
            acceptor.get_client().url, try_count=1, timeout=15
        )
        observer_client = FiberRPCClient(
            observer.get_client().url, try_count=1, timeout=15
        )
        opener.connect_peer(acceptor)
        wait_for_result(
            "opener/acceptor 建连就绪",
            lambda: acceptor.get_pubkey()
            in {p["pubkey"] for p in opener_client.list_peers()["peers"]}
            and opener.get_pubkey()
            in {p["pubkey"] for p in acceptor_client.list_peers()["peers"]},
            timeout=30,
        )

        # 2. 对 3073 B 公开通道同时验证 open_channel 与 open_channel_with_external_funding 拒绝且无残留。
        with pytest.raises(Exception) as open_exc:
            opener_client.open_channel(
                {
                    "pubkey": acceptor.get_pubkey(),
                    "funding_amount": hex(CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT),
                    "public": True,
                    "funding_udt_type_script": script_3073,
                }
            )
        assert "UDT type script size" in str(open_exc.value)
        assert "3072" in str(open_exc.value)

        external_base_params = {
            "pubkey": acceptor.get_pubkey(),
            "funding_amount": hex(CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT),
            "public": True,
            "shutdown_script": self.get_account_script(opener_key),
            "funding_lock_script": self.get_account_script(external_funder_key),
        }
        with pytest.raises(Exception) as ext_exc:
            opener_client.call(
                "open_channel_with_external_funding",
                [{**external_base_params, "funding_udt_type_script": script_3073}],
            )
        assert "UDT type script size" in str(ext_exc.value)
        assert "3072" in str(ext_exc.value)
        assert opener_client.list_channels({"include_closed": True})["channels"] == []
        assert opener_client.list_channels({"only_pending": True})["channels"] == []
        assert acceptor_client.list_channels({"include_closed": True})["channels"] == []
        assert acceptor_client.list_channels({"only_pending": True})["channels"] == []

        # 3. 对 3072 B 调用同参数公开 open_channel_with_external_funding 核对未签名交易内容与双端状态，随后 abandon_channel 清理并验证双端历史。
        ext_ok = opener_client.call(
            "open_channel_with_external_funding",
            [{**external_base_params, "funding_udt_type_script": script_3072_public}],
        )
        ext_channel_id = ext_ok["channel_id"]
        unsigned_tx = ext_ok["unsigned_funding_tx"]
        assert ext_channel_id
        ext_udt_outpoint = {
            "tx_hash": mint_tx_hashes["ext_3072_public"],
            "index": "0x0",
        }
        assert any(
            tx_input["previous_output"] == ext_udt_outpoint
            for tx_input in unsigned_tx["inputs"]
        ), (ext_udt_outpoint, unsigned_tx["inputs"])
        expected_funding_udt_data = to_big_uint128_le_compatible(
            CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT
        )
        funding_outputs = [
            (output, data)
            for output, data in zip(unsigned_tx["outputs"], unsigned_tx["outputs_data"])
            if output["lock"]["code_hash"] == FUNDING_LOCK_CODE_HASH
            and output["lock"]["hash_type"] == "type"
        ]
        assert len(funding_outputs) == 1, unsigned_tx["outputs"]
        funding_output, funding_output_data = funding_outputs[0]
        assert funding_output.get("type") == script_3072_public, funding_output
        assert funding_output_data == expected_funding_udt_data, (
            funding_output_data,
            expected_funding_udt_data,
        )
        witnesses = unsigned_tx["witnesses"]
        assert SECP_SIGHASH_PLACEHOLDER_WITNESS in witnesses, witnesses
        assert all(
            w in (SECP_SIGHASH_PLACEHOLDER_WITNESS, "0x") for w in witnesses
        ), witnesses

        ext_opener_ch, ext_acceptor_ch = wait_for_result(
            "3072 B 外部出资对照通道在双端创建",
            lambda: (
                (ch_o, ch_a)
                if (
                    (ch_o := self._find_channel_by_id(opener_client, ext_channel_id))
                    is not None
                    and (
                        ch_a := self._find_channel_by_id(
                            acceptor_client, ext_channel_id
                        )
                    )
                    is not None
                )
                else None
            ),
            timeout=30,
        )
        assert ext_opener_ch["is_public"] is True
        assert ext_acceptor_ch["is_public"] is True
        assert ext_opener_ch["funding_udt_type_script"] == script_3072_public
        assert ext_acceptor_ch["funding_udt_type_script"] == script_3072_public

        opener_client.abandon_channel({"channel_id": ext_channel_id})
        wait_for_result(
            "外部出资对照通道从双端活跃与常规历史列表中清除",
            lambda: self._find_channel_by_id(
                opener_client, ext_channel_id, include_closed=True
            )
            is None
            and self._find_channel_by_id(
                acceptor_client, ext_channel_id, include_closed=True
            )
            is None,
            timeout=30,
        )

        def _abandoned_pending_pair():
            op_rec = next(
                (
                    ch
                    for ch in opener_client.list_channels({"only_pending": True})[
                        "channels"
                    ]
                    if ch["channel_id"] == ext_channel_id
                ),
                None,
            )
            ac_rec = next(
                (
                    ch
                    for ch in acceptor_client.list_channels({"only_pending": True})[
                        "channels"
                    ]
                    if ch["channel_id"] == ext_channel_id
                ),
                None,
            )
            return (
                (op_rec, ac_rec) if op_rec is not None and ac_rec is not None else None
            )

        opener_pending_rec, acceptor_pending_rec = wait_for_result(
            "外部出资对照通道在双端 only_pending 中落盘 Closed/FUNDING_ABORTED",
            _abandoned_pending_pair,
            timeout=30,
        )
        for rec in (opener_pending_rec, acceptor_pending_rec):
            assert rec["state"]["state_name"] == "Closed", rec
            assert "FUNDING_ABORTED" in (rec["state"].get("state_flags") or ""), rec
            assert rec["channel_outpoint"] is None, rec
        assert "Channel was abandoned" in (
            opener_pending_rec.get("failure_detail") or ""
        ), opener_pending_rec
        assert "Received TxAbort from peer" in (
            acceptor_pending_rec.get("failure_detail") or ""
        ), acceptor_pending_rec
        assert acceptor.get_pubkey() in {
            p["pubkey"] for p in opener_client.list_peers()["peers"]
        }
        assert opener.get_pubkey() in {
            p["pubkey"] for p in acceptor_client.list_peers()["peers"]
        }

        # 4. 依次建立 3072 B 私有、3073 B 私有与 3072 B 公开通道，直接执行 100 UDT 付款校验，再由空图 observer 同步并在有界窗口内复核可见性与无残留。
        established_channels = []
        for label, udt_script, is_public in (
            ("priv_3072", script_3072_private, False),
            ("priv_3073", script_3073, False),
            ("pub_3072", script_3072_public, True),
        ):
            opener_client.open_channel(
                {
                    "pubkey": acceptor.get_pubkey(),
                    "funding_amount": hex(CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT),
                    "public": is_public,
                    "funding_udt_type_script": udt_script,
                }
            )
            ch_open, ch_acc = self._wait_channel_ready_on_both(
                opener_client, acceptor_client, udt_script, is_public=is_public
            )
            outpoint = ch_open["channel_outpoint"]
            assert isinstance(outpoint, str) and outpoint.startswith("0x"), ch_open
            assert ch_acc["channel_outpoint"] == outpoint, (ch_open, ch_acc)

            channel_id = ch_open["channel_id"]
            before_opener_balance = int(ch_open["local_balance"], 16)
            before_acceptor_balance = int(ch_acc["local_balance"], 16)
            invoice = acceptor_client.new_invoice(
                {
                    "amount": hex(CUSTOM_UDT_PAYMENT_AMOUNT),
                    "currency": "Fibd",
                    "description": f"custom udt size bound payment ({label})",
                    "expiry": "0xe10",
                    "final_cltv": "0x28",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                    "udt_type_script": udt_script,
                }
            )
            invoice_payment_hash = invoice["invoice"]["data"]["payment_hash"]
            payment = opener_client.send_payment(
                {"invoice": invoice["invoice_address"]}
            )
            assert payment["payment_hash"] == invoice_payment_hash

            def _wait_payment_success(target_hash=invoice_payment_hash):
                status_resp = opener_client.get_payment({"payment_hash": target_hash})
                if status_resp["status"] == "Failed":
                    raise AssertionError(f"UDT 付款失败 ({label}): {status_resp}")
                return status_resp if status_resp["status"] == "Success" else None

            wait_for_result(
                f"{label} 通道 100 UDT 付款完成",
                _wait_payment_success,
                timeout=60,
            )
            wait_for_result(
                f"{label} 通道收款发票变为 Paid",
                lambda target_hash=invoice_payment_hash: acceptor_client.get_invoice(
                    {"payment_hash": target_hash}
                )["status"]
                == "Paid",
                timeout=60,
            )

            after_open = self._find_channel_by_id(opener_client, channel_id)
            after_acc = self._find_channel_by_id(acceptor_client, channel_id)
            assert after_open is not None and after_acc is not None
            assert (
                before_opener_balance - int(after_open["local_balance"], 16)
                == CUSTOM_UDT_PAYMENT_AMOUNT
            )
            assert (
                int(after_acc["local_balance"], 16) - before_acceptor_balance
                == CUSTOM_UDT_PAYMENT_AMOUNT
            )
            assert after_open["pending_tlcs"] == []
            assert after_acc["pending_tlcs"] == []
            established_channels.append((label, channel_id, outpoint))

        established_channel_ids = {
            channel_id for _, channel_id, _ in established_channels
        }
        outpoints_by_label = {label: op for label, _, op in established_channels}
        assert len(set(outpoints_by_label.values())) == 3, outpoints_by_label
        pub_3072_outpoint = outpoints_by_label["pub_3072"]
        private_outpoints = {
            outpoints_by_label["priv_3072"],
            outpoints_by_label["priv_3073"],
        }

        def _pub_channel_on_endpoints():
            entries = []
            for client in (opener_client, acceptor_client):
                entry = next(
                    (
                        ch
                        for ch in client.graph_channels({})["channels"]
                        if ch["channel_outpoint"] == pub_3072_outpoint
                    ),
                    None,
                )
                if entry is None:
                    return None
                entries.append(entry)
            return entries

        endpoint_entries = wait_for_result(
            "opener/acceptor 收录 3072 B 公开 UDT 通道公告",
            _pub_channel_on_endpoints,
            timeout=60,
        )
        for entry in endpoint_entries:
            assert entry["udt_type_script"] == script_3072_public

        assert observer_client.graph_channels({})["channels"] == []
        observer.connect_peer(acceptor)
        wait_for_result(
            "observer 与 acceptor 建连就绪",
            lambda: acceptor.get_pubkey()
            in {p["pubkey"] for p in observer_client.list_peers()["peers"]},
            timeout=30,
        )

        def _observer_synced_with_pub_channel():
            if not observer_client.node_info().get("synced_to_graph"):
                return None
            return next(
                (
                    ch
                    for ch in observer_client.graph_channels({})["channels"]
                    if ch["channel_outpoint"] == pub_3072_outpoint
                ),
                None,
            )

        observer_pub_entry = wait_for_result(
            "空图 observer 完成同步并收录 3072 B 公开 UDT 通道公告",
            _observer_synced_with_pub_channel,
            timeout=60,
        )
        assert observer_pub_entry["udt_type_script"] == script_3072_public

        observe_deadline = time.monotonic() + PRIVATE_ABSENCE_OBSERVE_SECONDS
        while True:
            for client in (opener_client, acceptor_client, observer_client):
                visible_outpoints = {
                    ch["channel_outpoint"]
                    for ch in client.graph_channels({})["channels"]
                }
                assert pub_3072_outpoint in visible_outpoints
                assert visible_outpoints.isdisjoint(private_outpoints), (
                    visible_outpoints,
                    private_outpoints,
                )
            if time.monotonic() >= observe_deadline:
                break
            time.sleep(1)

        # 复查 3073 B 公开拒收在整个流程结束后双端仍无异步落盘残留：
        # include_closed 仅含三条合法通道，only_pending 仅含主动放弃的 3072 B 外部出资对照。
        for client, peer_pubkey in (
            (opener_client, acceptor.get_pubkey()),
            (acceptor_client, opener.get_pubkey()),
        ):
            include_closed_by_peer = client.list_channels(
                {"pubkey": peer_pubkey, "include_closed": True}
            )["channels"]
            include_closed_all = client.list_channels({"include_closed": True})[
                "channels"
            ]
            assert {
                ch["channel_id"] for ch in include_closed_by_peer
            } == established_channel_ids, include_closed_by_peer
            assert {
                ch["channel_id"] for ch in include_closed_all
            } == established_channel_ids, include_closed_all

            only_pending_by_peer = client.list_channels(
                {"pubkey": peer_pubkey, "only_pending": True}
            )["channels"]
            only_pending_all = client.list_channels({"only_pending": True})["channels"]
            assert {ch["channel_id"] for ch in only_pending_by_peer} == {
                ext_channel_id
            }, only_pending_by_peer
            assert {ch["channel_id"] for ch in only_pending_all} == {
                ext_channel_id
            }, only_pending_all

    # TEST-MAP: GOSSIP-BND-02
    def test_v0101_mixed_udt_type_script_size_bounds_and_manual_accept(self):
        """
        1. 部署 always_success 自定义 UDT 合约并启动 V0101_DEV 发起方、CURRENT_DEV 手动接受方与空图 observer，铸造 3072 B 与 3073 B 显式足额 UDT cell。
        2. 由 V0101_DEV 发起公开 3073 B open_channel，断言在 funding_timeout_seconds 到期前即收到新版 TxAbort 拒绝、旧端落盘 Closed/FUNDING_ABORTED 且新版无残留邀约、双端不断连。
        3. 由 V0101_DEV 依次发起私有 3073 B 与公开 3072 B open_channel，并由 CURRENT_DEV 手动 accept_channel 建通道、完成 100 UDT 付款与余额守恒校验。
        4. 连接空图 observer 完成同步并在有界窗口内核对三端公开/私有图可见性，最后复查双端 include_closed 与 only_pending 精确通道集合无残留。
        """
        # 1. 部署自定义 UDT 合约并启动 V0101_DEV 发起方、CURRENT_DEV 手动接受方与独立空图 observer。
        deploy_tx_hash, deploy_index, udt_code_hash = self._deploy_always_success_udt()
        script_3072_public = {
            "code_hash": udt_code_hash,
            "hash_type": "type",
            "args": "0x" + "31" * PUBLIC_UDT_LIMIT_ARGS_BYTES,
        }
        script_3073_public = {
            "code_hash": udt_code_hash,
            "hash_type": "type",
            "args": "0x" + "32" * PUBLIC_UDT_OVER_LIMIT_ARGS_BYTES,
        }
        script_3073_private = {
            "code_hash": udt_code_hash,
            "hash_type": "type",
            "args": "0x" + "33" * PUBLIC_UDT_OVER_LIMIT_ARGS_BYTES,
        }
        assert (
            MOLECULE_SCRIPT_OVERHEAD_BYTES
            + len(bytes.fromhex(script_3072_public["args"][2:]))
            == MAX_PUBLIC_UDT_SCRIPT_BYTES
        )
        assert (
            MOLECULE_SCRIPT_OVERHEAD_BYTES
            + len(bytes.fromhex(script_3073_public["args"][2:]))
            == MAX_PUBLIC_UDT_SCRIPT_BYTES + 1
        )
        assert (
            MOLECULE_SCRIPT_OVERHEAD_BYTES
            + len(bytes.fromhex(script_3073_private["args"][2:]))
            == MAX_PUBLIC_UDT_SCRIPT_BYTES + 1
        )

        v10_opener_key = self.generate_account(20_000)
        rc3_acceptor_key = self.generate_account(20_000)
        observer_key = self.generate_account(1_000)
        for script in (script_3072_public, script_3073_public, script_3073_private):
            self._mint_custom_udt_cell(
                v10_opener_key,
                deploy_tx_hash,
                deploy_index,
                script,
                CUSTOM_UDT_MINT_AMOUNT,
                CUSTOM_UDT_CELL_CAPACITY_CKB,
            )

        # auto_accept_amount 设高于通道出资额，确保接收方必须经手动 accept_channel 接受。
        manual_accept_config = self._build_custom_udt_fiber_config(
            deploy_tx_hash,
            deploy_index,
            udt_code_hash,
            auto_accept_amount=CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT * 10,
        )
        manual_accept_config["fiber_funding_timeout_seconds"] = (
            LONG_FUNDING_TIMEOUT_SECONDS
        )
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        v10_opener = self.start_new_fiber(
            v10_opener_key,
            dict(manual_accept_config),
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        rc3_acceptor = self.start_new_fiber(
            rc3_acceptor_key,
            dict(manual_accept_config),
            fiber_version=FiberConfigPath.CURRENT_DEV,
            env=no_autodial_env,
        )
        observer = self.start_new_fiber(
            observer_key,
            dict(manual_accept_config),
            fiber_version=FiberConfigPath.CURRENT_DEV,
            env=no_autodial_env,
        )
        v10_opener_client = FiberRPCClient(
            v10_opener.get_client().url, try_count=1, timeout=15
        )
        rc3_acceptor_client = FiberRPCClient(
            rc3_acceptor.get_client().url, try_count=1, timeout=15
        )
        observer_client = FiberRPCClient(
            observer.get_client().url, try_count=1, timeout=15
        )
        assert v10_opener_client.node_info()["version"].startswith("0.10.1")
        assert not rc3_acceptor_client.node_info()["version"].startswith("0.10.1")

        v10_opener.connect_peer(rc3_acceptor)
        wait_for_result(
            "V0101_DEV 发起方与 CURRENT_DEV 接收方建连就绪",
            lambda: rc3_acceptor.get_pubkey()
            in {p["pubkey"] for p in v10_opener_client.list_peers()["peers"]}
            and v10_opener.get_pubkey()
            in {p["pubkey"] for p in rc3_acceptor_client.list_peers()["peers"]},
            timeout=30,
        )

        # 2. V0101_DEV 发起公开 3073 B 通道，在 funding_timeout_seconds 到期前即应被新版 TxAbort 拒绝。
        rejected_open = v10_opener_client.open_channel(
            {
                "pubkey": rc3_acceptor.get_pubkey(),
                "funding_amount": hex(CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT),
                "public": True,
                "funding_udt_type_script": script_3073_public,
            }
        )
        rejected_temp_id = rejected_open["temporary_channel_id"]
        assert rejected_temp_id

        def _v10_received_tx_abort():
            if (
                self._find_channel_by_id(
                    v10_opener_client, rejected_temp_id, include_closed=True
                )
                is not None
            ):
                return None
            return next(
                (
                    ch
                    for ch in v10_opener_client.list_channels({"only_pending": True})[
                        "channels"
                    ]
                    if ch["channel_id"] == rejected_temp_id
                ),
                None,
            )

        rejected_record = wait_for_result(
            "V0101_DEV 收到新版 TxAbort 并落盘 Closed/FUNDING_ABORTED",
            _v10_received_tx_abort,
            timeout=30,
        )
        assert rejected_record["state"]["state_name"] == "Closed", rejected_record
        assert "FUNDING_ABORTED" in (
            rejected_record["state"].get("state_flags") or ""
        ), rejected_record
        assert rejected_record["channel_outpoint"] is None, rejected_record
        assert "UDT type script size" in (
            rejected_record.get("failure_detail") or ""
        ), rejected_record

        assert (
            rc3_acceptor_client.list_channels({"include_closed": True})["channels"]
            == []
        )
        assert (
            rc3_acceptor_client.list_channels({"only_pending": True})["channels"] == []
        )
        with pytest.raises(Exception) as reject_accept_exc:
            rc3_acceptor_client.accept_channel(
                {
                    "temporary_channel_id": rejected_temp_id,
                    "funding_amount": "0x0",
                }
            )
        assert "No channel with temp id" in str(reject_accept_exc.value)
        assert rc3_acceptor.get_pubkey() in {
            p["pubkey"] for p in v10_opener_client.list_peers()["peers"]
        }
        assert v10_opener.get_pubkey() in {
            p["pubkey"] for p in rc3_acceptor_client.list_peers()["peers"]
        }

        # 3. 依次由 V0101_DEV 发起私有 3073 B 与公开 3072 B 通道，由 CURRENT_DEV 手动 accept_channel 并完成 100 UDT 付款校验。
        established_channels = []
        for label, udt_script, is_public in (
            ("priv_3073", script_3073_private, False),
            ("pub_3072", script_3072_public, True),
        ):
            open_resp = v10_opener_client.open_channel(
                {
                    "pubkey": rc3_acceptor.get_pubkey(),
                    "funding_amount": hex(CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT),
                    "public": is_public,
                    "funding_udt_type_script": udt_script,
                }
            )
            temp_id = open_resp["temporary_channel_id"]
            assert temp_id

            def _manual_accept(target_temp_id=temp_id):
                try:
                    return rc3_acceptor_client.accept_channel(
                        {
                            "temporary_channel_id": target_temp_id,
                            "funding_amount": "0x0",
                        }
                    )
                except Exception as exc:
                    if "No channel with temp id" in str(exc):
                        return None
                    raise

            accept_resp = wait_for_result(
                f"CURRENT_DEV 手动 accept_channel ({label})",
                _manual_accept,
                timeout=30,
            )
            accepted_channel_id = accept_resp["channel_id"]
            assert accepted_channel_id

            ch_open, ch_acc = self._wait_channel_ready_on_both(
                v10_opener_client, rc3_acceptor_client, udt_script, is_public=is_public
            )
            assert ch_open["channel_id"] == accepted_channel_id
            assert ch_acc["channel_id"] == accepted_channel_id
            outpoint = ch_open["channel_outpoint"]
            assert isinstance(outpoint, str) and outpoint.startswith("0x"), ch_open
            assert ch_acc["channel_outpoint"] == outpoint, (ch_open, ch_acc)

            before_opener_balance = int(ch_open["local_balance"], 16)
            before_acceptor_balance = int(ch_acc["local_balance"], 16)
            invoice = rc3_acceptor_client.new_invoice(
                {
                    "amount": hex(CUSTOM_UDT_PAYMENT_AMOUNT),
                    "currency": "Fibd",
                    "description": f"v0101 mixed manual accept payment ({label})",
                    "expiry": "0xe10",
                    "final_cltv": "0x28",
                    "payment_preimage": self.generate_random_preimage(),
                    "hash_algorithm": "sha256",
                    "udt_type_script": udt_script,
                }
            )
            invoice_payment_hash = invoice["invoice"]["data"]["payment_hash"]
            payment = v10_opener_client.send_payment(
                {"invoice": invoice["invoice_address"]}
            )
            assert payment["payment_hash"] == invoice_payment_hash

            def _wait_mixed_payment_success(target_hash=invoice_payment_hash):
                status_resp = v10_opener_client.get_payment(
                    {"payment_hash": target_hash}
                )
                if status_resp["status"] == "Failed":
                    raise AssertionError(f"UDT 付款失败 ({label}): {status_resp}")
                return status_resp if status_resp["status"] == "Success" else None

            wait_for_result(
                f"{label} 混跑通道 100 UDT 付款完成",
                _wait_mixed_payment_success,
                timeout=60,
            )
            wait_for_result(
                f"{label} 混跑通道收款发票变为 Paid",
                lambda target_hash=invoice_payment_hash: rc3_acceptor_client.get_invoice(
                    {"payment_hash": target_hash}
                )[
                    "status"
                ]
                == "Paid",
                timeout=60,
            )

            after_open = self._find_channel_by_id(
                v10_opener_client, accepted_channel_id
            )
            after_acc = self._find_channel_by_id(
                rc3_acceptor_client, accepted_channel_id
            )
            assert after_open is not None and after_acc is not None
            assert (
                before_opener_balance - int(after_open["local_balance"], 16)
                == CUSTOM_UDT_PAYMENT_AMOUNT
            )
            assert (
                int(after_acc["local_balance"], 16) - before_acceptor_balance
                == CUSTOM_UDT_PAYMENT_AMOUNT
            )
            assert after_open["pending_tlcs"] == []
            assert after_acc["pending_tlcs"] == []
            established_channels.append((label, accepted_channel_id, outpoint))

        # 4. 连接空图 observer 完成同步，在有界窗口内复核公开/私有图可见性及双端精确通道集合无残留。
        established_channel_ids = {
            channel_id for _, channel_id, _ in established_channels
        }
        outpoints_by_label = {label: op for label, _, op in established_channels}
        assert len(set(outpoints_by_label.values())) == 2, outpoints_by_label
        pub_3072_outpoint = outpoints_by_label["pub_3072"]
        priv_3073_outpoint = outpoints_by_label["priv_3073"]

        def _mixed_pub_on_endpoints():
            entries = []
            for client in (v10_opener_client, rc3_acceptor_client):
                entry = next(
                    (
                        ch
                        for ch in client.graph_channels({})["channels"]
                        if ch["channel_outpoint"] == pub_3072_outpoint
                    ),
                    None,
                )
                if entry is None:
                    return None
                entries.append(entry)
            return entries

        for entry in wait_for_result(
            "V0101_DEV 与 CURRENT_DEV 收录 3072 B 公开 UDT 通道公告",
            _mixed_pub_on_endpoints,
            timeout=60,
        ):
            assert entry["udt_type_script"] == script_3072_public

        assert observer_client.graph_channels({})["channels"] == []
        observer.connect_peer(rc3_acceptor)
        wait_for_result(
            "observer 与 CURRENT_DEV 接收方建连就绪",
            lambda: rc3_acceptor.get_pubkey()
            in {p["pubkey"] for p in observer_client.list_peers()["peers"]},
            timeout=30,
        )

        def _observer_synced_mixed_pub():
            if not observer_client.node_info().get("synced_to_graph"):
                return None
            return next(
                (
                    ch
                    for ch in observer_client.graph_channels({})["channels"]
                    if ch["channel_outpoint"] == pub_3072_outpoint
                ),
                None,
            )

        observer_pub_entry = wait_for_result(
            "空图 observer 完成同步并收录 3072 B 公开 UDT 通道公告",
            _observer_synced_mixed_pub,
            timeout=60,
        )
        assert observer_pub_entry["udt_type_script"] == script_3072_public

        observe_deadline = time.monotonic() + PRIVATE_ABSENCE_OBSERVE_SECONDS
        while True:
            for client in (v10_opener_client, rc3_acceptor_client, observer_client):
                visible_outpoints = {
                    ch["channel_outpoint"]
                    for ch in client.graph_channels({})["channels"]
                }
                assert pub_3072_outpoint in visible_outpoints
                assert priv_3073_outpoint not in visible_outpoints, visible_outpoints
            if time.monotonic() >= observe_deadline:
                break
            time.sleep(1)

        for client, peer_pubkey, expected_pending_ids in (
            (v10_opener_client, rc3_acceptor.get_pubkey(), {rejected_temp_id}),
            (rc3_acceptor_client, v10_opener.get_pubkey(), set()),
        ):
            include_closed_by_peer = client.list_channels(
                {"pubkey": peer_pubkey, "include_closed": True}
            )["channels"]
            include_closed_all = client.list_channels({"include_closed": True})[
                "channels"
            ]
            assert {
                ch["channel_id"] for ch in include_closed_by_peer
            } == established_channel_ids, include_closed_by_peer
            assert {
                ch["channel_id"] for ch in include_closed_all
            } == established_channel_ids, include_closed_all

            only_pending_by_peer = client.list_channels(
                {"pubkey": peer_pubkey, "only_pending": True}
            )["channels"]
            only_pending_all = client.list_channels({"only_pending": True})["channels"]
            assert {
                ch["channel_id"] for ch in only_pending_by_peer
            } == expected_pending_ids, only_pending_by_peer
            assert {
                ch["channel_id"] for ch in only_pending_all
            } == expected_pending_ids, only_pending_all

    # TEST-MAP: GOSSIP-BND-07
    def test_v0101_oversized_public_udt_channel_announcement_rejected_on_active_sync(
        self,
    ):
        """
        1. 部署 always_success 自定义 UDT 合约并为 V0101_DEV 铸造 args=4000 B（script=4053 B，外层 ChannelAnnouncement=4487 B）显式足额 UDT cell。
        2. 两台 V0101_DEV（v10_a、v10_b，关闭出站被动同步与自动拨号）开通该真实公开 UDT 通道，核对资金 cell 为 live、双端 ChannelReady 且公告已进入 v10_a 图库。
        3. 启动 trace 日志的 CURRENT_DEV observer（active=1, outbound_passive=0）仅连 v10_a 触发纯主动同步。
        4. 断言 observer 按 InvalidBroadcastMessage 封禁断开 v10_a、日志同时记录针对 v10_a 的 WARN 违规与 TRACE MessageTooLarge(4487, 4096)、observer 图库不收录该通道，且 v10_a/v10_b 原通道保持 ChannelReady。
        """
        # 1. 部署自定义 UDT 合约并铸造 args=4000 B（外层 ChannelAnnouncement=4487 B > 4096 B）显式足额 UDT cell。
        deploy_tx_hash, deploy_index, udt_code_hash = self._deploy_always_success_udt()
        script_4053 = {
            "code_hash": udt_code_hash,
            "hash_type": "type",
            "args": "0x" + "44" * OVERSIZED_CA_ARGS_BYTES,
        }
        assert (
            MOLECULE_SCRIPT_OVERHEAD_BYTES + len(bytes.fromhex(script_4053["args"][2:]))
            == OVERSIZED_CA_SCRIPT_BYTES
        )
        assert OVERSIZED_CA_OUTER_BYTES == 4487
        assert OVERSIZED_CA_OUTER_BYTES > MAX_ANNOUNCEMENT_BYTES

        v10_a_key = self.generate_account(20_000)
        v10_b_key = self.generate_account(20_000)
        observer_key = self.generate_account(1_000)
        self._mint_custom_udt_cell(
            v10_a_key,
            deploy_tx_hash,
            deploy_index,
            script_4053,
            CUSTOM_UDT_MINT_AMOUNT,
            OVERSIZED_CA_UDT_CELL_CAPACITY_CKB,
        )

        # 2. 两台 V0101_DEV 开通真实公开 4487 B UDT 通道，核对链上 funding cell live 及 v10_a 入图。
        v10_config = self._build_custom_udt_fiber_config(
            deploy_tx_hash,
            deploy_index,
            udt_code_hash,
            auto_accept_amount=CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT,
        )
        v10_config[
            "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers"
        ] = 0
        no_autodial_env = {"FIBER_MIN_OUTBOUND_PEERS": "0"}
        v10_a = self.start_new_fiber(
            v10_a_key,
            dict(v10_config),
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        v10_b = self.start_new_fiber(
            v10_b_key,
            dict(v10_config),
            fiber_version=FiberConfigPath.V0101_DEV,
            env=no_autodial_env,
        )
        v10_a_client = FiberRPCClient(v10_a.get_client().url, try_count=1, timeout=15)
        v10_b_client = FiberRPCClient(v10_b.get_client().url, try_count=1, timeout=15)
        assert v10_a_client.node_info()["version"].startswith("0.10.1")
        assert v10_b_client.node_info()["version"].startswith("0.10.1")

        v10_a.connect_peer(v10_b)
        wait_for_result(
            "v10_a 与 v10_b 建连就绪",
            lambda: v10_b.get_pubkey()
            in {p["pubkey"] for p in v10_a_client.list_peers()["peers"]}
            and v10_a.get_pubkey()
            in {p["pubkey"] for p in v10_b_client.list_peers()["peers"]},
            timeout=30,
        )

        v10_a_client.open_channel(
            {
                "pubkey": v10_b.get_pubkey(),
                "funding_amount": hex(CUSTOM_UDT_CHANNEL_FUNDING_AMOUNT),
                "public": True,
                "funding_udt_type_script": script_4053,
            }
        )
        ch_a, ch_b = self._wait_channel_ready_on_both(
            v10_a_client, v10_b_client, script_4053, is_public=True
        )
        channel_id = ch_a["channel_id"]
        outpoint = ch_a["channel_outpoint"]
        assert isinstance(outpoint, str) and outpoint.startswith("0x"), ch_a
        assert ch_b["channel_outpoint"] == outpoint, (ch_a, ch_b)

        raw_outpoint = bytes.fromhex(outpoint[2:])
        assert len(raw_outpoint) == 36, outpoint
        funding_tx_hash = "0x" + raw_outpoint[:32].hex()
        funding_index = hex(int.from_bytes(raw_outpoint[32:], "little"))
        live_cell = self.node.getClient().get_live_cell(
            funding_index, funding_tx_hash, with_data=False
        )
        assert live_cell["status"] == "live", live_cell

        v10_a_graph_entry = wait_for_result(
            "v10_a 图库收录 4487 B 公开 UDT 通道公告",
            lambda: next(
                (
                    ch
                    for ch in v10_a_client.graph_channels({})["channels"]
                    if ch["channel_outpoint"] == outpoint
                ),
                None,
            ),
            timeout=60,
        )
        assert v10_a_graph_entry["udt_type_script"] == script_4053

        # 3. 启动 trace 日志的 CURRENT_DEV observer（纯主动同步），仅连 v10_a。
        observer_config = dict(v10_config)
        observer_config["fiber_gossip_network_num_targeted_active_syncing_peers"] = 1
        observer_config[
            "fiber_gossip_network_num_targeted_outbound_passive_syncing_peers"
        ] = 0
        saved_log_level = self.fnn_log_level
        self.fnn_log_level = "trace"
        try:
            observer = self.start_new_fiber(
                observer_key,
                observer_config,
                fiber_version=FiberConfigPath.CURRENT_DEV,
                env=no_autodial_env,
            )
        finally:
            self.fnn_log_level = saved_log_level
        observer_client = FiberRPCClient(
            observer.get_client().url, try_count=1, timeout=15
        )
        assert observer_client.list_peers()["peers"] == []
        assert observer_client.graph_channels({})["channels"] == []

        observer_log_path = Path(observer.tmp_path) / "node.log"
        log_offset = observer_log_path.stat().st_size
        v10_a_pubkey = v10_a.get_pubkey()
        v10_a_pubkey_bare = (
            v10_a_pubkey[2:] if v10_a_pubkey.startswith("0x") else v10_a_pubkey
        )

        observer.connect_peer(v10_a)

        # 4. 断言 observer 拒收超限通道公告并封禁断开 v10_a，日志同时含 WARN 与 TRACE 归因，且 v10_a/v10_b 原通道保持 ChannelReady。
        def _rejected_and_disconnected():
            with observer_log_path.open("rb") as log_file:
                log_file.seek(log_offset)
                window_text = ANSI_ESCAPE_RE.sub(
                    "", log_file.read().decode(errors="replace")
                )
            lines = window_text.splitlines()
            has_warn = any(
                "WARN" in line
                and "Malicious gossip peer found" in line
                and v10_a_pubkey_bare in line
                and "InvalidBroadcastMessage" in line
                for line in lines
            )
            has_trace = any(
                "TRACE" in line
                and "Failed to save message" in line
                and "ChannelAnnouncement" in line
                and f"MessageTooLarge({OVERSIZED_CA_OUTER_BYTES}, {MAX_ANNOUNCEMENT_BYTES})"
                in line
                for line in lines
            )
            observer_peers = {
                p["pubkey"] for p in observer_client.list_peers()["peers"]
            }
            v10_a_peers = {p["pubkey"] for p in v10_a_client.list_peers()["peers"]}
            if (
                has_warn
                and has_trace
                and v10_a_pubkey not in observer_peers
                and observer.get_pubkey() not in v10_a_peers
            ):
                return window_text
            return None

        wait_for_result(
            "observer 主动同步拒收 4487 B 公开通道公告并封禁断开 v10_a",
            _rejected_and_disconnected,
            timeout=60,
        )
        assert observer_client.list_peers()["peers"] == []
        assert observer_client.graph_channels({})["channels"] == []

        ch_a_after = self._find_channel_by_id(v10_a_client, channel_id)
        ch_b_after = self._find_channel_by_id(v10_b_client, channel_id)
        assert ch_a_after is not None and ch_b_after is not None
        assert ch_a_after["state"]["state_name"] == "ChannelReady", ch_a_after
        assert ch_b_after["state"]["state_name"] == "ChannelReady", ch_b_after
        assert v10_b.get_pubkey() in {
            p["pubkey"] for p in v10_a_client.list_peers()["peers"]
        }
        assert v10_a.get_pubkey() in {
            p["pubkey"] for p in v10_b_client.list_peers()["peers"]
        }
