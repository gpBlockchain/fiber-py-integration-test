"""Shared black-box preparation for Hosted LSP tests using real SDK signers."""

import copy
import json
import os
from pathlib import Path
import socket
import subprocess
import time
import uuid

import pytest
import requests
import yaml

from framework.basic import CkbTest
from framework.basic_fiber import FiberTest, XUDT_TX_HASH
from framework.basic_share_fiber import SharedFiberTest
from framework.fiber_rpc import FiberRPCClient
from framework.helper.ckb_transaction import raw_transaction_hash
from framework.helper.udt_contract import UdtContract, issue_udt_tx
from framework.test_fiber import Fiber, FiberConfigPath, wait_for_port
from framework.util import get_project_root
from test_cases.fiber.devnet.lsp._opening_replay import direct_tenant_rpc
from test_cases.fiber.devnet.lsp._retry_signer_gate import RetrySignatureGate
from test_cases.fiber.devnet.lsp._signer_gate import SignatureGate
from test_cases.fiber.devnet.lsp._subscription_observer import SubscriptionProxy
from test_cases.fiber.devnet.watch_tower._hosted_wallet import sign_wallet_funding

PROJECT_ROOT = Path(get_project_root()).resolve()
BISCUIT_PUBLIC_KEY = (
    "ed25519/17b172749be74276f0ed35a5d0685752684a3c5722114bba447a2f301136db79"
)
DEFERRED_FUNDING_WINDOW = 24 * 60 * 60
CHANNEL_FUNDING_CKB = 500 * 100000000
RAW_FUNDING_FIELDS = (
    "version",
    "cell_deps",
    "header_deps",
    "inputs",
    "outputs",
    "outputs_data",
)


def stop_agent(process):
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


class LspFiber(Fiber):
    """Fiber node whose process is owned directly by the test."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.process = None
        self.binary = None
        self.process_env = {}

    def _port_is_open(self):
        with socket.socket() as sock:
            sock.settimeout(1)
            return sock.connect_ex(("127.0.0.1", int(self.rpc_port))) == 0

    def _log_tail(self, lines=20):
        path = Path(self.tmp_path) / "node.log"
        if not path.is_file():
            return "<no node.log>"
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])

    def start(
        self,
        password="password0",
        fnn_log_level="debug",
        binary=None,
        env=None,
        wait=True,
    ):
        """Start this node as a direct child without shell backgrounding."""
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError(
                f"FNN already running for {self.tmp_path} (pid {self.process.pid})"
            )
        default_bin = PROJECT_ROOT / self.fiber_config_enum.fiber_bin_path
        binary = Path(binary or self.binary or default_bin).resolve()
        assert binary.is_file(), f"missing FNN binary: {binary}"
        assert os.access(binary, os.X_OK), f"FNN binary is not executable: {binary}"
        log_path = Path(self.tmp_path) / "node.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a") as log:
            process = subprocess.Popen(
                [str(binary), "-c", self.fiber_config_path, "-d", self.tmp_path],
                env={
                    **os.environ,
                    **self.extra_env,
                    **(env or self.process_env),
                    "FIBER_SECRET_KEY_PASSWORD": password,
                    "RUST_LOG": f"info,fnn={fnn_log_level}",
                },
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        self.process = process
        self.binary = binary
        if wait:
            self.wait_ready()
        return process

    def wait_ready(self, timeout=180):
        """Wait for this owned process's RPC port, failing fast if it exits."""
        process = self.process
        assert process is not None, f"no owned FNN process for {self.tmp_path}"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(
                    f"FNN exited with {process.returncode} before RPC was ready; "
                    f"log: {self.tmp_path}/node.log\n{self._log_tail()}"
                )
            try:
                wait_for_port(self.rpc_port, timeout=1, open=True)
                return
            except TimeoutError:
                pass
        raise TimeoutError(
            f"FNN RPC port {self.rpc_port} did not open within {timeout}s; "
            f"log: {self.tmp_path}/node.log\n{self._log_tail()}"
        )

    def stop(self):
        """Gracefully stop only the process this test started."""
        process = self.process
        if process is None:
            if self._port_is_open():
                raise RuntimeError(
                    f"refusing to kill unowned listener on port {self.rpc_port}"
                )
            self._wait_store_lock_released()
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                raise TimeoutError(
                    f"FNN pid {process.pid} did not exit within 30s after SIGTERM; "
                    f"log: {self.tmp_path}/node.log\n{self._log_tail()}"
                ) from None
        wait_for_port(self.rpc_port, timeout=30, open=False)
        self._wait_store_lock_released()

    def force_stop(self):
        """Kill only the owned process, then verify it actually exited."""
        process = self.process
        if process is None:
            if self._port_is_open():
                raise RuntimeError(
                    f"refusing to kill unowned listener on port {self.rpc_port}"
                )
            return
        if process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                raise TimeoutError(
                    f"FNN pid {process.pid} did not exit within 30s after SIGKILL; "
                    f"log: {self.tmp_path}/node.log\n{self._log_tail()}"
                ) from None
        wait_for_port(self.rpc_port, timeout=30, open=False)


