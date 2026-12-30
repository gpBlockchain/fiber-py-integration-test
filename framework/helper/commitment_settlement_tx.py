"""Pure-Python CKB commitment-lock settlement tx signing & Watchtower RPC recorder.

Provides reusable, black-box helpers for constructing and signing consensus-valid
CKB ``commitment-lock`` settlement transactions (including multi-input layouts and
fee-deducted 0-UDT successor outputs) against unmodified ``fnn`` nodes using
standard ``standalone_watchtower_rpc_url`` payloads and ``ckb-cli util sign-message``.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
import time

from framework.basic_fiber import (
    COMMIT_LOCK_ARGS,
    TYPE_CONTRACT_CODE_HASH,
    XUDT_TX_HASH,
)
from framework.helper.ckb_cli import _cli_with_private_key
from framework.helper.settlement_witness import SettlementWitness

XUDT_COMPATIBLE_WITNESS = bytes([16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0, 16, 0, 0, 0])
CKB_AUTH_TX_HASH = "0x8b04bddc0dc0c471caff7c8ef88f8b91ee30b95a78f159eeb499208bb3bde710"

_HASH_TYPE_BYTE = {
    "data": 0,
    "type": 1,
    "data1": 2,
    "data2": 4,
}
_DEP_TYPE_BYTE = {
    "code": 0,
    "dep_type_code": 0,
    "dep_group": 1,
}


def blake2b_256(data: bytes) -> bytes:
    """Compute CKB default blake2b-256 digest."""
    return hashlib.blake2b(data, digest_size=32, person=b"ckb-default-hash").digest()


def blake160(data: bytes) -> bytes:
    """Compute CKB blake160 (first 20 bytes of CKB blake2b-256)."""
    return blake2b_256(data)[:20]


def _hex_bytes(value: str) -> bytes:
    return bytes.fromhex(value.removeprefix("0x"))


def _hex_int(value: str | int) -> int:
    return int(value, 16) if isinstance(value, str) else int(value)


def pack_uint32(value: int) -> bytes:
    return value.to_bytes(4, "little")


def pack_uint64(value: int) -> bytes:
    return value.to_bytes(8, "little")


def pack_bytes(data: bytes) -> bytes:
    return pack_uint32(len(data)) + data


def pack_fixvec(items: list[bytes]) -> bytes:
    return pack_uint32(len(items)) + b"".join(items)


def pack_dynvec(items: list[bytes]) -> bytes:
    header_size = 4 + 4 * len(items)
    offsets = []
    pos = header_size
    for item in items:
        offsets.append(pack_uint32(pos))
        pos += len(item)
    return pack_uint32(pos) + b"".join(offsets) + b"".join(items)


def pack_table(fields: list[bytes]) -> bytes:
    return pack_dynvec(fields)


def pack_script(script: dict) -> bytes:
    code_hash = _hex_bytes(script["code_hash"])
    assert len(code_hash) == 32, script
    hash_type = bytes([_HASH_TYPE_BYTE[script["hash_type"]]])
    args = pack_bytes(_hex_bytes(script["args"]))
    return pack_table([code_hash, hash_type, args])


def pack_out_point(out_point: dict) -> bytes:
    tx_hash = _hex_bytes(out_point["tx_hash"])
    assert len(tx_hash) == 32, out_point
    return tx_hash + pack_uint32(_hex_int(out_point["index"]))


def pack_cell_dep(dep: dict) -> bytes:
    return pack_out_point(dep["out_point"]) + bytes([_DEP_TYPE_BYTE[dep["dep_type"]]])


def pack_cell_input(inp: dict) -> bytes:
    return pack_uint64(_hex_int(inp["since"])) + pack_out_point(inp["previous_output"])


def pack_cell_output(output: dict) -> bytes:
    capacity = pack_uint64(_hex_int(output["capacity"]))
    lock = pack_script(output["lock"])
    type_opt = pack_script(output["type"]) if output.get("type") is not None else b""
    return pack_table([capacity, lock, type_opt])


def pack_raw_transaction(tx: dict, *, include_cell_deps: bool = True) -> bytes:
    """Serialize a CKB RPC transaction dict's RawTransaction in Molecule format."""
    version = pack_uint32(_hex_int(tx["version"]))
    cell_deps = pack_fixvec(
        [pack_cell_dep(d) for d in tx["cell_deps"]] if include_cell_deps else []
    )
    header_deps = pack_fixvec([_hex_bytes(h) for h in tx["header_deps"]])
    inputs = pack_fixvec([pack_cell_input(i) for i in tx["inputs"]])
    outputs = pack_dynvec([pack_cell_output(o) for o in tx["outputs"]])
    outputs_data = pack_dynvec([pack_bytes(_hex_bytes(d)) for d in tx["outputs_data"]])
    return pack_table([version, cell_deps, header_deps, inputs, outputs, outputs_data])


def pack_witness_args(
    lock: bytes | None = None,
    input_type: bytes | None = None,
    output_type: bytes | None = None,
) -> bytes:
    """Serialize CKB WitnessArgs in Molecule format."""
    return pack_table(
        [
            pack_bytes(lock) if lock is not None else b"",
            pack_bytes(input_type) if input_type is not None else b"",
            pack_bytes(output_type) if output_type is not None else b"",
        ]
    )


