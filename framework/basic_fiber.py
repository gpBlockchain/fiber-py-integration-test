from framework.basic import CkbTest
from pathlib import Path
import shutil
import socket

from framework.config import DEFAULT_MIN_DEPOSIT_CKB
from framework.helper.udt_contract import UdtContract, issue_udt_tx
from framework.test_fiber import Fiber, FiberConfigPath
from framework.cluster_clock import ClusterClock
from framework.util import generate_account_privakey, get_project_root
from framework.util import run_command
import time
import random
from datetime import datetime, timedelta
from framework.util import to_int_from_big_uint128_le, change_time
import logging
import os
import subprocess
import framework.config as framework_config

# FIBER_TAR_GZ = "ckb-py-integration-test/source/fiber/data.fiber.tar.gz"
XUDT_TX_HASH = "0x03c4475655a46dc4984c49fce03316f80bf666236bd95118112731082758d686"
XUDT_CODE_HASH = "0x102583443ba6cfe5a3ac268bbb4475fb63eb497dce077f126ad3b148d4f4f8f8"
COMMIT_LOCK_CODE_HASH = (
    "0xf3775d5328de71717f2c5614fa06b9b93c48b7d90c1e135c0812c74ee3126453"
)
COMMIT_LOCK_ARGS = "0x082d30abbb75c3db217a78eee4f3e0d5a46c90b56c11dec77f3060319f323808"
TYPE_CONTRACT_CODE_HASH = (
    "0x00000000000000000000000000000000000000000000000000545950455f4944"
)