def _configure_lsp_host(
    fiber1,
    driver_assets,
    *,
    fiber_config_extra,
    lsp_config_extra,
    lsp_ws_port=None,
    default_max_tenants=2,
):
    """Enable Hosted LSP, WebSocket subscriptions, and Biscuit auth on fiber1."""
    config_path = Path(fiber1.fiber_config_path)
    # Preserve the template's hex scalars; YAML 1.1 loaders turn them into integers.
    config = config_path.read_text()
    for anchor in ("services:\n", "rpc:\n", "  enabled_modules:\n"):
        assert config.count(anchor) == 1, f"missing or repeated config anchor: {anchor}"
    config = config.replace("services:\n", "services:\n  - lsp\n")
    config = config.replace("  enabled_modules:\n", "  enabled_modules:\n    - lsp\n")
    ws_port = lsp_ws_port
    if ws_port is None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            ws_port = sock.getsockname()[1]
    ws_url = f"ws://127.0.0.1:{ws_port}"
    biscuit_key = driver_assets / "biscuit-private-key"
    config = config.replace(
        "rpc:\n",
        "rpc:\n"
        f"  ws_listening_addr: 127.0.0.1:{ws_port}\n"
        f"  biscuit_public_key: {BISCUIT_PUBLIC_KEY}\n"
        f"  biscuit_private_key_path: {json.dumps(str(biscuit_key))}\n",
    )
    if fiber_config_extra:
        assert config.count("fiber:\n") == 1, "missing or repeated fiber section"
        extra = "".join(
            f"  {key}: {value}\n" for key, value in fiber_config_extra.items()
        )
        config = config.replace("fiber:\n", "fiber:\n" + extra, 1)
    lsp_options = {"max_active_tenants": default_max_tenants, **lsp_config_extra}
    config_path.write_text(
        config
        + "\nlsp:\n"
        + "".join(f"  {key}: {value}\n" for key, value in lsp_options.items())
    )
    operator_token = (driver_assets / "lsp-operator-token").read_text().strip()
    fiber1.client = FiberRPCClient(
        fiber1.client.url,
        {"Authorization": f"Bearer {operator_token}"},
        try_count=1,
        timeout=10,
    )
    return ws_url


def _start_lsp_node_pair(
    owner,
    *,
    fiber_config_extra,
    lsp_config_extra,
    default_max_tenants=2,
):
    """Prepare and start Public T (fiber1) and ordinary peer P (fiber2)."""
    owner.beginNum = hex(owner.node.getClient().get_tip_block_number())
    owner.fibers = []
    owner.new_fibers = []
    owner.fiber1 = LspFiber(
        owner.fiber_version,
        owner.account1_private_key,
        "fiber/node1",
        {
            "rpc_listening_addr": f"127.0.0.1:{owner.fiber1_rpc_port}",
            "fiber_listening_addr": f"/ip4/127.0.0.1/tcp/{owner.fiber1_p2p_port}",
        },
    )
    owner.fiber2 = LspFiber(
        owner.fiber_version,
        owner.account2_private_key,
        "fiber/node2",
        {
            "rpc_listening_addr": f"127.0.0.1:{owner.fiber2_rpc_port}",
            "fiber_listening_addr": f"/ip4/127.0.0.1/tcp/{owner.fiber2_p2p_port}",
        },
    )
    owner.fibers.extend((owner.fiber1, owner.fiber2))
    cluster_clock = getattr(owner, "cluster_clock", None)
    if cluster_clock is not None:
        cluster_clock.apply_to_env(owner.fiber1.extra_env)
        cluster_clock.apply_to_env(owner.fiber2.extra_env)
    owner.udtContract = UdtContract(XUDT_TX_HASH, 0)
    deploy_hash, deploy_index = owner.udtContract.get_deploy_hash_and_index()
    owner.node.getClient().clear_tx_pool()
    for _ in range(5):
        owner.Miner.miner_with_version(owner.node, "0x0")
    tx_hash = issue_udt_tx(
        owner.udtContract,
        owner.node.rpcUrl,
        owner.account1_private_key,
        owner.account1_private_key,
        1000 * 100000000,
    )
    owner.Miner.miner_until_tx_committed(owner.node, tx_hash)
    owner.node.start_miner()
    update_config = {
        "ckb_rpc_url": owner.node.rpcUrl,
        "ckb_udt_whitelist": True,
        "xudt_script_code_hash": owner.Contract.get_ckb_contract_codehash(
            deploy_hash, deploy_index, True, owner.node.rpcUrl
        ),
        "xudt_cell_deps_tx_hash": deploy_hash,
        "xudt_cell_deps_index": deploy_index,
        **owner.start_fiber_config,
    }
    for fiber in owner.fibers:
        fiber.prepare(update_config=update_config)
    owner.ws_url = _configure_lsp_host(
        owner.fiber1,
        owner.lsp_driver_assets,
        fiber_config_extra=fiber_config_extra,
        lsp_config_extra=lsp_config_extra,
        lsp_ws_port=getattr(owner, "lsp_ws_port", None),
        default_max_tenants=default_max_tenants,
    )
    try:
        owner.fiber1_started_at = time.monotonic()
        for fiber in owner.fibers:
            fiber.start(fnn_log_level=owner.fnn_log_level, wait=False)
        for fiber in owner.fibers:
            fiber.wait_ready()
        owner.fiber1.connect_peer(owner.fiber2)
    except BaseException:
        for fiber in reversed(owner.fibers):
            try:
                if fiber.process is not None:
                    fiber.force_stop()
            finally:
                fiber.clean()
        raise
    time.sleep(1)