def sign_recoverable_message(private_key: str, message_32: bytes) -> bytes:
    """Sign a 32-byte digest with recoverable secp256k1 via ckb-cli (65 bytes)."""
    assert len(message_32) == 32, len(message_32)
    key_hex = private_key.removeprefix("0x")
    raw = _cli_with_private_key(
        key_hex,
        "util",
        "sign-message",
        "--recoverable",
        "--message",
        "0x" + message_32.hex(),
        "--local-only",
        "--output-format",
        "json",
    )
    sig_hex = json.loads(raw)["signature"]
    sig = _hex_bytes(sig_hex)
    assert len(sig) == 65, sig_hex
    return sig


def pubkey_from_privkey(private_key: str) -> bytes:
    """Derive 33-byte compressed secp256k1 pubkey via ckb-cli."""
    key_hex = private_key.removeprefix("0x")
    raw = _cli_with_private_key(
        key_hex,
        "util",
        "key-info",
        "--output-format",
        "json",
    )
    pub_hex = json.loads(raw)["pubkey"]
    pub = _hex_bytes(pub_hex)
    assert len(pub) == 33, pub_hex
    return pub


def encode_settlement_body(
    settlement_data: dict,
    local_settlement_pubkey: bytes,
    remote_settlement_pubkey: bytes,
    *,
    for_remote: bool,
) -> bytes:
    """Encode the V2 settlement witness body committed by commitment-lock args[36:56]."""
    tlcs = settlement_data.get("tlcs", [])
    parts = [bytes([len(tlcs)])]
    for tlc in tlcs:
        algo_name = tlc["hash_algorithm"]
        algo_byte = 0 if algo_name in ("ckb_hash", "CkbHash") else 1
        tlc_id = tlc["tlc_id"]
        is_received = "Received" in tlc_id if isinstance(tlc_id, dict) else False
        tlc_type = (algo_byte << 1) + (1 if is_received else 0)
        amount = _hex_int(tlc["payment_amount"])
        payment_hash = _hex_bytes(tlc["payment_hash"])
        assert len(payment_hash) == 32, tlc
        if tlc.get("local_key_pubkey"):
            local_tlc_pub = _hex_bytes(tlc["local_key_pubkey"])
        else:
            local_tlc_pub = pubkey_from_privkey(tlc["local_key"])
        remote_tlc_pub = _hex_bytes(tlc["remote_key"])
        keys = (
            (remote_tlc_pub, local_tlc_pub)
            if for_remote
            else (local_tlc_pub, remote_tlc_pub)
        )
        expiry_ms = _hex_int(tlc["expiry"])
        expiry_since = 0x4000000000000000 | (expiry_ms // 1000)
        parts.extend(
            [
                bytes([tlc_type]),
                amount.to_bytes(16, "little"),
                payment_hash,
                blake160(keys[0]),
                blake160(keys[1]),
                pack_uint64(expiry_since),
            ]
        )

    local_amount = _hex_int(settlement_data["local_amount"])
    remote_amount = _hex_int(settlement_data["remote_amount"])
    sides = (
        [
            (remote_settlement_pubkey, remote_amount),
            (local_settlement_pubkey, local_amount),
        ]
        if for_remote
        else [
            (local_settlement_pubkey, local_amount),
            (remote_settlement_pubkey, remote_amount),
        ]
    )
    for pub, amount in sides:
        parts.append(blake160(pub))
        parts.append(amount.to_bytes(16, "little"))
    return b"".join(parts)


def advance_settlement_witness_body(witness_hex: str) -> bytes:
    """Compute the next settlement witness body after applying unlocks in ``witness_hex``."""
    sw = SettlementWitness.from_hex(witness_hex, version="v1")
    settled_indices = set()
    for unlock in sw.unlocks:
        if unlock.unlock_type == 0xFF:
            sw.local_amount = 0
            sw.local_pubkey_hash = bytes(20)
        elif unlock.unlock_type == 0xFE:
            sw.remote_amount = 0
            sw.remote_pubkey_hash = bytes(20)
        else:
            assert 0 <= unlock.unlock_type < len(sw.tlcs), unlock
            settled_indices.add(unlock.unlock_type)
    sw.tlcs = [t for idx, t in enumerate(sw.tlcs) if idx not in settled_indices]
    sw.unlocks = []
    # Strip 16-byte XUDT prefix and 1-byte unlock_count to return raw body.
    return _hex_bytes(sw.to_hex())[17:]


def build_signed_settlement_tx(
    *,
    cell_deps: list[dict],
    commitment_input: dict,
    fee_input: dict,
    fee_privkey: str,
    outputs: list[dict],
    outputs_data: list[str],
    settlement_body: bytes,
    unlocks: list[tuple[int, str, bytes | None]],
    commitment_input_index: int = 1,
) -> dict:
    """Build and sign a 2-input CKB commitment-lock settlement tx."""
    assert commitment_input_index in (0, 1), commitment_input_index
    inputs = (
        [commitment_input, fee_input]
        if commitment_input_index == 0
        else [fee_input, commitment_input]
    )
    base_tx = {
        "version": "0x0",
        "cell_deps": cell_deps,
        "header_deps": [],
        "inputs": inputs,
        "outputs": outputs,
        "outputs_data": outputs_data,
        "witnesses": ["0x", "0x"],
    }

    # Commitment-lock signs blake2b_256(RawTransaction with empty cell_deps).
    commit_digest = blake2b_256(pack_raw_transaction(base_tx, include_cell_deps=False))
    encoded_unlocks = bytearray()
    for unlock_type, privkey_hex, preimage in unlocks:
        sig = sign_recoverable_message(privkey_hex, commit_digest)
        encoded_unlocks.append(unlock_type)
        if preimage is not None:
            assert len(preimage) == 32, len(preimage)
            encoded_unlocks.append(1)
            encoded_unlocks.extend(sig)
            encoded_unlocks.extend(preimage)
        else:
            encoded_unlocks.append(0)
            encoded_unlocks.extend(sig)

    commit_witness = (
        XUDT_COMPATIBLE_WITNESS
        + bytes([len(unlocks)])
        + settlement_body
        + bytes(encoded_unlocks)
    )

    # Default secp256k1 lock signs blake2b_256(tx_hash || u64_le(len(zero_wa)) || zero_wa).
    tx_hash = blake2b_256(pack_raw_transaction(base_tx, include_cell_deps=True))
    zero_wa = pack_witness_args(lock=bytes(65))
    fee_digest = blake2b_256(tx_hash + pack_uint64(len(zero_wa)) + zero_wa)
    fee_sig = sign_recoverable_message(fee_privkey, fee_digest)
    fee_witness = pack_witness_args(lock=fee_sig)

    witnesses = (
        ["0x" + commit_witness.hex(), "0x" + fee_witness.hex()]
        if commitment_input_index == 0
        else ["0x" + fee_witness.hex(), "0x" + commit_witness.hex()]
    )
    base_tx["witnesses"] = witnesses
    return base_tx


def resolve_settlement_cell_deps(
    ckb_client, *, include_udt: bool = False
) -> list[dict]:
    """Resolve devnet cell_deps for Secp256k1Lock + CommitmentLock + CkbAuth (+ XUDT)."""
    genesis = ckb_client.get_block_by_number("0x0")
    secp_dep_tx = genesis["transactions"][1]["hash"]

    def _find_type_id_outpoint(type_id_args: str) -> dict:
        cells = ckb_client.get_cells(
            {
                "script": {
                    "code_hash": TYPE_CONTRACT_CODE_HASH,
                    "hash_type": "type",
                    "args": type_id_args,
                },
                "script_type": "type",
                "script_search_mode": "exact",
            },
            "asc",
            "0x2",
            None,
        )["objects"]
        assert cells, f"Type ID cell not found on chain: {type_id_args}"
        return cells[0]["out_point"]

    deps = [
        {
            "out_point": {"tx_hash": secp_dep_tx, "index": "0x0"},
            "dep_type": "dep_group",
        },
        {
            "out_point": _find_type_id_outpoint(COMMIT_LOCK_ARGS),
            "dep_type": "code",
        },
        {
            "out_point": {"tx_hash": CKB_AUTH_TX_HASH, "index": "0x0"},
            "dep_type": "code",
        },
    ]
    if include_udt:
        deps.append(
            {
                "out_point": {"tx_hash": XUDT_TX_HASH, "index": "0x0"},
                "dep_type": "code",
            }
        )
    return deps


class WatchtowerRpcRecorder:
    """Minimal standalone Watchtower JSON-RPC server that records calls from a peer."""

    def __init__(self):
        self._calls: list[dict] = []
        self._condition = threading.Condition()
        self._server = None
        self._thread = None
        self.url: str | None = None

    def start(self) -> str:
        recorder = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(length))
                requests = payload if isinstance(payload, list) else [payload]

                with recorder._condition:
                    recorder._calls.extend(requests)
                    recorder._condition.notify_all()

                responses = [
                    {"jsonrpc": "2.0", "id": req.get("id"), "result": None}
                    for req in requests
                ]
                reply = responses if isinstance(payload, list) else responses[0]
                body = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self):
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        self._server = None
        self._thread = None

    def calls(self, method: str, channel_id: str | None = None) -> list[dict]:
        with self._condition:
            matched = []
            for call in self._calls:
                if call.get("method") != method:
                    continue
                params = call.get("params", [])
                if channel_id is not None:
                    if not params or params[0].get("channel_id") != channel_id:
                        continue
                matched.append(params[0] if params else {})
            return matched

    def wait_for_call(self, method: str, predicate, *, timeout: float = 30.0) -> dict:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                for call in reversed(self._calls):
                    if call.get("method") != method:
                        continue
                    param = call["params"][0] if call.get("params") else {}
                    if predicate(param):
                        return param
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for watchtower RPC {method}")
                self._condition.wait(remaining)
