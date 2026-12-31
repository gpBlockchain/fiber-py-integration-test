"""Unit tests for setup-failure cleanup and atomic CKB binary installation."""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import framework.config as framework_config
from framework.basic_fiber import FiberTest
from framework.basic_share_fiber import SharedFiberTest
from framework.test_fiber import Fiber, FiberConfigPath
from framework.test_node import (
    CkbNode,
    CkbNodeConfigPath,
    _install_executable_atomically,
)


def test_install_executable_atomically_replaces_inode(tmp_path):
    """Replacing an existing executable creates a new inode instead of truncating in place."""
    src = tmp_path / "src_bin"
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    dst = dst_dir / "src_bin"

    dst.write_bytes(b"old-binary")
    old_inode = dst.stat().st_ino

    src.write_bytes(b"new-binary")
    src.chmod(0o755)

    installed = _install_executable_atomically(str(src), str(dst_dir))
    assert installed == str(dst)
    assert dst.read_bytes() == b"new-binary"
    assert dst.stat().st_ino != old_inode
    assert dst.stat().st_mode & 0o111
    # No leftover temp files in destination directory.
    assert [p.name for p in dst_dir.iterdir()] == ["src_bin"]


def test_ckb_node_stop_terminates_tracked_process(tmp_path):
    node = CkbNode(CkbNodeConfigPath.CURRENT_TEST, "unused")
    proc = MagicMock()
    proc.poll.return_value = None
    miner = MagicMock()
    miner.poll.return_value = None
    node._process = proc
    node.ckb_pid = 12345
    node._miner_process = miner
    node.ckb_miner_pid = 12346

    with patch("framework.test_node.run_command") as run_cmd:
        node.stop()

    miner.terminate.assert_called_once()
    miner.wait.assert_called_once()
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once()
    run_cmd.assert_not_called()
    assert node.ckb_pid == -1
    assert node.ckb_miner_pid == -1


def test_fiber_start_kills_still_running_process_on_timeout(tmp_path):
    fiber = Fiber.init_by_port(
        FiberConfigPath.CURRENT_DEV, "0x" + "11" * 32, "unused", "19991", "19992"
    )
    fiber.tmp_path = str(tmp_path)
    proc = MagicMock()
    proc.pid = 4242
    proc.poll.return_value = None

    with (
        patch.object(fiber, "spawn_fnn", return_value=proc),
        patch(
            "framework.test_fiber.wait_for_port",
            side_effect=TimeoutError("Port 19991 did not become open within 1s"),
        ),
    ):
        with pytest.raises(TimeoutError):
            fiber.start(timeout=1)

    proc.terminate.assert_called_once()
    proc.wait.assert_called_once()


def test_fiber_test_setup_class_failure_cleans_up_ckb_and_restores_tmp_path():
    original_tmp = framework_config.TMP_PATH

    class FailingClassSetup(FiberTest):
        tmp_path_name = "tmp/custom-failing-class"

    fake_node = MagicMock()
    with (
        patch.object(
            FailingClassSetup.Ckb_cli,
            "util_key_info_by_private_key",
            return_value={"address": {"testnet": "ckt1"}, "lock_arg": "0x00"},
        ),
        patch.object(
            FailingClassSetup.CkbNode, "init_dev_by_port", return_value=fake_node
        ),
        patch.object(
            FailingClassSetup,
            "_setup_ckb",
            side_effect=RuntimeError("ckb rpc failed"),
        ),
    ):
        with pytest.raises(RuntimeError, match="ckb rpc failed"):
            FailingClassSetup.setup_class()

    fake_node.stop.assert_called_once()
    fake_node.clean.assert_called_once()
    assert framework_config.TMP_PATH == original_tmp


def test_fiber_test_setup_method_failure_cleans_up_started_fiber_and_miner():
    suite = FiberTest()
    suite.node = MagicMock()
    suite.node.rpcUrl = "http://127.0.0.1:8114"
    suite.node.getClient.return_value.get_tip_block_number.return_value = 10
    suite.account1_private_key = "0x" + "11" * 32
    suite.account2_private_key = "0x" + "22" * 32
    suite.account1 = {"address": {"testnet": "ckt1"}}
    suite.cluster_clock = None

    fiber1 = MagicMock(spec=Fiber)
    fiber1.account_private = suite.account1_private_key
    fiber1.extra_env = {}
    fiber2 = MagicMock(spec=Fiber)
    fiber2.account_private = suite.account2_private_key
    fiber2.extra_env = {}
    fiber2.start.side_effect = RuntimeError("fiber2 startup panic")

    def dummy_test():
        pass

    with (
        patch(
            "framework.basic_fiber.Fiber.init_by_port",
            side_effect=[fiber1, fiber2],
        ),
        patch("framework.basic_fiber.issue_udt_tx", return_value="0xtx"),
        patch.object(suite.Miner, "miner_with_version"),
        patch.object(suite.Miner, "miner_until_tx_committed"),
        patch.object(
            suite.Contract, "get_ckb_contract_codehash", return_value="0xcode"
        ),
    ):
        with pytest.raises(RuntimeError, match="fiber2 startup panic"):
            suite.setup_method(dummy_test)

    fiber1.force_stop.assert_called_once()
    fiber1.clean.assert_called_once()
    fiber2.force_stop.assert_called_once()
    fiber2.clean.assert_called_once()
    suite.node.stop_miner.assert_called_once()


def test_shared_fiber_test_setup_class_failure_cleans_up_fibers_and_ckb():
    original_tmp = framework_config.TMP_PATH

    class FailingSharedSuite(SharedFiberTest):
        tmp_path_name = "tmp/custom-failing-shared"

    fake_node = MagicMock()
    fake_node.rpcUrl = "http://127.0.0.1:8114"
    fake_node.getClient.return_value.get_tip_block_number.return_value = 10

    fiber1 = MagicMock(spec=Fiber)
    fiber1.account_private = "0x" + "11" * 32
    fiber1.extra_env = {}
    fiber2 = MagicMock(spec=Fiber)
    fiber2.account_private = "0x" + "22" * 32
    fiber2.extra_env = {}
    fiber2.start.side_effect = RuntimeError("shared fiber2 failed")

    with (
        patch.object(
            FailingSharedSuite.Ckb_cli,
            "util_key_info_by_private_key",
            return_value={"address": {"testnet": "ckt1"}, "lock_arg": "0x00"},
        ),
        patch.object(
            FailingSharedSuite.CkbNode, "init_dev_by_port", return_value=fake_node
        ),
        patch.object(FailingSharedSuite, "_setup_ckb"),
        patch(
            "framework.basic_share_fiber.Fiber.init_by_port",
            side_effect=[fiber1, fiber2],
        ),
        patch("framework.basic_share_fiber.issue_udt_tx", return_value="0xtx"),
        patch.object(FailingSharedSuite.Miner, "miner_with_version"),
        patch.object(FailingSharedSuite.Miner, "miner_until_tx_committed"),
        patch.object(
            FailingSharedSuite.Contract,
            "get_ckb_contract_codehash",
            return_value="0xcode",
        ),
    ):
        with pytest.raises(RuntimeError, match="shared fiber2 failed"):
            FailingSharedSuite.setup_class()

    fiber1.force_stop.assert_called_once()
    fiber1.clean.assert_called_once()
    fiber2.force_stop.assert_called_once()
    fiber2.clean.assert_called_once()
    fake_node.stop.assert_called_once()
    fake_node.clean.assert_called_once()
    assert framework_config.TMP_PATH == original_tmp