class _LspTenantMixin:
    """Common Hosted LSP tenant setup and RPC helpers shared by isolated & shared bases."""

    tenant_labels = ("A", "B")
    gate_class = SignatureGate
    channel_open_options = {"commitment_delay_epoch": "0x10000000001"}
    tenant_rpc_timeout = 30
    agent_extra_args = ()
    fiber_config_extra = {}
    lsp_config_extra = {}
    submit_external_funding = True
    complete_opening_before_wallet = False
    defer_external_funding = False
    fiber_version = FiberConfigPath.CURRENT_DEV
    start_fiber_config = {
        "fiber_auto_accept_channel_ckb_funding_amount": CHANNEL_FUNDING_CKB
    }

    @property
    def driver_bin(self) -> Path:
        return self.lsp_driver_assets / "lsp-sdk-driver"

    @property
    def biscuit_private_key_path(self) -> Path:
        return self.lsp_driver_assets / "biscuit-private-key"

    @property
    def operator_token(self) -> str:
        return (self.lsp_driver_assets / "lsp-operator-token").read_text().strip()

    def _wallet_lock(self, account):
        return {
            "code_hash": self.Config.CKB_DEFAULT_CONFIG[
                "ckb_block_assembler_code_hash"
            ],
            "hash_type": "type",
            "args": account["lock_arg"],
        }

    def _tenant_shutdown_script(self, label, funding_script):
        return funding_script

    def _sdk_directory(self, label):
        return Path(self.fiber1.tmp_path) / f"sdk-{label}-{uuid.uuid4().hex[:8]}"

    def _compute_close_fee(
        self, local_shutdown_script, remote_shutdown_script, funding_dep_count
    ):
        payload = {
            "local_shutdown_script": local_shutdown_script,
            "remote_shutdown_script": remote_shutdown_script,
            "funding_dep_count": funding_dep_count,
        }
        result = json.loads(
            subprocess.check_output(
                [str(self.driver_bin), "close-fee"],
                input=json.dumps(payload),
                text=True,
            )
        )
        return int(result["close_fee"])

    def _now_ms(self):
        clock = getattr(self, "cluster_clock", None)
        return clock.now_ms() if clock is not None else int(time.time() * 1000)

    def _now_s(self):
        return self._now_ms() / 1000.0

    def _epoch_duration_ms(self):
        return (
            int(self.node.getClient().get_consensus()["epoch_duration_target"], 16)
            * 1000
        )

    def _setup_tenants(self):
        if self.defer_external_funding:
            assert (
                self.submit_external_funding and not self.complete_opening_before_wallet
            )
        self.public_key = self.fiber1.get_pubkey()
        config_path = Path(self.fiber1.fiber_config_path)
        epoch_duration_ms = self._epoch_duration_ms()
        self.tenants = []
        self._host_channel_ids_before = {
            c["channel_id"] for c in self.fiber1.client.list_channels({})["channels"]
        }

        # Allocate all wallets before opening channels so the faucet cannot spend
        # public-node inputs already reserved by an unsigned funding transaction.
        funding_accounts = [self.generate_account(1000) for _ in self.tenant_labels]
        donor = self.generate_account(3000)
        for _ in self.tenant_labels:
            tx_hash = self.Ckb_cli.wallet_transfer_by_private_key(
                donor, self.account1["address"]["testnet"], 1000, self.node.rpcUrl, 3000
            )
            self.Miner.miner_until_tx_committed(self.node, tx_hash, True)

        for label, private_key in zip(self.tenant_labels, funding_accounts):
            directory = self._sdk_directory(label)
            directory.mkdir(parents=True, exist_ok=True)
            status_file = directory / "status.json"
            gate = self.gate_class(self.fiber1.client.url)
            self.addCleanup(gate.close)
            if self.complete_opening_before_wallet:
                gate.release()
            subscription_proxy = SubscriptionProxy(self.ws_url)
            self.addCleanup(subscription_proxy.close)
            if isinstance(gate, RetrySignatureGate):
                gate.on_fault = lambda mode, proxy=subscription_proxy: (
                    proxy.pause_subscriptions() if mode == "disconnect" else None
                )
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                control_port = sock.getsockname()[1]
            log = (directory / "agent.log").open("w")
            self.addCleanup(log.close)
            agent_command = [
                str(self.driver_bin),
                "--rpc",
                gate.url,
                "--ws-rpc",
                subscription_proxy.url,
                "--store",
                str(directory / "store"),
                "--status-file",
                str(status_file),
                "--control-addr",
                f"127.0.0.1:{control_port}",
                "--operator-token",
                self.operator_token,
            ]
            agent_command.extend(self.agent_extra_args)
            agent_env = {**os.environ, "LSP_NODE_ID": str(self.public_key)}
            if getattr(self, "cluster_clock", None) is not None:
                self.cluster_clock.apply_to_env(agent_env)
            agent = subprocess.Popen(
                agent_command,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=agent_env,
            )
            self.addCleanup(stop_agent, agent)
            for _ in range(60):
                assert (
                    agent.poll() is None
                ), f"SDK {label} exited; see {directory / 'agent.log'}"
                if status_file.exists():
                    try:
                        status = json.loads(status_file.read_text())
                        break
                    except json.JSONDecodeError:
                        pass
                time.sleep(1)
            else:
                assert (
                    False
                ), f"SDK {label} did not register; see {directory / 'agent.log'}"
            client = FiberRPCClient(
                self.fiber1.client.url,
                {"Authorization": f"Bearer {status['tenant_token']}"},
                try_count=1,
                timeout=self.tenant_rpc_timeout,
            )
            self.fiber1.client.call(
                "lsp_ensure_tenant", [{"tenant_id": status["tenant_id"]}]
            )
            tenant_ensured_at = time.monotonic()
            wallet = self.Ckb_cli.util_key_info_by_private_key(private_key)
            funding_script = self._wallet_lock(wallet)
            shutdown_script = self._tenant_shutdown_script(label, funding_script)
            tenant = {
                "label": label,
                "client": client,
                "gate": gate,
                "subscription_proxy": subscription_proxy,
                "agent": agent,
                "status": status,
                "command": agent_command,
                "control_port": control_port,
                "status_file": status_file,
                "log": log,
                "shutdown_script": shutdown_script,
                "control_calls": [],
                "ensured_at": tenant_ensured_at,
            }
            config = yaml.load(config_path.read_text(), Loader=yaml.BaseLoader)
            scripts = {item["name"]: item for item in config["fiber"]["scripts"]}
            funding_dep_count = len(scripts["FundingLock"]["cell_deps"])
            opened = self.signer_control(
                tenant,
                "open",
                {
                    "params": {
                        **self.channel_open_options,
                        "pubkey": self.public_key,
                        "funding_amount": hex(CHANNEL_FUNDING_CKB),
                        "commitment_fee_rate": hex(1000),
                        "public": False,
                        "shutdown_script": shutdown_script,
                        "funding_lock_script": funding_script,
                        "external_channel_signer": status[
                            "channel_open_signer_material"
                        ],
                    },
                    "funding_lock": scripts["FundingLock"]["script"],
                    "commitment_lock": scripts["CommitmentLock"]["script"],
                    "commitment_cell_deps": funding_dep_count,
                    "ckb_rpc_url": self.node.rpcUrl,
                    "epoch_duration_ms": epoch_duration_ms,
                },
            )
            channel_id = opened["channel_id"]
            tenant["channel_id"] = channel_id
            tenant["private_key"] = private_key
            tenant["opened"] = opened
            opening_context = opened["opening_context"]
            assert opening_context is not None, opened
            remote_shutdown_script = opening_context["remote_shutdown_script"]
            close_fee = self._compute_close_fee(
                shutdown_script, remote_shutdown_script, funding_dep_count
            )

            def _as_int(value):
                return int(value, 16) if isinstance(value, str) else int(value)

            tenant["opening"] = {
                "close_fee": close_fee,
                "remote_shutdown_script": remote_shutdown_script,
                "epoch_duration_ms": epoch_duration_ms,
                "commitment_delay_epoch": _as_int(
                    opening_context["commitment_delay_epoch"]
                ),
                "local_reserved_ckb_amount": _as_int(
                    opening_context["local_reserved_ckb_amount"]
                ),
                "remote_reserved_ckb_amount": _as_int(
                    opening_context["remote_reserved_ckb_amount"]
                ),
            }
            for _ in range(30):
                bound = json.loads(status_file.read_text())
                if channel_id in bound["bound_channel_ids"]:
                    break
                time.sleep(1)
            else:
                assert False, f"SDK {label} did not bind channel {channel_id}"
            if self.submit_external_funding and not self.defer_external_funding:
                if self.complete_opening_before_wallet:
                    self._wait_for_opening_commitment(tenant)
                signed_funding_tx = sign_wallet_funding(
                    self, opened["unsigned_funding_tx"], private_key
                )
                funding = client.call(
                    "submit_signed_funding_tx",
                    [
                        {
                            "channel_id": channel_id,
                            "signed_funding_tx": signed_funding_tx,
                        }
                    ],
                )
                tenant["funding_tx_hash"] = funding["funding_tx_hash"]
            self.tenants.append(tenant)

        if not self.submit_external_funding or self.complete_opening_before_wallet:
            return

        funding_inputs = set()
        for tenant in self.tenants:
            for _ in range(60):
                assert tenant["agent"].poll() is None, f"SDK {tenant['label']} exited"
                if tenant["gate"].captured.is_set():
                    break
                time.sleep(1)
            else:
                assert False, f"SDK {tenant['label']} did not produce a signature"
            before = tenant["client"].call(
                "get_channel_signing_status", [{"channel_id": tenant["channel_id"]}]
            )
            assert before["status"]["type"] == "SignatureRequired", before
            assert (
                tenant["gate"].authorization
                == tenant["client"].other_params["Authorization"]
            )
            assert tenant["gate"].submission["channel_id"] == tenant["channel_id"]
            assert (
                tenant["gate"].submission["request_id"]
                == before["status"]["request_id"]
            )
            tenant["before"] = before
            tenant["state"] = self._channel_state(
                tenant["client"], tenant["channel_id"]
            )
            assert tenant["state"]["state_name"] != "ChannelReady"
            if self.defer_external_funding:
                proposal = copy.deepcopy(tenant["opened"]["unsigned_funding_tx"])
                proposal_inputs = {
                    (
                        item["previous_output"]["tx_hash"],
                        int(item["previous_output"]["index"], 16),
                    )
                    for item in proposal["inputs"]
                }
                assert proposal_inputs and proposal_inputs.isdisjoint(funding_inputs), (
                    "original tenant funding proposals overlap",
                    tenant["label"],
                    proposal_inputs,
                )
                funding_inputs.update(proposal_inputs)
                tenant["funding_proposal"] = proposal
                tenant["funding_proposal_hash"] = raw_transaction_hash(proposal)
                tenant["original_funding_deadline"] = (
                    min(
                        int(row["created_at"], 16) / 1000
                        for row in self._opening_funding_rows(tenant)
                    )
                    + DEFERRED_FUNDING_WINDOW
                )

    def _channel_state(self, client, channel_id):
        channels = client.list_channels({})["channels"]
        matching = [
            channel for channel in channels if channel["channel_id"] == channel_id
        ]
        assert len(matching) == 1, f"expected channel {channel_id}, got {channels}"
        return matching[0]["state"]

    def _opening_funding_rows(self, tenant):
        local = tenant["client"].list_channels({})["channels"]
        assert len(local) == 1 and local[0]["channel_id"] == tenant["channel_id"], local
        public = [
            row
            for row in self.fiber1.client.list_channels({})["channels"]
            if row["channel_id"] == tenant["channel_id"]
        ]
        assert len(public) == 1, (tenant["channel_id"], public)
        return local[0], public[0]

    def _wait_for_opening_commitment(self, tenant, deadline=None):
        verify_after_node = deadline is not None
        if not verify_after_node:
            assert self.signer_control(tenant, "wait-opening-commitment") == {
                "verified": True
            }
            deadline = time.monotonic() + 10
        required = {"OUR_COMMITMENT_SIGNED_SENT", "THEIR_COMMITMENT_SIGNED_SENT"}
        channel = None
        while time.monotonic() < deadline:
            channel = next(
                (
                    row
                    for row in tenant["client"].list_channels({})["channels"]
                    if row["channel_id"] == tenant["channel_id"]
                ),
                None,
            )
            if channel is not None:
                state = channel["state"]
                flags = set(state.get("state_flags", "").split("|"))
                commitment = channel["latest_commitment_transaction_hash"]
                if (
                    state["state_name"] == "SigningCommitment"
                    and required <= flags
                    and commitment
                ):
                    if verify_after_node:
                        status = tenant["client"].call(
                            "get_channel_signing_status",
                            [{"channel_id": tenant["channel_id"]}],
                        )
                        if status["status"]["type"] != "NoSignatureRequired":
                            time.sleep(0.2)
                            continue
                        assert self.signer_control(
                            tenant, "wait-opening-commitment"
                        ) == {"verified": True}
                        assert (
                            time.monotonic() < deadline
                        ), "late opening commitment verification"
                    return
            time.sleep(0.2)
        raise AssertionError(
            f"Channel did not finish opening commitment before wallet funding: {channel}"
        )

    def _submit_deferred_funding(self, tenant, deadline):
        assert self.defer_external_funding
        assert (
            "funding_tx_hash" not in tenant
            and "wallet_submission_started" not in tenant
        )
        self._wait_for_opening_commitment(tenant, deadline)
        proposal = tenant["funding_proposal"]
        remaining = min(10, deadline - time.monotonic())
        assert remaining > 0, "opening budget exhausted before wallet signing"
        signed = sign_wallet_funding(self, proposal, tenant["private_key"])
        assert all(signed[field] == proposal[field] for field in RAW_FUNDING_FIELDS)
        assert (
            self._now_s() < tenant["original_funding_deadline"]
        ), "original external funding window expired"
        remaining = min(10, deadline - time.monotonic())
        assert remaining > 0, "opening budget exhausted before wallet submission"
        tenant["wallet_submission_started"] = time.monotonic()
        receipt = direct_tenant_rpc(
            tenant["client"],
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "submit_signed_funding_tx",
                "params": [
                    {"channel_id": tenant["channel_id"], "signed_funding_tx": signed}
                ],
            },
            remaining,
        )
        body = receipt["body"]
        assert receipt["http_status"] == 200 and body is not None, receipt
        assert (
            body.get("jsonrpc") == "2.0"
            and body.get("id") == 42
            and "error" not in body
        ), receipt
        funding = body["result"]
        assert funding["channel_id"] == tenant["channel_id"], funding
        assert funding["funding_tx_hash"] == tenant["funding_proposal_hash"], funding
        assert (
            time.monotonic() < deadline
        ), "wallet submission returned after opening deadline"
        tenant["funding_tx_hash"] = funding["funding_tx_hash"]

    def _assert_original_funding_confirmed(self, tenant):
        funding_hash = tenant["funding_tx_hash"]
        local, public = self._opening_funding_rows(tenant)
        assert (
            local["state"]["state_name"]
            == public["state"]["state_name"]
            == "ChannelReady"
        )
        assert (
            local["channel_outpoint"]
            == public["channel_outpoint"]
            == funding_hash + "00000000"
        )
        committed = self.node.getClient().get_transaction(funding_hash)
        assert committed["tx_status"]["status"] == "committed", committed
        tx = committed["transaction"]
        assert tx["hash"] == funding_hash
        assert all(
            tx[field] == tenant["funding_proposal"][field]
            for field in RAW_FUNDING_FIELDS
        ), tx

    def _current_host_channels(self, channels):
        before = getattr(self, "_host_channel_ids_before", set())
        return [c for c in channels if c["channel_id"] not in before]

    def signer_control(self, tenant, operation, values=None):
        payload = {
            "operation": operation,
            "channel_id": tenant.get("channel_id"),
            **(values or {}),
        }
        with socket.create_connection(
            ("127.0.0.1", tenant["control_port"]), timeout=20
        ) as connection:
            connection.sendall((json.dumps(payload) + "\n").encode())
            with connection.makefile("r") as stream:
                reply = json.loads(stream.readline())
        assert "error" not in reply, reply
        tenant["control_calls"].append((operation, time.monotonic()))
        return reply["result"]


