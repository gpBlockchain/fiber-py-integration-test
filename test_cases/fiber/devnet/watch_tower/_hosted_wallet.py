"""Test-side Hosted LSP wallet and CKB signing through public interfaces."""

from copy import deepcopy
import json
import os
from pathlib import Path
import select
import subprocess
from tempfile import NamedTemporaryFile
from textwrap import indent

import requests
import yaml

from framework.basic_fiber import COMMIT_LOCK_ARGS, TYPE_CONTRACT_CODE_HASH
from framework.fiber_rpc import FiberRPCClient
from framework.helper.ckb_cli import tx_sign_inputs
from framework.helper.fiber_ops import wait_for_result
from framework.helper.settlement_witness import CKB
from framework.test_fiber import Fiber, FiberConfigPath
from framework.util import get_project_root

ROOT = Path(get_project_root())
BISCUIT_PUBLIC_KEY = (
    "ed25519/17b172749be74276f0ed35a5d0685752684a3c5722114bba447a2f301136db79"
)


def prepare_hosted_commitment_contract(test):
    """Install the trusted rc2 commitment code in the freshly extracted devnet."""
    chain = test.node.getClient()
    binary = ROOT / "source/contract/fiber/commitment-lock"
    expected = "0x" + binary.read_bytes().hex()
    type_script = {
        "code_hash": TYPE_CONTRACT_CODE_HASH,
        "hash_type": "type",
        "args": COMMIT_LOCK_ARGS,
    }

    def contract_cells():
        cells = chain.get_cells(
            {
                "script": type_script,
                "script_type": "type",
                "script_search_mode": "exact",
                "with_data": True,
            },
            "asc",
            "0x2",
            None,
        )["objects"]
        assert len(cells) <= 1, "commitment code Type ID must be unique"
        return cells

    (current,) = wait_for_result("devnet 已索引承诺锁代码", contract_cells, timeout=30)
    point = current["out_point"]
    live = chain.get_live_cell(point["index"], point["tx_hash"], True)
    assert live["status"] == "live" and live["cell"]["output"]["type"] == type_script
    if live["cell"]["data"]["content"] == expected:
        return

    tx_hash = test.Contract.upgrade_ckb_type_contract(
        test.Config.MINER_PRIVATE_1,
        str(binary),
        point["tx_hash"],
        int(point["index"], 16),
        fee=200_000,
        api_url=test.node.rpcUrl,
    )
    confirmed = test.Miner.miner_until_tx_committed(test.node, tx_hash)
    assert confirmed["tx_status"]["status"] == "committed", confirmed
    block_hash = confirmed["tx_status"]["block_hash"]
    header = chain.call("get_header", [block_hash])
    assert chain.get_block_hash(header["number"]) == block_hash
    tx = confirmed["transaction"]
    assert any(item["previous_output"] == point for item in tx["inputs"])
    assert tx["outputs"][0]["type"] == type_script
    assert tx["outputs"][0]["lock"] == current["output"]["lock"]
    assert tx["outputs_data"][0] == expected
    live = chain.get_live_cell("0x0", tx_hash, True)
    assert live["status"] == "live" and live["cell"]["data"]["content"] == expected
    installed = {"tx_hash": tx_hash, "index": "0x0"}
    wait_for_result(
        "devnet 已索引更新后的承诺锁代码",
        lambda: any(cell["out_point"] == installed for cell in contract_cells()),
        timeout=30,
    )