class FiberTest(CkbTest):
    # deploy
    new_fibers: [Fiber] = []
    fibers: [Fiber] = []
    fiber1: Fiber
    fiber2: Fiber
    debug = False
    first_debug = False
    fiber_version = FiberConfigPath.CURRENT_DEV
    logger = logging.getLogger(__name__)
    start_fiber_config = {}
    fnn_log_level = "debug"
    beginNum = "0x0"
    node: CkbTest.CkbNode
    # Override these in a suite that must run beside another local devnet.
    tmp_path_name = None
    ckb_rpc_port = 8114
    ckb_p2p_port = 8125
    fiber1_rpc_port = 8228
    fiber1_p2p_port = 8227
    fiber2_rpc_port = 8229
    fiber2_p2p_port = 8230
    extra_mock_fiber_rpc_port = 8251
    extra_mock_fiber_p2p_port = 8302
    extra_fiber_rpc_port = 8251
    extra_fiber_p2p_port = 8402
    # Set this to an absolute libfaketime path in a dedicated time-sensitive
    # suite. Ordinary FiberTest suites keep their existing real-time behavior.
    virtual_clock_library = None
    virtual_clock_timestamp_file = None
    virtual_clock_reuse = False

    @classmethod
    def setup_class(cls):
        """
        部署一个ckb 节点
        启动 ckb 节点

        Returns:

        """
        cls.cluster_clock = (
            ClusterClock(
                cls.virtual_clock_library,
                timestamp_file=cls.virtual_clock_timestamp_file,
                reuse=cls.virtual_clock_reuse,
            )
            if cls.virtual_clock_library is not None
            else None
        )
        cls._original_tmp_path_name = framework_config.TMP_PATH
        cls.node = None
        try:
            if cls.tmp_path_name is not None:
                framework_config.TMP_PATH = cls.tmp_path_name

            global ACCOUNT_PRIVATE_KEY_INDEX
            ACCOUNT_PRIVATE_KEY_INDEX = 0
            cls.account1_private_key = cls.Config.ACCOUNT_PRIVATE_1
            cls.account2_private_key = cls.Config.ACCOUNT_PRIVATE_2
            cls.account1 = cls.Ckb_cli.util_key_info_by_private_key(
                cls.account1_private_key
            )
            cls.account2 = cls.Ckb_cli.util_key_info_by_private_key(
                cls.account2_private_key
            )
            cls.node = cls.CkbNode.init_dev_by_port(
                cls.CkbNodeConfigPath.CURRENT_TEST,
                "contract/node",
                cls.ckb_rpc_port,
                cls.ckb_p2p_port,
            )
            cls.node.virtual_clock = cls.cluster_clock
            cls._setup_ckb()
        except Exception:
            if not cls.debug and not cls.first_debug:
                cls._cleanup_ckb_class_resources(suppress_errors=True)
            raise

    @classmethod
    def _setup_ckb(cls):
        if cls.debug:
            if check_port(cls.ckb_rpc_port):
                cls.logger.debug("=====不是第一次启动=====")
                return
            cls.debug = False
            cls.logger.debug("====debug====第一次启动=")
            cls.first_debug = True

        cls.node.prepare()
        tar_file(
            f"{get_project_root()}/source/fiber/data.2026.0929.tar.gz", cls.node.ckb_dir
        )
        cls.node.start()
        cls.node.getClient().get_consensus()

    def setup_method(self, method):
        """
        启动2个fiber
        给 fiber1 充值udt 金额
        连接2个fiber
        Args:
            method:

        Returns:

        """
        print("setup_method")
        self.did_pass = None
        self.beginNum = hex(self.node.getClient().get_tip_block_number())
        self.fibers = []
        self.new_fibers = []
        self.fiber1 = Fiber.init_by_port(
            self.fiber_version,
            self.account1_private_key,
            "fiber/node1",
            str(self.fiber1_rpc_port),
            str(self.fiber1_p2p_port),
        )
        self.fiber2 = Fiber.init_by_port(
            self.fiber_version,
            self.account2_private_key,
            "fiber/node2",
            str(self.fiber2_rpc_port),
            str(self.fiber2_p2p_port),
        )
        if self.cluster_clock is not None:
            self.cluster_clock.apply_to_env(self.fiber1.extra_env)
            self.cluster_clock.apply_to_env(self.fiber2.extra_env)
        self.fibers.append(self.fiber1)
        self.fibers.append(self.fiber2)
        #
        self.udtContract = UdtContract(XUDT_TX_HASH, 0)
        #
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()

        if self.debug:
            return
            # # issue
        miner_started = False
        started_fibers = []
        try:
            self.node.getClient().clear_tx_pool()
            for i in range(5):
                self.Miner.miner_with_version(self.node, "0x0")
            tx_hash = issue_udt_tx(
                self.udtContract,
                self.node.rpcUrl,
                self.fiber1.account_private,
                self.fiber1.account_private,
                1000 * 100000000,
            )
            self.Miner.miner_until_tx_committed(self.node, tx_hash)
            self.node.start_miner()
            miner_started = True
            # deploy fiber
            # start 2 fiber with xudt
            update_config = {
                "ckb_rpc_url": self.node.rpcUrl,
                "ckb_udt_whitelist": True,
                "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                    deploy_hash, deploy_index, True, self.node.rpcUrl
                ),
                "xudt_cell_deps_tx_hash": deploy_hash,
                "xudt_cell_deps_index": deploy_index,
            }
            update_config.update(self.start_fiber_config)

            self.fiber1.prepare(update_config=update_config)
            started_fibers.append(self.fiber1)
            self.fiber1.start(fnn_log_level=self.fnn_log_level)

            self.fiber2.prepare(update_config=update_config)
            started_fibers.append(self.fiber2)
            self.fiber2.start(fnn_log_level=self.fnn_log_level)
            before_balance1 = self.Ckb_cli.wallet_get_capacity(
                self.account1["address"]["testnet"], api_url=self.node.getClient().url
            )
            self.logger.debug(f"before_balance1:{before_balance1}")
            self.fiber1.connect_peer(self.fiber2)
            time.sleep(1)
            self.logger.debug(f"\nSetting up method:{method.__name__}")
        except Exception:
            if not self.debug and not self.first_debug:
                self._cleanup_fibers(
                    started_fibers,
                    clean_dirs=self.fibers,
                    suppress_errors=True,
                )
                if miner_started:
                    try:
                        self.node.stop_miner()
                    except Exception as err:
                        self.logger.error("setup_method stop_miner failed: %s", err)
            raise

    @classmethod
    def _cleanup_fibers(
        cls,
        fibers,
        *,
        graceful=False,
        clean_dirs=None,
        suppress_errors=False,
    ):
        errors = []
        cleaned = set()
        for fiber in fibers:
            try:
                if os.environ.get("FIBER_COVERAGE_RUN") and isinstance(fiber, Fiber):
                    fiber.stop_after_test()
                elif graceful:
                    fiber.stop()
                else:
                    fiber.force_stop()
            except Exception as err:
                errors.append((fiber, "stop", err))
            try:
                fiber.clean()
                cleaned.add(id(fiber))
            except Exception as err:
                errors.append((fiber, "clean", err))
        for fiber in clean_dirs or ():
            if id(fiber) in cleaned:
                continue
            try:
                fiber.clean()
            except Exception as err:
                errors.append((fiber, "clean", err))
        if errors:
            details = "; ".join(
                f"{getattr(f, 'tmp_path', f)}.{action}: {err}"
                for f, action, err in errors
            )
            if suppress_errors:
                cls.logger.error("Fiber cleanup failed: %s", details)
                return
            raise RuntimeError(f"Fiber cleanup failed: {details}") from errors[0][2]

    @classmethod
    def _cleanup_ckb_class_resources(cls, *, suppress_errors=False):
        errors = []
        node = getattr(cls, "node", None)
        try:
            if node is not None:
                for action in ("stop", "clean"):
                    try:
                        getattr(node, action)()
                    except Exception as err:
                        errors.append((f"CKB.{action}", err))
        finally:
            if cls.tmp_path_name is not None and hasattr(
                cls, "_original_tmp_path_name"
            ):
                framework_config.TMP_PATH = cls._original_tmp_path_name
            cluster_clock = getattr(cls, "cluster_clock", None)
            if cluster_clock is not None:
                try:
                    cluster_clock.close()
                except Exception as err:
                    errors.append(("ClusterClock.close", err))
        if errors:
            details = "; ".join(f"{name}: {err}" for name, err in errors)
            if suppress_errors:
                cls.logger.error("CKB class cleanup failed: %s", details)
                return
            raise RuntimeError(f"CKB class cleanup failed: {details}") from errors[0][1]

    def teardown_method(self, method):
        if self.debug:
            return
        if self.first_debug:
            return
        super().teardown_method(method)
        self._cleanup_fibers(self.fibers)

    @classmethod
    def teardown_class(cls):
        if cls.debug or cls.first_debug:
            if cls.tmp_path_name is not None and hasattr(
                cls, "_original_tmp_path_name"
            ):
                framework_config.TMP_PATH = cls._original_tmp_path_name
            if getattr(cls, "cluster_clock", None) is not None:
                cls.cluster_clock.close()
            return
        cls._cleanup_ckb_class_resources()

    def faucet(
        self,
        account_private_key,
        ckb_balance,
        udt_owner_private_key=None,
        udt_balance=1000 * 1000000000,
    ):
        if ckb_balance > 60:
            account = self.Ckb_cli.util_key_info_by_private_key(account_private_key)
            tx_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                self.Config.ACCOUNT_PRIVATE_1,
                account["address"]["testnet"],
                ckb_balance,
                self.node.rpcUrl,
                3000,
            )
            self.Miner.miner_until_tx_committed(self.node, tx_hash, True)

        if udt_owner_private_key is None:
            return account_private_key
        tx_hash = issue_udt_tx(
            self.udtContract,
            self.node.rpcUrl,
            udt_owner_private_key,
            account_private_key,
            udt_balance,
        )
        self.Miner.miner_until_tx_committed(self.node, tx_hash, True)

    def generate_account(
        self, ckb_balance, udt_owner_private_key=None, udt_balance=1000 * 1000000000
    ):
        # error
        # if self.debug:
        #     raise Exception("debug not support generate_account")
        account_private_key = generate_account_privakey()
        self.faucet(
            account_private_key, ckb_balance, udt_owner_private_key, udt_balance
        )
        return account_private_key

    def start_new_mock_fiber(
        self,
        account_private_key,
        config=None,
        fiber_version=fiber_version,
    ):
        i = len(self.new_fibers)
        fiber = Fiber.init_by_port(
            fiber_version,
            account_private_key,
            f"fiber/node{3 + i}",
            str(self.extra_mock_fiber_rpc_port + i),
            str(self.extra_mock_fiber_p2p_port + i),
        )
        fiber.read_ckb_key()
        self.new_fibers.append(fiber)
        self.fibers.append(fiber)
        return fiber

    def start_new_fiber(
        self,
        account_private_key,
        config=None,
        fiber_version=FiberConfigPath.CURRENT_DEV,
        env=None,
        *,
        startup_timeout=300,
    ):
        if self.debug:
            self.logger.debug("=================start  mock fiber ==================")
            return self.start_new_mock_fiber(account_private_key, config)
        update_config = config
        if config is None:
            deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
            update_config = {
                "ckb_rpc_url": self.node.rpcUrl,
                "ckb_udt_whitelist": True,
                "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                    deploy_hash, deploy_index, True, self.node.rpcUrl
                ),
                "xudt_cell_deps_tx_hash": deploy_hash,
                "xudt_cell_deps_index": deploy_index,
            }
        update_config.update(self.start_fiber_config)

        i = len(self.new_fibers)
        # start fiber3
        fiber = Fiber.init_by_port(
            fiber_version,
            account_private_key,
            f"fiber/node{3 + i}",
            str(self.extra_fiber_rpc_port + i),
            str(self.extra_fiber_p2p_port + i),
        )
        self.fibers.append(fiber)
        self.new_fibers.append(fiber)
        fiber.extra_env = dict(env or {})
        if self.cluster_clock is not None:
            self.cluster_clock.apply_to_env(fiber.extra_env)
        fiber.prepare(update_config=update_config)
        fiber.start(fnn_log_level=self.fnn_log_level, timeout=startup_timeout)
        return fiber

    def restore_fiber_from_backup(
        self,
        fiber,
        backup_path,
        key_backup_dir,
        timeout=120,
        *,
        preserve_stopped_dir=None,
    ):
        """停机保留密钥，用 CLI 恢复；需要切回最新账本时保留停机原目录。"""
        key_backup_dir = Path(key_backup_dir)
        key_backup_dir.mkdir(parents=True)
        fiber.stop()
        if preserve_stopped_dir is not None:
            shutil.copytree(fiber.tmp_path, preserve_stopped_dir)
        for key in ("fiber/sk", "ckb/key"):
            shutil.move(
                Path(fiber.tmp_path) / key,
                key_backup_dir / key.replace("/", "-"),
            )
        result = subprocess.run(
            [
                Path(get_project_root()) / fiber.fiber_config_enum.fiber_bin_path,
                "-c",
                fiber.fiber_config_path,
                "-d",
                fiber.tmp_path,
                "--restore",
                str(backup_path),
            ],
            env={**os.environ, "FIBER_SECRET_KEY_PASSWORD": "password0"},
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        fiber.start(timeout=timeout)

    def wait_for_node_info_counts(
        self, client, channel_count, pending_channel_count=None, timeout=120
    ):
        """Wait for actor counts, independently of persisted channel states.

        Closed channels may still have actors, especially during force-close
        settlement. Only expect zero once actor cleanup is expected to finish.
        """
        expected = {"channel_count": channel_count}
        if pending_channel_count is not None:
            expected["pending_channel_count"] = pending_channel_count
        deadline = time.monotonic() + timeout
        while True:
            node_info = client.node_info()
            if all(int(node_info[key], 16) == value for key, value in expected.items()):
                return node_info
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for node_info counts {expected}; "
                    f"last node_info: {node_info}"
                )
            time.sleep(min(1, remaining))

    def wait_for_channel_state(
        self,
        client,
        pubkey,
        expected_state,
        timeout=120,
        include_closed=False,
        channel_id=None,
    ):
        """Wait for a channel to reach a specific state.
        1. NEGOTIATING_FUNDING
        2. CHANNEL_READY
        3. CLOSED

        """
        for _ in range(timeout):
            channels = client.list_channels(
                {"pubkey": pubkey, "include_closed": include_closed}
            )
            if len(channels["channels"]) == 0:
                time.sleep(1)
                continue
            idx = 0
            if channel_id is not None:
                found_channel = False
                for i in range(len(channels["channels"])):
                    print("channel_id:", channel_id)
                    if channels["channels"][i]["channel_id"] == channel_id:
                        idx = i
                        found_channel = True
                        break
                if not found_channel:
                    self.logger.debug(
                        f"Waiting for channel id {channel_id}, current channels: {channels['channels']}"
                    )
                    time.sleep(1)
                    continue
            if type(expected_state) == str:
                if channels["channels"][idx]["state"]["state_name"] == expected_state:
                    self.logger.debug(
                        f"Channel reached expected state: {expected_state}"
                    )
                    # todo wait broading
                    time.sleep(1)
                    return channels["channels"][idx]["channel_id"]
            if type(expected_state) == dict:
                if channels["channels"][idx]["state"] == expected_state:
                    self.logger.debug(
                        f"Channel reached expected state: {expected_state}"
                    )
                    # todo wait broading
                    time.sleep(1)
                    return channels["channels"][idx]["channel_id"]
            self.logger.debug(
                f"Waiting for channel state: {expected_state}, current state: {channels['channels'][0]['state']}"
            )
            time.sleep(1)
        raise TimeoutError(
            f"Channel did not reach state {expected_state} within timeout period."
        )

    def wait_for_new_channel_state(
        self,
        client,
        pubkey,
        expected_state,
        existing_channel_ids,
        timeout=180,
    ):
        for _ in range(timeout):
            channels = client.list_channels({"pubkey": pubkey})
            for channel in channels["channels"]:
                channel_id = channel["channel_id"]
                if channel_id in existing_channel_ids:
                    continue
                if channel["state"]["state_name"] == expected_state:
                    time.sleep(1)
                    return channel_id
            time.sleep(1)
        channels = client.list_channels({"pubkey": pubkey})
        raise TimeoutError(
            f"New channel did not reach state {expected_state} within timeout period. "
            f"existing={existing_channel_ids}, current={channels['channels']}"
        )

    def get_account_udt_script(self, account_private_key):
        account1 = self.Ckb_cli.util_key_info_by_private_key(account_private_key)
        return {
            "code_hash": self.udtContract.get_code_hash(True, self.node.rpcUrl),
            "hash_type": "type",
            "args": self.udtContract.get_owner_arg_by_lock_arg(account1["lock_arg"]),
        }

    def open_channel(
        self,
        fiber1: Fiber,
        fiber2: Fiber,
        fiber1_balance,
        fiber2_balance,
        fiber1_fee=1000,
        fiber2_fee=1000,
        udt=None,
        other_config={},
    ):
        fiber1.connect_peer(fiber2)
        existing_channel_ids = {
            channel["channel_id"]
            for channel in fiber1.get_client().list_channels(
                {"pubkey": fiber2.get_pubkey()}
            )["channels"]
        }
        if fiber1_balance <= int(
            fiber2.get_client().node_info()[
                "open_channel_auto_accept_min_ckb_funding_amount"
            ],
            16,
        ):
            open_channel_config = {
                "pubkey": fiber2.get_pubkey(),
                "funding_amount": hex(fiber1_balance + DEFAULT_MIN_DEPOSIT_CKB),
                "tlc_fee_proportional_millionths": hex(fiber1_fee),
                "public": True,
            }
            open_channel_config.update(other_config)
            temporary_channel = fiber1.get_client().open_channel(open_channel_config)
            time.sleep(1)
            fiber2.get_client().accept_channel(
                {
                    "temporary_channel_id": temporary_channel["temporary_channel_id"],
                    "funding_amount": hex(fiber2_balance + DEFAULT_MIN_DEPOSIT_CKB),
                    "tlc_fee_proportional_millionths": hex(fiber2_fee),
                }
            )
            channel_id = self.wait_for_new_channel_state(
                fiber1.get_client(),
                fiber2.get_pubkey(),
                "ChannelReady",
                existing_channel_ids,
            )
            return channel_id
        open_channel_config = {
            "pubkey": fiber2.get_pubkey(),
            "funding_amount": hex(
                fiber1_balance + fiber2_balance + DEFAULT_MIN_DEPOSIT_CKB
            ),
            "tlc_fee_proportional_millionths": hex(fiber1_fee),
            "public": True,
            "funding_udt_type_script": udt,
        }
        open_channel_config.update(other_config)
        fiber1.get_client().open_channel(open_channel_config)
        channel_id = self.wait_for_new_channel_state(
            fiber1.get_client(),
            fiber2.get_pubkey(),
            "ChannelReady",
            existing_channel_ids,
        )
        channels = fiber1.get_client().list_channels({"pubkey": fiber2.get_pubkey()})
        # payment = fiber1.get_client().send_payment(
        #     {
        #         "target_pubkey": fiber2.get_client().node_info()["pubkey"],
        #         "amount": hex(fiber2_balance),
        #         "keysend": True,
        #     }
        # )
        if fiber2_balance != 0:
            self.send_payment(fiber1, fiber2, fiber2_balance, True, udt, 10)
            # 初始余额分配完成后再返回；Payment Success 可能早于通道账本更新。
            for fiber in (fiber1, fiber2):
                self.wait_channel_tlcs_settled(fiber, channel_id)
        if fiber2_fee != 1000:
            fiber2.get_client().update_channel(
                {
                    "channel_id": channels["channels"][0]["channel_id"],
                    "tlc_fee_proportional_millionths": hex(fiber2_fee),
                }
            )
        # self.wait_payment_state(fiber1, payment["payment_hash"], "Success")
        # channels = fiber1.get_client().list_channels({"pubkey": fiber2.get_pubkey()})
        # assert channels["channels"][0]["local_balance"] == hex(fiber1_balance)
        # assert channels["channels"][0]["remote_balance"] == hex(fiber2_balance)
        return channel_id

    def send_invoice_payment(
        self,
        fiber1,
        fiber2,
        amount,
        wait=True,
        udt=None,
        try_count=5,
        other_options={"allow_mpp": True},
    ):
        # "allow_atomic_mpp":True
        invoice_params = {
            "amount": hex(amount),
            "currency": "Fibd",
            "description": "test invoice generated by node2",
            "payment_preimage": self.generate_random_preimage(),
            "hash_algorithm": "sha256",
            "udt_type_script": udt,
        }
        invoice_params.update(other_options)
        if "allow_atomic_mpp" in invoice_params:
            del invoice_params["payment_preimage"]
        invoice = fiber2.get_client().new_invoice(invoice_params)
        for i in range(try_count):
            # payment = fiber1.get_client().send_payment(
            #     {
            #         "invoice": invoice["invoice_address"],
            #         "allow_self_payment": True,
            #         "dry_run": True,
            #         "max_parts":"0x40",
            #     }
            # )
            try:
                send_payment_params = {
                    "invoice": invoice["invoice_address"],
                    "allow_self_payment": True,
                    "max_parts": hex(12),
                    "max_fee_rate": hex(1000000000000000),
                }
                if "allow_atomic_mpp" in invoice_params:
                    send_payment_params["amp"] = True
                payment = fiber1.get_client().send_payment(send_payment_params)
                if wait:
                    self.wait_payment_state(fiber1, payment["payment_hash"], "Success")
                return payment["payment_hash"]
            except Exception as e:
                time.sleep(1)
                continue
        send_payment_params = {
            "invoice": invoice["invoice_address"],
            "allow_self_payment": True,
            "max_parts": hex(12),
            "max_fee_rate": hex(1000000000000000),
        }
        if "allow_atomic_mpp" in invoice_params:
            send_payment_params["amp"] = True
        payment = fiber1.get_client().send_payment(send_payment_params)
        if wait:
            self.wait_payment_state(fiber1, payment["payment_hash"], "Success")
        return payment["payment_hash"]

    def send_payment(self, fiber1, fiber2, amount, wait=True, udt=None, try_count=5):
        for i in range(try_count):
            try:
                payment = fiber1.get_client().send_payment(
                    {
                        "target_pubkey": fiber2.get_client().node_info()["pubkey"],
                        "amount": hex(amount),
                        "keysend": True,
                        "allow_self_payment": True,
                        "udt_type_script": udt,
                        "max_fee_rate": hex(1000000000000000),
                        # "final_tlc_expiry_delta": hex(120960000),
                    }
                )
                if wait:
                    self.wait_payment_state(
                        fiber1, payment["payment_hash"], "Success", 600, 0.1
                    )
                return payment["payment_hash"]
            except Exception as e:
                time.sleep(1)
                continue
        payment = fiber1.get_client().send_payment(
            {
                "target_pubkey": fiber2.get_client().node_info()["pubkey"],
                "amount": hex(amount),
                "keysend": True,
                "allow_self_payment": True,
                "udt_type_script": udt,
                "max_fee_rate": hex(1000000000000000),
            }
        )
        if wait:
            result = self.wait_payment_finished(fiber1, payment["payment_hash"], 600)
            if result["status"] == "Failed":
                raise Exception(f"failed:{result}")
        return payment["payment_hash"]

    def get_account_script(self, account_private_key):
        account1 = self.Ckb_cli.util_key_info_by_private_key(account_private_key)
        return {
            "code_hash": "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8",
            "hash_type": "type",
            "args": account1["lock_arg"],
        }

    def wait_payment_state(
        self, client, payment_hash, status="Success", timeout=360, interval=1
    ):
        for i in range(timeout):
            result = client.get_client().get_payment({"payment_hash": payment_hash})
            if result["status"] == status:
                return
            if result["status"] == "Failed" or result["status"] == "Success":
                raise Exception(f"payment failed, reason:{result['status']}")
            time.sleep(interval)
        raise TimeoutError(
            f"payment:{payment_hash} status did not reach state: {result['status']}, expected:{status} , within timeout period."
        )

    def wait_payment_finished(self, client, payment_hash, timeout=120):
        for i in range(timeout):
            result = client.get_client().get_payment({"payment_hash": payment_hash})
            if result["status"] == "Success" or result["status"] == "Failed":
                return result
            time.sleep(1)
        raise TimeoutError(
            f"payment:{payment_hash} status did not reach Success or Failed within timeout period."
        )

    def get_ln_tx_trace(self, open_channel_tx_hash):
        tx_trace = []
        tx_trace.append(
            {
                "tx_hash": open_channel_tx_hash,
                "msg": self.get_tx_message(open_channel_tx_hash),
            }
        )
        print("open_channel_tx_hash:", open_channel_tx_hash)
        tx, code_hash = self.get_ln_cell_death_hash(open_channel_tx_hash)
        if tx is None:
            return tx_trace
        tx_trace.append({"tx_hash": tx, "msg": self.get_tx_message(tx)})
        while tx is not None:
            tx, new_code_hash = self.get_ln_cell_death_hash(tx)
            print("tx,new_code_hash :", tx, new_code_hash)
            if tx is None:
                continue
            tx_trace.append({"tx_hash": tx, "msg": self.get_tx_message(tx)})
            if new_code_hash != COMMIT_LOCK_CODE_HASH:
                # print("code_hash changed, stop trace")
                # print("old code_hash:", code_hash, "new code_hash:", new_code_hash)
                tx = None
        # for i in range(len(tx_trace)):
        # print(tx_trace[i])
        return tx_trace

    def get_ln_cell_death_hash(self, tx_hash):
        ckbClient = self.node.getClient()
        tx = ckbClient.get_transaction(tx_hash)
        cellLock = tx["transaction"]["outputs"][0]["lock"]

        txs = ckbClient.get_transactions(
            {
                "script": cellLock,
                "script_type": "lock",
                "script_search_mode": "exact",
            },
            "asc",
            "0xff",
            None,
        )
        if len(txs["objects"]) == 2:
            return txs["objects"][1]["tx_hash"], cellLock["code_hash"]
        return None, None

    def get_fibers_balance_message(self):
        messages = []
        for fiber in self.fibers:
            messages.append(self.get_fiber_balance(fiber))
        for i in range(len(messages)):
            self.logger.info(f"fiber{i} balance:{messages[i]}")

    def get_fiber_graph_balance(self):
        """显示fiber网络中所有通道的余额信息"""
        # 初始化节点映射表
        pubkey_map = {}
        idx = 0
        for fiber in self.fibers:
            pubkey = fiber.get_pubkey()
            pubkey_map[pubkey] = idx
            idx += 1

        # 初始化通道映射表
        channel_maps = {}
        for i in range(len(self.fibers)):
            channel_maps[i] = {}
            for j in range(len(self.fibers)):
                channel_maps[i][j] = {}

        datas = {}
        # 遍历所有fiber节点获取通道信息
        for fiber in self.fibers:
            pubkey = fiber.get_pubkey()
            channels = fiber.get_client().list_channels({})

            # 遍历该节点的所有通道
            for channel in channels["channels"]:
                remote_pubkey = channel["pubkey"]
                # 记录通道信息到映射表
                # channel_maps[pubkey_map[pubkey]][pubkey_map[remote_pubkey]][channel['channel_id']] = {
                #     'local_balance': int(channel["local_balance"], 16),
                #     'remote_balance': int(channel["remote_balance"], 16),
                #     'offered_balance': int(channel["offered_tlc_balance"], 16),
                #     'received_balance': int(channel["received_tlc_balance"], 16),
                #     'udt_type_script': channel.get("funding_udt_type_script", None),
                #     'state': channel["state"]["state_name"]
                # }
                # self.logger.debug(
                #     f"{channel['channel_id']}-{pubkey_map[pubkey]}({int(channel["local_balance"], 16)},{int(channel["offered_tlc_balance"], 16)})-{pubkey_map[remote_pubkey]}({int(channel["remote_balance"], 16)},{int(channel["received_tlc_balance"], 16)}),udt_type_script:{channel.get("funding_udt_type_script", None)}")
                # datas.append(f"{channel['channel_id']}-{pubkey_map[pubkey]}({int(channel["local_balance"], 16)},{int(channel["offered_tlc_balance"], 16)})-{pubkey_map[remote_pubkey]}({int(channel["remote_balance"], 16)},{int(channel["received_tlc_balance"], 16)}),udt_type_script:{channel.get("funding_udt_type_script", None)}")
                datas[channel["channel_id"]] = (
                    f"{channel['channel_id']}-{pubkey_map[pubkey]}({int(channel['local_balance'], 16) / 100000000},{int(channel['offered_tlc_balance'], 16) / 100000000})-{pubkey_map[remote_pubkey]}({int(channel['remote_balance'], 16) / 100000000},{int(channel['received_tlc_balance'], 16) / 100000000}),udt_type_script:{channel.get('funding_udt_type_script', None)}"
                )
        for key in datas:
            self.logger.debug(f"{key}:{datas[key]}")
            # self.logger.debug(datas[key])

    def get_channel_balance_change(self, before_balance, after_balance, key="ckb"):
        result = []
        # before_balance [
        # {'ckb': {'local_balance': 599397400000, 'offered_tlc_balance': 0, 'received_tlc_balance': 0},
        # 'chain': {'ckb': 1999997540599995506, 'udt': 100000000000}},
        # {'ckb': {'local_balance': 600002600000, 'offered_tlc_balance': 0, 'received_tlc_balance': 0},
        # 'chain': {'ckb': 519873044299997458, 'udt': 0}}]

        for i in range(len(before_balance)):
            result.append(
                {
                    "local_balance": before_balance[i][key]["local_balance"]
                    - after_balance[i][key]["local_balance"],
                    "offered_tlc_balance": before_balance[i][key]["offered_tlc_balance"]
                    - after_balance[i][key]["offered_tlc_balance"],
                    "received_tlc_balance": before_balance[i][key][
                        "received_tlc_balance"
                    ]
                    - after_balance[i][key]["received_tlc_balance"],
                }
            )
        return result

    def get_balance_change(self, before_balance, after_balance):
        results = []
        for i in range(len(before_balance)):
            print(
                f"[{i}]ckb:{before_balance[i]['chain']['ckb']} - {after_balance[i]['chain']['ckb']} = {before_balance[i]['chain']['ckb'] - after_balance[i]['chain']['ckb']}"
            )
            print(
                f"[{i}]udt:{before_balance[i]['chain']['udt']} - {after_balance[i]['chain']['udt']} = {before_balance[i]['chain']['udt'] - after_balance[i]['chain']['udt']}"
            )
            results.append(
                {
                    "ckb": before_balance[i]["chain"]["ckb"]
                    - after_balance[i]["chain"]["ckb"],
                    "udt": before_balance[i]["chain"]["udt"]
                    - after_balance[i]["chain"]["udt"],
                }
            )
        return results

    def get_fibers_balance(self):
        balances = []
        for fiber in self.fibers:
            balances.append(self.get_fiber_balance(fiber))
        return balances

    def get_fiber_balance(self, fiber):
        channels = fiber.get_client().list_channels({})
        balance_map = {}

        lock_script = self.get_account_script(fiber.account_private)

        chain_udt_balance = self.udtContract.balance(
            self.node.getClient(),
            self.get_account_script(self.fiber1.account_private)["args"],
            lock_script["args"],
        )

        chain_ckb_balance = int(
            self.node.getClient().get_cells_capacity(
                {
                    "script": lock_script,
                    "script_type": "lock",
                    "script_search_mode": "exact",
                }
            )["capacity"],
            16,
        )

        for i in range(len(channels["channels"])):
            channel = channels["channels"][i]
            if channel["state"]["state_name"] == "ChannelReady":
                key = "ckb"
                if channel.get("funding_udt_type_script", None) is not None:
                    key = channel["funding_udt_type_script"]["args"]
                if balance_map.get(key) is None:
                    balance_map[key] = {
                        "local_balance": 0,
                        "offered_tlc_balance": 0,
                        "received_tlc_balance": 0,
                    }
                balance_map[key]["local_balance"] += int(channel["local_balance"], 16)
                balance_map[key]["offered_tlc_balance"] += int(
                    channel["offered_tlc_balance"], 16
                )
                balance_map[key]["received_tlc_balance"] += int(
                    channel["received_tlc_balance"], 16
                )
        balance_map["chain"] = {}
        balance_map["chain"]["ckb"] = chain_ckb_balance
        balance_map["chain"]["udt"] = chain_udt_balance
        return balance_map

    def calculate_tx_fee(self, balance, fee_list):
        """
        A-B-C
        A -> B 1000
        B -> C 2000
        calculate_tx_fee(1* 100000000, [2000])
        Args:
            balance:
            fee_list:

        Returns:

        """
        before_balance = balance
        fee_list.reverse()
        for fee in fee_list:
            balance += balance * (fee / 1000000)
        return int(balance - before_balance)

    def wait_tx_pool(self, pending_size, try_size=100):
        for i in range(try_size):
            tx_pool_info = self.node.getClient().tx_pool_info()
            current_pending_size = int(tx_pool_info["pending"], 16)
            if current_pending_size < pending_size:
                time.sleep(0.2)
                continue
            return
        raise TimeoutError(
            f"tx pool pending size did not reach {pending_size} within timeout period."
        )

    def wait_and_check_tx_pool_fee(
        self, fee_rate, check=True, try_size=120, up_and_down_rate=0.1
    ):
        self.wait_tx_pool(1, try_size)
        pool = self.node.getClient().get_raw_tx_pool()
        pool_tx_detail_info = self.node.getClient().get_pool_tx_detail_info(
            pool["pending"][0]
        )
        if check:
            assert int(pool_tx_detail_info["score_sortkey"]["fee"], 16) * 1000 / int(
                pool_tx_detail_info["score_sortkey"]["weight"], 16
            ) <= fee_rate * (1 + up_and_down_rate)

            assert int(pool_tx_detail_info["score_sortkey"]["fee"], 16) * 1000 / int(
                pool_tx_detail_info["score_sortkey"]["weight"], 16
            ) >= fee_rate * (1 - up_and_down_rate)
        return pool["pending"][0]

    def wait_invoice_state(
        self, client, payment_hash, status="Paid", timeout=120, interval=1
    ):
        """
        status:
            1. 状态为Open
            2. 状态为Cancelled
            3. 状态为Expired
            4. 状态为Received
            5. 状态为Paid

        """
        for i in range(timeout):
            result = client.get_client().get_invoice({"payment_hash": payment_hash})
            if result["status"] == status:
                return
            time.sleep(interval)
        raise TimeoutError(
            f"invoice:{payment_hash} status did not reach state: {result['status']}, expected:{status} , within timeout period."
        )

    def get_tx_message(self, tx_hash):
        tx = self.node.getClient().get_transaction(tx_hash)
        input_cells = []
        output_cells = []

        # self.node.getClient().get_transaction(tx['transaction']['inputs'][])
        for i in range(len(tx["transaction"]["inputs"])):
            pre_cell = self.node.getClient().get_transaction(
                tx["transaction"]["inputs"][i]["previous_output"]["tx_hash"]
            )["transaction"]["outputs"][
                int(tx["transaction"]["inputs"][i]["previous_output"]["index"], 16)
            ]
            pre_cell_outputs_data = self.node.getClient().get_transaction(
                tx["transaction"]["inputs"][i]["previous_output"]["tx_hash"]
            )["transaction"]["outputs_data"][
                int(tx["transaction"]["inputs"][i]["previous_output"]["index"], 16)
            ]
            if pre_cell["type"] is None:
                input_cells.append(
                    {
                        "args": pre_cell["lock"]["args"],
                        "capacity": int(pre_cell["capacity"], 16),
                    }
                )
                continue
            input_cells.append(
                {
                    "args": pre_cell["lock"]["args"],
                    "capacity": int(pre_cell["capacity"], 16),
                    "udt_args": pre_cell["type"]["args"],
                    "udt_capacity": to_int_from_big_uint128_le(pre_cell_outputs_data),
                }
            )

        for i in range(len(tx["transaction"]["outputs"])):
            if tx["transaction"]["outputs"][i]["type"] is None:
                output_cells.append(
                    {
                        "args": tx["transaction"]["outputs"][i]["lock"]["args"],
                        "capacity": int(
                            tx["transaction"]["outputs"][i]["capacity"], 16
                        ),
                    }
                )
                continue
            output_cells.append(
                {
                    "args": tx["transaction"]["outputs"][i]["lock"]["args"],
                    "capacity": int(tx["transaction"]["outputs"][i]["capacity"], 16),
                    "udt_args": tx["transaction"]["outputs"][i]["type"]["args"],
                    "udt_capacity": to_int_from_big_uint128_le(
                        tx["transaction"]["outputs_data"][i]
                    ),
                }
            )
        print({"input_cells": input_cells, "output_cells": output_cells})
        input_cap = 0
        for i in range(len(input_cells)):
            input_cap = input_cap + input_cells[i]["capacity"]
        for i in range(len(output_cells)):
            input_cap = input_cap - output_cells[i]["capacity"]
        return {
            "input_cells": input_cells,
            "output_cells": output_cells,
            "fee": input_cap,
            # 'block_number':  int(tx['tx_status']['block_number'], 16)
            "block_number": (
                int(tx.get("tx_status", {}).get("block_number"), 16)
                if tx.get("tx_status", {}).get("block_number") is not None
                else 0
            ),
        }

    def get_fiber_env(self, new_fiber_count=0):
        # self.logger.debug ckb tip number
        for i in range(new_fiber_count):
            self.start_new_mock_fiber("")
        node_tip_number = self.node.getClient().get_tip_block_number()
        # self.logger.debug fiber data
        fibers_data = []

        for i in range(len(self.fibers)):
            account_capacity = self.Ckb_cli.wallet_get_capacity(
                self.fibers[i].get_account()["address"]["testnet"]
            )
            node_info = self.fibers[i].get_client().node_info()
            channels = self.fibers[i].get_client().list_channels({})
            udt_cells = self.udtContract.list_cell(
                self.node.getClient(),
                self.get_account_script(self.fiber1.account_private)["args"],
                self.get_account_script(self.fibers[i].account_private)["args"],
            )

            fibers_data.append(
                {
                    "account_capacity": account_capacity,
                    "udt_cell": udt_cells,
                    "node_info": node_info,
                    "channels": channels["channels"],
                }
            )
        self.logger.debug(
            "============================================================"
        )
        self.logger.debug(
            "======================== Fiber Env ========================="
        )
        self.logger.debug(
            "============================================================"
        )
        self.logger.debug(
            f"ckb node url: {self.node.rpcUrl}, tip number: {node_tip_number}"
        )
        for i in range(len(self.fibers)):
            self.logger.info(f"--- current fiber: {i}----")
            self.logger.debug(f"url:{self.fibers[i].client.url}")
            self.logger.debug(
                f"account private key: {self.fibers[i].account_private}, ckb balance: {fibers_data[i]['account_capacity']} ,udt balance: {fibers_data[i]['udt_cell']}"
            )
            self.logger.debug(f"path:{self.fibers[i].tmp_path}")
            node_info = fibers_data[i]["node_info"]
            self.logger.debug(
                f"commit_hash:{node_info['commit_hash']}",
            )
            self.logger.debug(f"public_key:{node_info['pubkey']}")
            self.logger.debug(f"channel_count:{int(node_info['channel_count'], 16)}")
            self.logger.debug(f"peers_count:{int(node_info['peers_count'], 16)}")
            self.logger.debug(
                f"pending_channel_count:{int(node_info['pending_channel_count'], 16)}"
            )
            channels = fibers_data[i]["channels"]
            for channel in channels:
                channel_id = channel["channel_id"]
                state_name = channel["state"]["state_name"]
                local_balance = int(channel["local_balance"], 16) / 100000000
                offered_tlc_balance = (
                    int(channel["offered_tlc_balance"], 16) / 100000000
                )
                remote_balance = int(channel["remote_balance"], 16) / 100000000
                received_tlc_balance = (
                    int(channel["received_tlc_balance"], 16) / 100000000
                )
                created_at_hex = int(channel["created_at"], 16) / 1000
                created_at = datetime.datetime.fromtimestamp(created_at_hex).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )

                # 打印结果
                self.logger.debug(f"-----Channel ID: {channel_id}-------")
                self.logger.debug(f"State: {state_name}")
                self.logger.debug(f"Local Balance: {local_balance}")
                self.logger.debug(f"Offered TLC Balance: {offered_tlc_balance}")
                self.logger.debug(f"Remote Balance: {remote_balance}")
                self.logger.debug(f"Received TLC Balance: {received_tlc_balance}")
                self.logger.debug(f"Created At: {created_at}")
                self.logger.debug("-" * 40)

    def get_node_hops_info(self, fiber1, fiber2, balance, udt=None):
        node2_id = fiber2.get_client().node_info()["pubkey"]
        channels = fiber1.get_client().list_channels({"pubkey": fiber2.get_pubkey()})
        hops_info = []
        for channel in channels["channels"]:
            if channel["funding_udt_type_script"] != udt:
                self.logger.debug(
                    f"{channel['channel_outpoint']}:funding_udt_type_script skip"
                )
                continue
            # check balance
            if int(channel["local_balance"], 16) < balance:
                self.logger.debug(f"{channel['channel_outpoint']}:local_balance skip")
                continue
            # check is true
            if channel["state"]["state_name"] != "ChannelReady":
                self.logger.debug(
                    f"{channel['channel_outpoint']}:channel state skip,{channel['state']['state_name']}"
                )
                continue
            if not channel["enabled"]:
                self.logger.debug(
                    f"{channel['channel_outpoint']}:channel state skip,{channel['enabled']}"
                )
                continue

            hops_info.append(
                {"pubkey": node2_id, "channel_outpoint": channel["channel_outpoint"]}
            )
        return hops_info

    def get_fiber_message(self, fiber):
        channels = fiber.get_client().list_channels({})
        channels = channels["channels"]
        node_info = fiber.get_client().node_info()
        graph_channels = fiber.get_client().graph_channels()
        graph_nodes = fiber.get_client().graph_nodes()
        self.logger.debug(
            f"commit_hash:{node_info['commit_hash']}",
        )
        self.logger.debug(f"pubkey:{node_info['pubkey']}")
        self.logger.debug(f"channel_count:{int(node_info['channel_count'], 16)}")
        self.logger.debug(f"peers_count:{int(node_info['peers_count'], 16)}")
        self.logger.debug(
            f"pending_channel_count:{int(node_info['pending_channel_count'], 16)}"
        )
        self.logger.debug("---------channel------")
        # 处理每个通道
        for channel in channels:
            channel_id = channel["channel_id"]
            pubkey = channel["pubkey"]
            state_name = channel["state"]["state_name"]
            local_balance = int(channel["local_balance"], 16) / 100000000
            offered_tlc_balance = int(channel["offered_tlc_balance"], 16) / 100000000
            remote_balance = int(channel["remote_balance"], 16) / 100000000
            received_tlc_balance = int(channel["received_tlc_balance"], 16) / 100000000
            created_at_hex = int(channel["created_at"], 16) / 1000000
            created_at = datetime.datetime.fromtimestamp(created_at_hex).strftime(
                "%Y-%m-%d %H:%M:%S"
            )

            # 打印结果
            self.logger.debug(f"Channel ID: {channel_id}")
            self.logger.debug(f"Pubkey: {pubkey}")
            self.logger.debug(f"State: {state_name}")
            self.logger.debug(f"Local Balance: {local_balance}")
            self.logger.debug(f"Offered TLC Balance: {offered_tlc_balance}")
            self.logger.debug(f"Remote Balance: {remote_balance}")
            self.logger.debug(f"Received TLC Balance: {received_tlc_balance}")
            self.logger.debug(f"Created At: {created_at}")
            self.logger.debug("-" * 40)

    def generate_random_preimage(self):
        hash_str = "0x"
        for _ in range(64):
            hash_str += hex(random.randint(0, 15))[2:]
        return hash_str

    def generate_random_str(self, num):
        hash_str = "0x"
        for _ in range(num):
            hash_str += hex(random.randint(0, 15))[2:]
        return hash_str

    def wait_channel_tlcs_settled(
        self, fiber, channel_id, timeout=30, expected_local_balance=None
    ):
        """等待通道 TLC 清零，并可选等待指定本地余额；仅查询。"""
        deadline = time.monotonic() + timeout
        while True:
            channels = fiber.get_client().list_channels({"include_closed": True})[
                "channels"
            ]
            channel = next(
                (
                    channel
                    for channel in channels
                    if channel["channel_id"] == channel_id
                ),
                None,
            )
            if (
                channel is not None
                and channel["state"]["state_name"] == "ChannelReady"
                and int(channel["offered_tlc_balance"], 16) == 0
                and int(channel["received_tlc_balance"], 16) == 0
                and (
                    expected_local_balance is None
                    or int(channel["local_balance"], 16) == expected_local_balance
                )
            ):
                return channel
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Channel {channel_id} TLCs did not settle within {timeout}s "
                    f"(expected local balance: {expected_local_balance}): {channel}"
                )
            time.sleep(min(1, remaining))

    def wait_fibers_pending_tlc_eq0(self, fiber, wait_times=30):
        for i in range(wait_times):
            fiber_balance = self.get_fiber_balance(fiber)
            if fiber_balance["ckb"]["offered_tlc_balance"] != 0:
                time.sleep(1)
                continue
            if fiber_balance["ckb"]["received_tlc_balance"] != 0:
                time.sleep(1)
                continue
            return
        raise TimeoutError(f"{fiber_balance}")

    def wait_graph_channels_sync(self, fiber, channels_count, timeout=120):
        """
        等待图形通道同步
        :param fiber: Fiber实例
        :param channels_count: 期望的通道数量
        :param timeout: 超时时间，单位为秒
        """
        for i in range(timeout):
            graph_channels = fiber.get_client().graph_channels()["channels"]
            if len(graph_channels) == channels_count:
                print(f"Graph channels synced successfully,cost time:{i}")
                return True
            time.sleep(1)
        raise TimeoutError(
            f"Graph channels did not sync to {channels_count} within {timeout} seconds."
        )

    def _advance_business_hours(self, hour):
        """Advance business wall time used by invoice/epoch checks.

        ClusterClock jumps the shared libfaketime offset only. The legacy
        host-clock path (change_time) is used when no virtual clock is active
        and records an origin so restore_time can rewind the machine clock.
        pytest wait loops stay on real monotonic time in both modes.
        """
        seconds = int(round(float(hour) * 3600))
        if self.cluster_clock is not None:
            if seconds < 0:
                raise ValueError("ClusterClock cannot move backwards")
            if seconds > 0:
                self.cluster_clock.advance_seconds(seconds)
            return
        if getattr(self.__class__, "_clock_origin", None) is None:
            self.__class__._clock_origin = (time.time(), time.monotonic())
        change_time(hour)

    def add_time_and_generate_epoch(self, hour, epoch):
        self._advance_business_hours(hour)
        client = self.node.getClient()
        header = client.get_tip_header()
        before_median_time = client.get_block_median_time(header["hash"])
        self.node.getClient().generate_epochs(hex(epoch), 0)
        header = client.get_tip_header()
        median_time = client.get_block_median_time(header["hash"])
        print(
            "before_median_time datetime:",
            datetime.fromtimestamp(int(before_median_time, 16) / 1000),
        )
        print(
            "median_time datetime:", datetime.fromtimestamp(int(median_time, 16) / 1000)
        )

    def add_time_and_generate_block(self, hour, block_num):
        self._advance_business_hours(hour)
        client = self.node.getClient()
        header = client.get_tip_header()
        before_median_time = client.get_block_median_time(header["hash"])
        for i in range(block_num):
            self.Miner.miner_with_version(self.node, "0x0")
        header = client.get_tip_header()
        median_time = client.get_block_median_time(header["hash"])
        print(
            "before_median_time datetime:",
            datetime.fromtimestamp(int(before_median_time, 16) / 1000),
        )
        print(
            "median_time datetime:", datetime.fromtimestamp(int(median_time, 16) / 1000)
        )

    def get_latest_commit_tx_number(self):
        cells = self.get_commit_cells()
        if len(cells) == 0:
            return -1
        numbers1 = []
        for cell in cells:
            numbers1.append(int(cell["block_number"], 16))
        return sorted(numbers1)[-1]

    def get_pending_tlc(self, fiber, payment_hash):
        """
        type:Inbound
        Args:
            fiber:
            payment_hash:
            type:

        Returns:

        """
        channels = fiber.get_client().list_channels({"include_closed": True})
        tlc_message = {"Inbound": [], "Outbound": []}
        for channel in channels["channels"]:
            for tlc in channel["pending_tlcs"]:
                if tlc["payment_hash"] == payment_hash:
                    tlc_message[list(tlc["status"].keys())[0]].append(
                        {
                            "amount": int(tlc["amount"], 16),
                            "expiry_seconds": (
                                datetime.fromtimestamp(int(tlc["expiry"], 16) / 1000)
                                - datetime.now()
                            ).total_seconds(),
                            "tlc": tlc,
                        }
                    )
        for inbounds in tlc_message["Inbound"]:
            self.logger.info(
                f"inbound tlc amount:{inbounds['amount']}, expiry:{datetime.fromtimestamp(int(inbounds['tlc']['expiry'], 16) / 1000)}"
            )
        for outbounds in tlc_message["Outbound"]:
            self.logger.info(
                f"outbound tlc amount:{outbounds['amount']}, expiry:{datetime.fromtimestamp(int(outbounds['tlc']['expiry'], 16) / 1000)}"
            )
        return tlc_message

    def get_commit_cells(self):
        #         code_hash: 0x4d937548b31beb7e6919e05e3f5c8d6f46b13a7db49254e6867bfb0d4bc7c748
        #         hash_type: type
        #         args: 0x
        tip_number = hex(self.node.getClient().get_tip_block_number())
        return self.node.getClient().get_cells(
            {
                "script": {
                    # "code_hash": "0x3ec6f6b1aa204ef33114476419746476e12dc46182d18a31589ea4f9fee862a9",
                    "code_hash": COMMIT_LOCK_CODE_HASH,
                    "hash_type": "type",
                    "args": "0x",
                },
                "script_type": "lock",
                "script_search_mode": "prefix",
                "filter": {"block_range": [self.beginNum, "0xffffffffff"]},
            },
            "asc",
            "0xfff",
            None,
        )["objects"]

    @classmethod
    def restore_time(cls):
        """Restore system time to the pre-advance origin when possible.

        GitHub runners often lack sntp/ntpdate. Falling back to "minus one hour"
        leaves the clock days ahead after a multi-hour TLC expiry advance and
        poisons later jobs in the same workflow. Prefer the saved origin.

        This only restores the host clock. When ClusterClock is active the
        host clock was not changed; closing the clock in teardown is enough.
        """
        if getattr(cls, "cluster_clock", None) is not None:
            print(
                "ClusterClock is active; host clock was not changed, skip restore_time"
            )
            cls._clock_origin = None
            return
        print("开始恢复系统时间...")
        print("current time:", time.time())
        print("current datetime:", datetime.now())
        origin = getattr(cls, "_clock_origin", None)
        if origin is not None:
            from framework.util import restore_time as util_restore_time

            wall, mono = origin
            # Real time now = origin wall time + monotonic elapsed (immune to date jumps).
            util_restore_time(wall + (time.monotonic() - mono))
            cls._clock_origin = None
            print("restored time:", time.time())
            print("restored datetime:", datetime.now())
            return

        try:
            is_docker = os.path.exists("/.dockerenv")
            if is_docker:
                cmd = "ntpdate -s time.nist.gov"
                print(f"Docker环境 - 执行命令: {cmd}")
            else:
                cmd = "echo hyperchain | sudo -S sntp -sS time.apple.com"
                print("宿主机环境 - 执行命令: sudo sntp -sS time.apple.com")
            result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
            if result.returncode == 0:
                print("系统时间恢复成功")
            else:
                print(f"系统时间恢复失败: {result.stderr}")
                print("没有保存的 _clock_origin，无法安全回拨；保持当前时间")
        except Exception as e:
            print(f"恢复系统时间时发生错误: {e}")

        print("restored time:", time.time())
        print("restored datetime:", datetime.now())

    def wait_channel_peer_connect(self, timeout=120):
        """Wait until every non-closed channel peer is connected on every node.

        Only observe connections; do not initiate reconnects or wait for
        CHANNEL_READY. RPC failures propagate to the caller.
        """
        deadline = time.monotonic() + timeout
        while True:
            missing_peers = {}
            for fiber in self.fibers:
                client = fiber.get_client()
                channel_pubkeys = {
                    channel["pubkey"]
                    for channel in client.list_channels({"include_closed": False})[
                        "channels"
                    ]
                }
                if not channel_pubkeys:
                    continue
                peer_pubkeys = {peer["pubkey"] for peer in client.list_peers()["peers"]}
                missing = channel_pubkeys - peer_pubkeys
                if missing:
                    missing_peers[client.url] = sorted(missing)
            if not missing_peers:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for channel peers to connect after {timeout}s; "
                    f"missing peers by RPC URL: {missing_peers}"
                )
            time.sleep(min(1, remaining))


def check_port(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)  # 设置超时时间为1秒
        try:
            s.connect(("127.0.0.1", port))
            return True  # 端口开放
        except (socket.timeout, socket.error):
            return False  # 端口未开放


def tar_file(src_tar, dec_data):
    run_command(f"tar -xvf {src_tar} -C {dec_data}")