@pytest.mark.usefixtures("lsp_sdk_driver")
class LspTestBase(_LspTenantMixin, FiberTest):
    """Per-method isolated Fiber nodes + fresh Hosted LSP tenants."""

    def setup_method(self, method):
        self.did_pass = None
        _start_lsp_node_pair(
            self,
            fiber_config_extra=self.fiber_config_extra,
            lsp_config_extra=self.lsp_config_extra,
            default_max_tenants=2,
        )

    def setUp(self):
        self._setup_tenants()

    def teardown_method(self, method):
        try:
            self.node.stop_miner()
        finally:
            for fiber in reversed(getattr(self, "fibers", [])):
                try:
                    if getattr(fiber, "process", None) is not None:
                        fiber.force_stop()
                finally:
                    fiber.clean()


@pytest.mark.usefixtures("lsp_sdk_driver")
class SharedLspTestBase(_LspTenantMixin, SharedFiberTest):
    """Class-shared CKB + Public T + P; each test method creates fresh tenants/channels."""

    shared_max_active_tenants = 32

    @classmethod
    def setup_class(cls):
        FiberTest.setup_class.__func__(cls)
        try:
            _start_lsp_node_pair(
                cls,
                fiber_config_extra=cls.fiber_config_extra,
                lsp_config_extra=cls.lsp_config_extra,
                default_max_tenants=cls.shared_max_active_tenants,
            )
        except BaseException:
            cls.teardown_class()
            raise

    def setup_method(self, method):
        CkbTest.setup_method(self, method)

    def setUp(self):
        self._setup_tenants()

    def teardown_method(self, method):
        CkbTest.teardown_method(self, method)

    @classmethod
    def teardown_class(cls):
        for fiber in reversed(getattr(cls, "fibers", [])):
            try:
                if getattr(fiber, "process", None) is not None:
                    fiber.force_stop()
            finally:
                fiber.clean()
        FiberTest.teardown_class.__func__(cls)