def rpc(url, method, params=(), token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(
            url,
            headers=headers,
            json={"id": 1, "jsonrpc": "2.0", "method": method, "params": list(params)},
            timeout=10,
        )
        response.raise_for_status()
        result = response.json()
    assert "error" not in result, (method, result.get("error"))
    return result["result"]


def configure_udt_whitelist(fiber, udt, udt_dep):
    """Add the deployed Simple UDT to a node's rendered devnet configuration."""
    path = Path(fiber.fiber_config_path)
    config = path.read_text()
    whitelist = "\n  udt_whitelist:\n"
    entry = yaml.safe_dump(
        [
            {
                "name": "HostedSimpleUDT",
                "script": udt,
                "cell_deps": [{"cell_dep": udt_dep}],
                "auto_accept_amount": 0,
            }
        ],
        sort_keys=False,
    )
    if whitelist in config:
        assert config.count(whitelist) == 1
        config = config.replace(whitelist, whitelist + indent(entry, "    "))
    else:
        assert config.count("\nckb:\n") == 1
        config = config.replace(
            "\nckb:\n", "\nckb:" + whitelist + indent(entry, "    ")
        )
    path.write_text(config)


def start_hosted_public_node(
    test,
    private_key,
    *,
    udt=None,
    udt_dep=None,
    max_active_tenants=2,
    extra_env=None,
):
    """Start a normal FNN with an operator token for this isolated devnet."""
    wallet_assets = test.hosted_wallet_assets
    index = len(test.new_fibers)
    public_t = Fiber.init_by_port(
        FiberConfigPath.CURRENT_DEV,
        private_key,
        f"fiber/node{3 + index}",
        str(test.extra_fiber_rpc_port + index),
        str(test.extra_fiber_p2p_port + index),
    )
    if extra_env:
        public_t.extra_env.update(extra_env)
    elif getattr(test, "cluster_clock", None) is not None:
        test.cluster_clock.apply_to_env(public_t.extra_env)
    test.fibers.append(public_t)
    test.new_fibers.append(public_t)
    public_t.prepare(
        update_config={
            "ckb_rpc_url": test.node.rpcUrl,
            "fiber_auto_accept_channel_ckb_funding_amount": 50_000_000_000,
            "fiber_watchtower_check_interval_seconds": 3,
        }
    )
    config_path = Path(public_t.fiber_config_path)
    config = config_path.read_text()
    # Keep the repository template's hexadecimal YAML fields as rendered.
    assert config.count("\nservices:\n") == 1
    assert config.count("\nrpc:\n") == 1
    assert config.count("\n  enabled_modules:\n") == 1
    config = config.replace("\nservices:\n", "\nservices:\n  - lsp\n")
    config = config.replace(
        "\n  enabled_modules:\n", "\n  enabled_modules:\n    - lsp\n"
    )
    config = config.replace(
        "\nrpc:\n",
        "\nrpc:\n"
        f"  biscuit_public_key: {BISCUIT_PUBLIC_KEY}\n"
        f"  biscuit_private_key_path: {json.dumps(str(wallet_assets / 'biscuit-private-key'))}\n",
    )
    config_path.write_text(
        config + f"\nlsp:\n  max_active_tenants: {max_active_tenants}\n"
    )
    if udt is not None:
        configure_udt_whitelist(public_t, udt, udt_dep)
    operator_token = (wallet_assets / "lsp-operator-token").read_text().strip()
    public_t.client = FiberRPCClient(
        public_t.client.url,
        {"Authorization": f"Bearer {operator_token}"},
        timeout=10,
        try_count=1,
    )
    public_t.start(fnn_log_level=test.fnn_log_level, timeout=30)
    return public_t, operator_token


class HostedWallet:
    """Keep an application-side SDK signer alive across protocol transitions."""

    def __init__(
        self,
        public_t,
        ckb_rpc,
        operator_token,
        wallet_assets,
        *,
        store_name="hosted-wallet",
        extra_env=None,
    ):
        self.public_t = public_t
        self.ckb_rpc = ckb_rpc
        self.url = public_t.get_client().url
        self.operator_token = operator_token
        self.binary = wallet_assets / "hosted_wallet"
        self.store = Path(public_t.tmp_path) / store_name
        self.log = self.store / "wallet.log"
        self.extra_env = dict(extra_env or {})

    def __enter__(self):
        self.store.mkdir(parents=True, exist_ok=True)
        token_file = self.store / "operator-token"
        with token_file.open("x", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(self.operator_token)
        env = {**os.environ, **self.extra_env} if self.extra_env else None
        with self.log.open("w", encoding="utf-8") as log:
            self.process = subprocess.Popen(
                [
                    str(self.binary),
                    "--rpc",
                    self.url,
                    "--ckb-rpc",
                    self.ckb_rpc,
                    "--operator-token-file",
                    str(token_file),
                    "--lsp-node-id",
                    self.public_t.get_pubkey(),
                    "--store",
                    str(self.store),
                    "--contracts-dir",
                    str(ROOT / "source/contract/fiber"),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                bufsize=1,
                env=env,
            )
        try:
            self.status = self.call("initialize")
            self.tenant_token = self.status["tenant_token"]
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        finally:
            self.process.stdout.close()

    def call(self, operation, *, timeout=20, expect_error=False, **params):
        stdin = self.process.stdin
        stdout = self.process.stdout
        assert self.process.poll() is None, (operation, self.log.read_text()[-4000:])
        stdin.write(json.dumps({"operation": operation, **params}) + "\n")
        stdin.flush()
        ready, _, _ = select.select([stdout], [], [], timeout)
        assert ready, f"wallet operation {operation} timed out: {self.log}"
        message = stdout.readline()
        assert message, (operation, self.log.read_text()[-4000:])
        reply = json.loads(message)
        if expect_error:
            assert "error" in reply, (operation, reply)
            return reply["error"]
        assert "error" not in reply, (operation, reply.get("error"))
        return reply["result"]

    def tenant_rpc(self, method, params=()):
        return rpc(
            self.url,
            method,
            [params] if isinstance(params, dict) else params,
            self.tenant_token,
        )

    def configure_chain(self, test, *, udt=None, udt_dep=None):
        """Resolve trusted fixture scripts without taking them from a FNN response."""
        config = yaml.load(
            Path(self.public_t.fiber_config_path).read_text(), Loader=yaml.BaseLoader
        )
        scripts = {item["name"]: item for item in config["fiber"]["scripts"]}
        chain = test.node.getClient()

        def resolve_deps(script):
            deps = []
            for dep in script["cell_deps"]:
                if "cell_dep" in dep:
                    deps.append(dep["cell_dep"])
                    continue
                cells = rpc(
                    self.ckb_rpc,
                    "get_cells",
                    [
                        {
                            "script": dep["type_id"],
                            "script_type": "type",
                            "script_search_mode": "exact",
                        },
                        "asc",
                        "0x2",
                    ],
                )["objects"]
                assert len(cells) == 1, (script["name"], cells)
                deps.append({"out_point": cells[0]["out_point"], "dep_type": "code"})
            return deps

        return self.call(
            "configure",
            funding_lock=scripts["FundingLock"]["script"],
            commitment_lock=scripts["CommitmentLock"]["script"],
            funding_deps=resolve_deps(scripts["FundingLock"]),
            settlement_deps=resolve_deps(scripts["CommitmentLock"])
            + [_sighash_dep(chain)],
            udt={"script": udt, "dep": udt_dep} if udt is not None else None,
            epoch_duration_ms=int(chain.get_consensus()["epoch_duration_target"], 16)
            * 1000,
        )


def _sighash_dep(chain):
    return {
        "dep_type": "dep_group",
        "out_point": {
            "tx_hash": chain.get_block_by_number("0x0")["transactions"][1]["hash"],
            "index": "0x0",
        },
    }


def _sign_hosted_claim_inputs(wallet_key, tx_file, api_url):
    # The commitment lock is outside the CLI's standard wallet input groups.
    # FNN and CKB still validate the complete claim on submission.
    with NamedTemporaryFile(mode="w", prefix="fiber-ckb-key-") as key_file:
        print(wallet_key, file=key_file, flush=True)
        return json.loads(
            subprocess.check_output(
                [
                    str(ROOT / "source/ckb-cli"),
                    "tx",
                    "sign-inputs",
                    "--skip-check",
                    "--tx-file",
                    tx_file,
                    "--output-format",
                    "json",
                    "--privkey-path",
                    key_file.name,
                ],
                env={**os.environ, "API_URL": api_url},
                text=True,
                timeout=15,
            )
        )


def sign_wallet_funding(test, tx, wallet_key, *, mixed_locks=False):
    """Sign the secp input group and preserve all other witness fields."""
    funded = deepcopy(tx)
    lock = test.get_account_script(wallet_key)
    chain = test.node.getClient()
    indexes = []
    for i, item in enumerate(funded["inputs"]):
        outpoint = item["previous_output"]
        output = chain.get_live_cell(outpoint["index"], outpoint["tx_hash"], False)
        assert output["status"] == "live", outpoint
        if output["cell"]["output"]["lock"] == lock:
            indexes.append(i)
    assert indexes, "transaction has no input controlled by the tenant wallet key"

    with NamedTemporaryFile(mode="w", suffix=".json") as tx_file:
        json.dump(
            {"transaction": funded, "multisig_configs": {}, "signatures": {}}, tx_file
        )
        tx_file.flush()
        sign_inputs = _sign_hosted_claim_inputs if mixed_locks else tx_sign_inputs
        signatures = sign_inputs(wallet_key, tx_file.name, test.node.rpcUrl)
    assert len(signatures) == 1 and signatures[0]["lock-arg"] == lock["args"]
    signature = signatures[0]["signature"].removeprefix("0x")
    assert len(signature) == 130
    witnesses = funded.setdefault("witnesses", [])
    witnesses.extend(["0x"] * (len(funded["inputs"]) - len(witnesses)))
    # Molecule WitnessArgs with exactly one 65-byte lock and no type fields.
    witnesses[indexes[0]] = "0x5500000010000000550000005500000041000000" + signature
    return funded


def fund_self_funded_claim(template_tx, payout_lock, fee):
    """Deduct fee directly from a sufficiently large CKB payout without extra inputs."""
    funded = deepcopy(template_tx)
    payout = funded["outputs"][-1]
    payout["lock"] = payout_lock
    payout["capacity"] = hex(int(payout["capacity"], 16) - fee)
    return funded


def fund_ckb_claim(
    test,
    template_tx,
    backup_outpoint,
    backup_capacity,
    payout_lock,
    wallet_key,
    fee,
    *,
    input_since="0x0",
):
    """Consolidate the exact CKB claim and the tenant's reserve into one output."""
    funded = deepcopy(template_tx)
    funded["inputs"].append({"previous_output": backup_outpoint, "since": input_since})
    payout = funded["outputs"][-1]
    payout["lock"] = payout_lock
    payout["capacity"] = hex(int(payout["capacity"], 16) + backup_capacity - fee)
    return _sign_claim(test, funded, wallet_key)


def fund_udt_claim(
    test, template_tx, backup_outpoint, backup_capacity, payout_lock, wallet_key, fee
):
    """Fund a new typed payout and return the tenant's remaining CKB as change."""
    funded = deepcopy(template_tx)
    funded["inputs"].append({"previous_output": backup_outpoint, "since": "0x0"})
    payout = funded["outputs"][-1]
    payout["lock"] = payout_lock
    # Occupied bytes are capacity (8), two Scripts (32-byte hash, hash type,
    # args), and the output data. Molecule serialization overhead is excluded.
    lock_args = len(bytes.fromhex(payout_lock["args"][2:]))
    type_args = len(bytes.fromhex(payout["type"]["args"][2:]))
    data_length = len(bytes.fromhex(funded["outputs_data"][-1][2:]))
    payout_capacity = (8 + 2 * 33 + lock_args + type_args + data_length) * CKB
    change = backup_capacity - payout_capacity - fee
    assert change >= (8 + 33 + lock_args) * CKB, "tenant reserve cannot fund UDT change"
    payout["capacity"] = hex(payout_capacity)
    funded["outputs"].append(
        {"capacity": hex(change), "lock": payout_lock, "type": None}
    )
    funded["outputs_data"].append("0x")
    return _sign_claim(test, funded, wallet_key)


def _sign_claim(test, funded, wallet_key):
    sighash_dep = _sighash_dep(test.node.getClient())
    if sighash_dep not in funded["cell_deps"]:
        funded["cell_deps"].append(sighash_dep)
    return sign_wallet_funding(test, funded, wallet_key, mixed_locks=True)