class _ChannelSigningMixin:
    tenant_labels = ("A",)
    gate_class = RetrySignatureGate
    tenant_rpc_timeout = 10
    channel_open_options = {"commitment_delay_epoch": "0x10000000001"}
    opening_window_seconds = 86400
    opening_window_margin = 180

    def setUp(self):
        super().setUp()
        self.tenant = self.tenants[0]
        self.client = self.tenant["client"]
        self.channel_id = self.tenant["channel_id"]
        self.gate = self.tenant["gate"]
        self.subscription_proxy = self.tenant["subscription_proxy"]
        created = int(self._channel(self.client)["created_at"], 16) / 1000
        opening_deadline = created + self.opening_window_seconds
        if self.defer_external_funding:
            opening_deadline = min(
                opening_deadline, self.tenant["original_funding_deadline"]
            )
        assert opening_deadline - self._now_s() >= self.opening_window_margin

    def _channel(self, client, channel_id=None):
        channel_id = channel_id or self.channel_id
        channels = client.list_channels({})["channels"]
        found = [item for item in channels if item["channel_id"] == channel_id]
        assert len(found) == 1, channels
        return found[0]

    def _status(self):
        return self.client.call(
            "get_channel_signing_status", [{"channel_id": self.channel_id}]
        )["status"]

    def _pending(self, previous=None):
        deadline = time.monotonic() + 60
        status = None
        while time.monotonic() < deadline:
            assert self.tenant["agent"].poll() is None
            assert not self.gate.errors, self.gate.errors
            status = self._status()
            if status["type"] == "SignatureRequired":
                request_id = status["request_id"]
                with self.gate.lock:
                    submission = copy.deepcopy(self.gate.submissions.get(request_id))
                if request_id != previous and submission is not None:
                    return status, submission
            time.sleep(0.2)
        assert False, f"SDK did not prepare the next signature: {status}"

    def _submit(self, submission, expected="Applied"):
        # Direct to FNN: the gate must never fabricate an idempotency result.
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(
                self.client.url,
                headers=self.client.other_params,
                json={
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "submit_channel_signature",
                    "params": [submission],
                },
                timeout=10,
            )
        response.raise_for_status()
        body = response.json()
        if expected is None:
            assert "result" not in body, body
            assert body.get("error", {}).get("code") == -32000, body
        else:
            assert "error" not in body, body
            assert body["result"] == {"type": expected}, body
        return body

    def _apply_and_pause_next(self):
        first, submission = self._pending()
        self._submit(submission)
        following, _ = self._pending(previous=first["request_id"])
        return submission, following

    def _snapshot(self, client, channel_id=None):
        channel = self._channel(client, channel_id)
        return {
            key: channel[key]
            for key in (
                "channel_id",
                "channel_outpoint",
                "state",
                "local_balance",
                "remote_balance",
                "offered_tlc_balance",
                "received_tlc_balance",
                "pending_tlcs",
                "latest_commitment_transaction_hash",
            )
        }

    def _finish_opening(self):
        deadline = time.monotonic() + 120
        self.gate.release()
        if self.defer_external_funding:
            self._submit_deferred_funding(self.tenant, deadline)
        local = public = None
        while time.monotonic() < deadline:
            assert self.tenant["agent"].poll() is None
            assert not self.gate.errors, self.gate.errors
            local = self._channel(self.client)
            public = self._channel(self.fiber1.client)
            if (
                local["state"]["state_name"]
                == public["state"]["state_name"]
                == "ChannelReady"
                and self._status()["type"] == "NoSignatureRequired"
            ):
                break
            time.sleep(1)
        else:
            current = self._status()
            log_tail = (
                self.tenant["status_file"]
                .with_name("agent.log")
                .read_text()
                .splitlines()[-5:]
            )
            assert False, (
                f"opening did not finish: tenant={local and local['state']}, "
                f"public={public and public['state']}; status={current}; SDK log={log_tail}"
            )
        assert len(self.client.list_channels({})["channels"]) == 1
        assert local["channel_outpoint"] == public["channel_outpoint"]
        assert local["channel_outpoint"] is not None
        funding_outpoint = bytes.fromhex(local["channel_outpoint"][2:])
        assert len(funding_outpoint) == 36
        assert "0x" + funding_outpoint[:32].hex() == self.tenant["funding_tx_hash"]
        transaction = self.node.getClient().get_transaction(
            "0x" + funding_outpoint[:32].hex()
        )
        assert transaction["tx_status"]["status"] == "committed", transaction
        assert not local["pending_tlcs"] and not public["pending_tlcs"]
        if self.defer_external_funding:
            self._assert_original_funding_confirmed(self.tenant)
            assert time.monotonic() < deadline, "opening confirmed after deadline"

    def _wait_for_fault_resubscription(self):
        """Observe this SDK's new subscribe attempt after an HTTP fault."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            assert self.tenant["agent"].poll() is None
            assert not self.gate.errors, self.gate.errors
            assert not self.subscription_proxy.errors, self.subscription_proxy.errors
            fault_at = self.gate.fault_started
            if fault_at is not None:
                for (
                    at,
                    connection,
                    request,
                ) in self.subscription_proxy.subscribe_attempts():
                    if (
                        connection.started >= fault_at
                        and at >= fault_at
                        and request["params"][0] == "channel_signing"
                    ):
                        return at, connection, request
            time.sleep(0.1)
        assert False, "SDK did not reconnect and subscribe after the HTTP fault"

    def _wait_for_subscription_request(self, pending, after, timeout=60):
        """Require a new SDK connection, accepted subscription, and exact delivery."""
        deadline = time.monotonic() + timeout
        expected = {
            "type": "channel_signing",
            "data": {"channel_id": self.channel_id, "status": pending},
        }
        while time.monotonic() < deadline:
            assert self.tenant["agent"].poll() is None
            assert not self.subscription_proxy.errors, self.subscription_proxy.errors
            for (
                accepted,
                connection,
                identity,
                topic,
            ) in self.subscription_proxy.successful_subscriptions():
                if (
                    connection.started < after
                    or accepted < after
                    or topic != "channel_signing"
                ):
                    continue
                for delivered, sub_id, event in connection.delivered_frames():
                    if (
                        delivered >= after
                        and type(sub_id) is type(identity)
                        and sub_id == identity
                        and event == expected
                    ):
                        return connection, identity
            time.sleep(0.1)
        assert False, f"new SDK subscription did not deliver original request {pending}"


class ChannelSigningTestBase(_ChannelSigningMixin, LspTestBase):
    """Per-method isolated channel-signing test base."""


class SharedChannelSigningTestBase(_ChannelSigningMixin, SharedLspTestBase):
    """Class-shared CKB/FNN channel-signing test base with per-method tenants."""
