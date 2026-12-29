"""Negative, stress, and on-chain closure regressions for pending TLC path pruning.

Covers Fiber PR #1886 (fix(graph): avoid pruning routes due to pending TLC count
decay) and Issue #1875, mapped to reviews/payment/pending-tlc-path-pruning.md
(PCR-11 through PCR-18).
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import socket
import threading
import time

import pytest
import requests
from requests.adapters import HTTPAdapter

from framework.basic_fiber import FiberTest
from framework.fiber_rpc import FiberRPCClient

CKB = 100_000_000
HOLD_AMOUNT = 1 * CKB
DEFAULT_FEE_RATE = 1000
MAX_TLC_IN_FLIGHT = 125

CHANNEL_READY_TIMEOUT = 120
GRAPH_SYNC_TIMEOUT = 120
BATCH_LOCK_TIMEOUT = 180
PAYMENT_FINAL_TIMEOUT = 60
ONCHAIN_SETTLE_TIMEOUT = 180

CKB_ERROR_KEYWORDS = (
    "ExceededMaximumCycles",
    "ExceededMaximumBlockBytes",
    "ExceededMaximumTransactionBytes",
    "InsufficientFee",
    "PoolRejected",
    "TransactionFee",
    "panicked at",
)


def _sha256_hex(preimage_hex: str) -> str:
    raw = bytes.fromhex(preimage_hex.removeprefix("0x"))
    return "0x" + hashlib.sha256(raw).hexdigest()


def _forward_fee(amount: int, fee_rate_millionths: int) -> int:
    return (amount * fee_rate_millionths + 999_999) // 1_000_000


def _single_try_client(fiber, timeout: float = 30.0) -> FiberRPCClient:
    return FiberRPCClient(fiber.client.url, try_count=1, timeout=timeout)


def _channels_by_id(client: FiberRPCClient, *, include_closed: bool = True) -> dict:
    channels = client.list_channels({"include_closed": include_closed})["channels"]
    return {channel["channel_id"]: channel for channel in channels}


def _balances(channel: dict) -> tuple[int, int, int, int]:
    """Return (local_balance, remote_balance, offered_tlc_balance, received_tlc_balance)."""
    return (
        int(channel["local_balance"], 16),
        int(channel["remote_balance"], 16),
        int(channel["offered_tlc_balance"], 16),
        int(channel["received_tlc_balance"], 16),
    )


def _committed_tlc_hashes(channel: dict, direction: str) -> set[str]:
    return {
        tlc["payment_hash"]
        for tlc in channel["pending_tlcs"]
        if tlc["status"] == {direction: "Committed"}
    }


def _active_tlc_hashes(channel: dict, direction: str | None = None) -> set[str]:
    hashes = set()
    for tlc in channel["pending_tlcs"]:
        status = tlc["status"]
        if "RemoveAckConfirmed" in status.values():
            continue
        if direction is not None and direction not in status:
            continue
        hashes.add(tlc["payment_hash"])
    return hashes


def _assert_channel_healthy(
    client: FiberRPCClient,
    channel_id: str,
    expected_total_channels: int,
    role: str,
) -> dict:
    all_channels = _channels_by_id(client, include_closed=True)
    assert len(all_channels) == expected_total_channels, (
        f"{role} expected {expected_total_channels} total channels, "
        f"got {len(all_channels)}: {list(all_channels.keys())}"
    )
    channel = all_channels[channel_id]
    assert (
        channel["state"]["state_name"] == "ChannelReady"
    ), f"{role} channel {channel_id} is not ChannelReady: {channel['state']}"
    assert (
        channel.get("shutdown_transaction_hash") is None
    ), f"{role} channel {channel_id} has unexpected shutdown_transaction_hash: {channel}"
    assert (
        channel.get("failure_detail") is None
    ), f"{role} channel {channel_id} has unexpected failure_detail: {channel}"
    return channel


def _wait_channel_ready(
    client: FiberRPCClient,
    channel_id: str,
    role: str,
    timeout: float = CHANNEL_READY_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = _channels_by_id(client, include_closed=True).get(channel_id)
            if last is not None and last["state"]["state_name"] == "ChannelReady":
                return last
        except Exception as exc:
            last = repr(exc)
        time.sleep(0.3)
    raise AssertionError(
        f"{role} channel {channel_id} did not reach ChannelReady within {timeout}s: {last}"
    )


def _wait_route_present(
    client: FiberRPCClient,
    hops_info: list[dict],
    present: bool,
    role: str,
    amount: int = HOLD_AMOUNT,
    timeout: float = GRAPH_SYNC_TIMEOUT,
) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            client.build_router({"amount": hex(amount), "hops_info": hops_info})
            if present:
                return
            last = "still routable"
        except Exception as exc:
            if not present:
                return
            last = repr(exc)
        time.sleep(0.3)
    state = "appear in" if present else "leave"
    raise AssertionError(
        f"{role} hops did not {state} in-memory graph within {timeout}s; last={last}"
    )


def _wait_graph_channel_fee(
    client: FiberRPCClient,
    channel_outpoint: str,
    from_pubkey: str,
    expected_fee_rate: int,
    timeout: float = GRAPH_SYNC_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        channels = client.graph_channels({"limit": hex(100)})["channels"]
        for channel in channels:
            if channel["channel_outpoint"] != channel_outpoint:
                continue
            update_key = (
                "update_info_of_node1"
                if channel["node1"] == from_pubkey
                else "update_info_of_node2"
            )
            update = channel.get(update_key)
            last = (channel, update)
            if (
                update is not None
                and update["enabled"]
                and int(update["fee_rate"], 16) == expected_fee_rate
            ):
                return channel
        time.sleep(0.5)
    raise AssertionError(
        f"graph channel {channel_outpoint} from {from_pubkey} did not sync "
        f"enabled fee_rate={expected_fee_rate} within {timeout}s; last={last}"
    )


def _wait_peer_connected(
    client: FiberRPCClient,
    peer_pubkey: str,
    role: str,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        peers = {peer["pubkey"] for peer in (client.list_peers().get("peers") or [])}
        if peer_pubkey in peers:
            return
        last = peers
        time.sleep(0.2)
    raise AssertionError(
        f"{role} did not connect to {peer_pubkey} within {timeout}s: {last}"
    )


def _wait_peer_disconnected(
    client: FiberRPCClient,
    peer_pubkey: str,
    role: str,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        peers = {peer["pubkey"] for peer in (client.list_peers().get("peers") or [])}
        if peer_pubkey not in peers:
            return
        last = peers
        time.sleep(0.2)
    raise AssertionError(
        f"{role} still sees peer {peer_pubkey} within {timeout}s: {last}"
    )


def _wait_port_bindable(port: int | str, timeout: float = 60.0) -> None:
    """Wait until a local TCP port can be bound without SO_REUSEADDR (avoids macOS TIME_WAIT)."""
    port_int = int(port)
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", port_int))
            return
        except OSError as exc:
            last_err = exc
            time.sleep(0.5)
        finally:
            sock.close()
    raise AssertionError(
        f"port {port_int} remained unbindable for {timeout}s: {last_err}"
    )


def _ensure_connected(fiber, client: FiberRPCClient, peer) -> None:
    peer_pubkey = peer.get_pubkey()
    peers = {p["pubkey"] for p in (client.list_peers().get("peers") or [])}
    if peer_pubkey in peers:
        return
    try:
        fiber.connect_peer(peer)
    except Exception:
        peers = {p["pubkey"] for p in (client.list_peers().get("peers") or [])}
        if peer_pubkey not in peers:
            raise


def _wait_committed_tlcs(
    client: FiberRPCClient,
    channel_id: str,
    direction: str,
    expected_hashes: set[str],
    expected_tlc_balance: int,
    role: str,
    timeout: float = BATCH_LOCK_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    balance_key = (
        "offered_tlc_balance" if direction == "Outbound" else "received_tlc_balance"
    )
    while time.monotonic() < deadline:
        channel = _channels_by_id(client, include_closed=True)[channel_id]
        committed = _committed_tlc_hashes(channel, direction)
        active = _active_tlc_hashes(channel, direction)
        tlc_balance = int(channel[balance_key], 16)
        last = (len(committed), len(active), tlc_balance, channel["state"])
        if (
            committed == expected_hashes
            and active == expected_hashes
            and tlc_balance == expected_tlc_balance
        ):
            return channel
        time.sleep(0.2)
    raise AssertionError(
        f"{role} channel {channel_id} ({direction}) did not converge to "
        f"{len(expected_hashes)} committed TLCs (balance={expected_tlc_balance}) "
        f"within {timeout}s; last={last}"
    )


def _wait_payment_status(
    client: FiberRPCClient,
    payment_hash: str,
    expected_status: str,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get_payment({"payment_hash": payment_hash})
        if last["status"] == expected_status:
            return last
        time.sleep(0.2)
    raise AssertionError(
        f"payment {payment_hash} did not reach {expected_status} within {timeout}s: {last}"
    )


def _wait_all_payments_inflight(
    client: FiberRPCClient,
    payment_hashes: list[str],
    timeout: float = BATCH_LOCK_TIMEOUT,
) -> None:
    pending = set(payment_hashes)
    deadline = time.monotonic() + timeout
    last_statuses = {}
    while pending and time.monotonic() < deadline:
        for payment_hash in list(pending):
            payment = client.get_payment({"payment_hash": payment_hash})
            status = payment["status"]
            if status == "Inflight":
                pending.remove(payment_hash)
            elif status == "Failed":
                raise AssertionError(
                    f"payment {payment_hash} unexpectedly failed: {payment}"
                )
            else:
                last_statuses[payment_hash] = status
        if pending:
            time.sleep(0.2)
    if pending:
        raise AssertionError(
            f"{len(pending)} payments did not reach Inflight within {timeout}s; "
            f"sample={list(last_statuses.items())[:5]}"
        )


def _wait_payments_settled_from_created(
    client: FiberRPCClient,
    payment_hashes: list[str],
    timeout: float = 120.0,
) -> tuple[list[str], list[dict], list[dict]]:
    """Wait until none of payment_hashes remain in Created/queued intermediate states."""
    deadline = time.monotonic() + timeout
    inflight: list[str] = []
    failed: list[dict] = []
    other: list[dict] = []
    while time.monotonic() < deadline:
        inflight = []
        failed = []
        other = []
        for payment_hash in payment_hashes:
            payment = client.get_payment({"payment_hash": payment_hash})
            status = payment["status"]
            if status == "Inflight":
                inflight.append(payment_hash)
            elif status == "Failed":
                failed.append(payment)
            else:
                other.append(payment)
        if not other:
            return inflight, failed, other
        time.sleep(0.3)
    return inflight, failed, other


def _wait_invoice_status(
    client: FiberRPCClient,
    payment_hash: str,
    expected_status: str,
    timeout: float = PAYMENT_FINAL_TIMEOUT,
) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get_invoice({"payment_hash": payment_hash})
        if last["status"] == expected_status:
            return last
        time.sleep(0.2)
    raise AssertionError(
        f"invoice {payment_hash} did not reach {expected_status} within {timeout}s: {last}"
    )


def _log_size(fiber) -> int:
    log_path = Path(fiber.tmp_path) / "node.log"
    return log_path.stat().st_size if log_path.is_file() else 0


def _read_log_since(fiber, offset: int) -> str:
    log_path = Path(fiber.tmp_path) / "node.log"
    if not log_path.is_file():
        return ""
    with log_path.open("rb") as log_file:
        log_file.seek(offset)
        return log_file.read().decode("utf-8", errors="replace")


def _count_log_pattern_since(fiber, offset: int, pattern: str) -> int:
    return _read_log_since(fiber, offset).count(pattern)


def _find_log_lines_since(
    fiber, offset: int, keywords: tuple[str, ...], limit: int = 20
) -> list[str]:
    text = _read_log_since(fiber, offset)
    matches = []
    for line in text.splitlines():
        if any(kw in line for kw in keywords):
            matches.append(line.strip())
            if len(matches) >= limit:
                break
    return matches


def _inspect_ckb_tx(ckb_client, tx_hash: str) -> dict:
    """Inspect serialized molecule byte length, cycles, fee, and status of a CKB tx."""
    raw_resp = ckb_client.get_transaction(tx_hash, "0x0")
    full_resp = ckb_client.get_transaction(tx_hash, "0x2")
    raw_hex = raw_resp.get("transaction") if raw_resp else None
    tx_bytes = (len(raw_hex) - 2) // 2 if isinstance(raw_hex, str) else None
    status = (full_resp or {}).get("tx_status", {})
    cycles = None
    if full_resp and full_resp.get("cycles") is not None:
        cycles = int(full_resp["cycles"], 16)
    elif status.get("block_hash"):
        block = ckb_client.get_block(status["block_hash"], "0x2", True)
        if block and block.get("cycles"):
            for idx, btx in enumerate(block["transactions"]):
                if (
                    idx > 0
                    and btx["hash"] == tx_hash
                    and idx - 1 < len(block["cycles"])
                ):
                    cycles = int(block["cycles"][idx - 1], 16)
                    break
    fee = int(full_resp["fee"], 16) if (full_resp and full_resp.get("fee")) else None
    outputs = (
        len(full_resp["transaction"]["outputs"])
        if (full_resp and isinstance(full_resp.get("transaction"), dict))
        else None
    )
    witnesses_bytes = None
    if full_resp and isinstance(full_resp.get("transaction"), dict):
        witnesses_bytes = sum(
            (len(w) - 2) // 2 for w in full_resp["transaction"].get("witnesses", [])
        )
    return {
        "tx_hash": tx_hash,
        "status": status.get("status"),
        "block_number": status.get("block_number"),
        "tx_bytes": tx_bytes,
        "witnesses_bytes": witnesses_bytes,
        "cycles": cycles,
        "fee": fee,
        "outputs": outputs,
    }


def _pool_tx_hashes(ckb_client) -> list[str]:
    pool = ckb_client.get_raw_tx_pool()
    return list(pool.get("pending", [])) + list(pool.get("proposed", []))


class TestPendingTlcPathPruningNegative(FiberTest):
    def _fiber_config(self, **extra) -> dict:
        deploy_hash, deploy_index = self.udtContract.get_deploy_hash_and_index()
        cfg = {
            "ckb_rpc_url": self.node.rpcUrl,
            "ckb_udt_whitelist": True,
            "xudt_script_code_hash": self.Contract.get_ckb_contract_codehash(
                deploy_hash, deploy_index, True, self.node.rpcUrl
            ),
            "xudt_cell_deps_tx_hash": deploy_hash,
            "xudt_cell_deps_index": deploy_index,
        }
        cfg.update(extra)
        return cfg

    @staticmethod
    def _post_send_payment(
        url: str,
        invoice_address: str,
        session: requests.Session | None = None,
    ) -> tuple[bool, str, int | None, str]:
        """Send one send_payment JSON-RPC call, returning (ok, status_or_kind, http_code, detail)."""
        payload = {
            "id": 42,
            "jsonrpc": "2.0",
            "method": "send_payment",
            "params": [{"invoice": invoice_address}],
        }
        poster = session if session is not None else requests
        try:
            resp = poster.post(
                url,
                data=json.dumps(payload),
                headers={"content-type": "application/json"},
                timeout=60.0,
            )
        except Exception as exc:
            return (False, "transport_err", None, repr(exc))
        try:
            body = resp.json()
        except Exception as exc:
            return (
                False,
                f"http_{resp.status_code}_non_json",
                resp.status_code,
                f"body={resp.text[:200]!r} err={exc}",
            )
        if "error" in body:
            return (False, "rpc_err", resp.status_code, str(body["error"]))
        return (
            True,
            str((body.get("result") or {}).get("status")),
            resp.status_code,
            "",
        )

    @classmethod
    def _run_keepalive_burst(
        cls,
        worker_groups: list[tuple[int, list[tuple]]],
    ) -> tuple[list[tuple], float]:
        """Run concurrent send_payment bursts with one HTTP keep-alive Session per worker.

        Uses <= 64 workers per node so calls bypass jsonrpsee's default 100-connection
        HTTP 429 gate (rpc/mod.rs leaves ServerConfig::max_connections unset) and
        genuinely enter fnn's send_payment path concurrently.
        """
        total_workers = sum(workers for workers, _ in worker_groups)
        barrier = threading.Barrier(total_workers)
        all_results: list[tuple] = []
        lock = threading.Lock()

        def worker(chunk: list[tuple]) -> None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=1, pool_maxsize=1)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            local_out = []
            try:
                barrier.wait(timeout=30.0)
                for tag, url, ph, addr in chunk:
                    ok, kind, code, detail = cls._post_send_payment(
                        url, addr, session=session
                    )
                    local_out.append((tag, ph, ok, kind, code, detail))
            finally:
                session.close()
            with lock:
                all_results.extend(local_out)

        chunks = []
        for workers, items in worker_groups:
            for idx in range(workers):
                chunks.append(items[idx::workers])
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=total_workers) as pool:
            futs = [pool.submit(worker, chunk) for chunk in chunks]
            for fut in futs:
                fut.result()
        return all_results, time.monotonic() - t0

    # TEST-MAP: PCR-11
    def test_unidirectional_burst_140_concurrent_payments(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,000 CKB 公开通道（默认上限 125）。
        1. B 串行创建 150 张 1 CKB 持单发票，A 通过 64 个每线程独立 HTTP keep-alive 连接的线程与 Barrier 同步并发调用 send_payment（避开 jsonrpsee 默认 100 连接的 HTTP 429，确保 >= 140 笔真正进入 fnn）。
        2. 等待收敛（<= 120s），记录 sync_ok/sync_err/final_inflight/final_failed/stuck_created 与日志；断言无 panic、无强关、0 笔卡在 Created、Inflight 严格 <= 125 且精确 == 125、双端 committed TLC 与余额一致。
        3. 结算 1 笔并补发 1 笔 1 CKB，验证通道仍健康可用。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)

        ch_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_a = _wait_channel_ready(sender_client, ch_id, "sender")
        _wait_channel_ready(receiver_client, ch_id, "receiver")
        op = ch_a["channel_outpoint"]
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver.get_pubkey(), "channel_outpoint": op}],
            True,
            "A->B",
        )
        l0, r0, _, _ = _balances(ch_a)

        # 1. B 串行创建 150 张 1 CKB 持单发票，A 通过 64 个 keep-alive 线程同步并发发起。
        invoices = []
        preimages = {}
        sender_url = sender.client.url
        for idx in range(150):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr11a burst {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            invoices.append(("ab", sender_url, ph, inv["invoice_address"]))
            preimages[ph] = pre

        log_off_a = _log_size(sender)
        log_off_b = _log_size(receiver)
        t0 = time.monotonic()
        results, burst_elapsed = self._run_keepalive_burst([(64, invoices)])

        sync_ok = [ph for _, ph, ok, _, _, _ in results if ok]
        sync_err = [
            (ph, kind, code, detail)
            for _, ph, ok, kind, code, detail in results
            if not ok
        ]
        err_kinds: dict[str, int] = {}
        for _, kind, _, _ in sync_err:
            err_kinds[kind] = err_kinds.get(kind, 0) + 1
        reached_fnn = len(sync_ok) + err_kinds.get("rpc_err", 0)

        # 2. 等待收敛（<= 120s），记录统计与日志并断言严格上限与零中间态。
        inflight, failed, stuck = _wait_payments_settled_from_created(
            sender_client, sync_ok, timeout=120.0
        )
        inflight_set = set(inflight)
        if inflight_set:
            _wait_committed_tlcs(
                sender_client,
                ch_id,
                "Outbound",
                inflight_set,
                len(inflight) * HOLD_AMOUNT,
                "A",
            )
            _wait_committed_tlcs(
                receiver_client,
                ch_id,
                "Inbound",
                inflight_set,
                len(inflight) * HOLD_AMOUNT,
                "B",
            )
        total_elapsed = time.monotonic() - t0
        time.sleep(0.3)
        exceed_a = _count_log_pattern_since(sender, log_off_a, "TlcNumberExceedLimit")
        panics_a = _find_log_lines_since(sender, log_off_a, ("panicked at",))
        panics_b = _find_log_lines_since(receiver, log_off_b, ("panicked at",))
        err_sample_a = _find_log_lines_since(sender, log_off_a, ("ERROR",), limit=5)
        sync_err_sample = sync_err[:3]
        fail_err_sample = [p.get("failed_error") for p in failed[:3]]
        print(
            f"[OBS PCR-11a] burst_s={burst_elapsed:.2f} total_s={total_elapsed:.2f} "
            f"sync_ok={len(sync_ok)} sync_err={len(sync_err)} err_kinds={err_kinds} "
            f"final_inflight={len(inflight)} final_failed={len(failed)} stuck={len(stuck)} "
            f"exceed_a={exceed_a} panics=({len(panics_a)},{len(panics_b)}) "
            f"sync_err_sample={sync_err_sample} fail_err_sample={fail_err_sample} "
            f"err_lines_a={err_sample_a}"
        )

        assert (
            not panics_a and not panics_b
        ), f"panic detected: a={panics_a}, b={panics_b}"
        assert (
            reached_fnn >= 140
        ), f"only {reached_fnn} requests reached fnn (expected >= 140): err_kinds={err_kinds}"
        assert (
            len(stuck) == 0
        ), f"{len(stuck)} payments stuck in intermediate state: {stuck[:5]}"
        assert (
            len(inflight) <= MAX_TLC_IN_FLIGHT
        ), f"over-limit! inflight={len(inflight)} > {MAX_TLC_IN_FLIGHT}"
        assert _balances(
            _assert_channel_healthy(sender_client, ch_id, 1, "sender")
        ) == (
            l0,
            r0,
            len(inflight) * HOLD_AMOUNT,
            0,
        )
        assert _balances(
            _assert_channel_healthy(receiver_client, ch_id, 1, "receiver")
        ) == (
            r0,
            l0,
            0,
            len(inflight) * HOLD_AMOUNT,
        )
        assert len(inflight) == MAX_TLC_IN_FLIGHT, (
            f"burst locked {len(inflight)} < {MAX_TLC_IN_FLIGHT} (sync_err={len(sync_err)}, "
            f"failed={len(failed)}, sync_err_sample={sync_err_sample})"
        )

        # 3. 结算 1 笔并补发 1 笔 1 CKB，验证通道仍健康可用。
        victim = inflight[0]
        receiver_client.settle_invoice(
            {"payment_hash": victim, "payment_preimage": preimages[victim]}
        )
        _wait_payment_status(sender_client, victim, "Success")
        _wait_invoice_status(receiver_client, victim, "Paid")

        refill_pre = self.generate_random_preimage()
        refill_ph = _sha256_hex(refill_pre)
        refill_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr11a refill",
                "payment_hash": refill_ph,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": refill_inv["invoice_address"]})
        expected_after = (inflight_set - {victim}) | {refill_ph}
        _wait_committed_tlcs(
            sender_client,
            ch_id,
            "Outbound",
            expected_after,
            125 * HOLD_AMOUNT,
            "A refill",
        )
        _wait_committed_tlcs(
            receiver_client,
            ch_id,
            "Inbound",
            expected_after,
            125 * HOLD_AMOUNT,
            "B refill",
        )
        assert _balances(
            _assert_channel_healthy(sender_client, ch_id, 1, "sender")
        ) == (
            l0 - HOLD_AMOUNT,
            r0 + HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
            0,
        )

    # TEST-MAP: PCR-11
    def test_bidirectional_burst_280_concurrent_payments(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,200 CKB 公开通道（先推送 400 CKB 至 B 使双方均 >= 300 CKB）。
        1. 预先串行创建 A->B 150 张与 B->A 150 张 1 CKB 持单发票，每节点使用 64 个每线程独立 HTTP keep-alive 连接的线程（共 128 线程）与 Barrier 同步并发发起（确保每方向 >= 140 笔真正进入 fnn）。
        2. 等待收敛（<= 120s），记录双方统计与日志；断言无 panic/无强关/0 笔卡中间态、双方各自 Inflight <= 125 且精确 == 125、双端 committed TLC 与余额严格一致。
        """
        node_a = self.fiber1
        node_b = self.fiber2
        client_a = _single_try_client(node_a)
        client_b = _single_try_client(node_b)

        ch_id = self.open_channel(
            node_a, node_b, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_a = _wait_channel_ready(client_a, ch_id, "A")
        _wait_channel_ready(client_b, ch_id, "B")
        op = ch_a["channel_outpoint"]
        _wait_route_present(
            client_a,
            [{"pubkey": node_b.get_pubkey(), "channel_outpoint": op}],
            True,
            "A->B",
            400 * CKB,
        )
        push_pre = self.generate_random_preimage()
        push_ph = _sha256_hex(push_pre)
        push_inv = client_b.new_invoice(
            {
                "amount": hex(400 * CKB),
                "currency": "Fibd",
                "description": "pcr11b push",
                "payment_preimage": push_pre,
                "hash_algorithm": "sha256",
            }
        )
        route = client_a.build_router(
            {
                "amount": hex(400 * CKB),
                "hops_info": [{"pubkey": node_b.get_pubkey(), "channel_outpoint": op}],
            }
        )["router_hops"]
        client_a.send_payment_with_router(
            {"invoice": push_inv["invoice_address"], "router": route}
        )
        _wait_payment_status(client_a, push_ph, "Success")
        _wait_invoice_status(client_b, push_ph, "Paid")
        ch_a = _wait_committed_tlcs(
            client_a, ch_id, "Outbound", set(), 0, "A after push"
        )
        _wait_route_present(
            client_b,
            [{"pubkey": node_a.get_pubkey(), "channel_outpoint": op}],
            True,
            "B->A",
        )
        l0, r0, _, _ = _balances(ch_a)
        assert (
            l0 >= 300 * CKB and r0 >= 300 * CKB
        ), f"insufficient bidirectional balance: {l0}, {r0}"

        # 1. 预先串行创建 A->B 150 张与 B->A 150 张 1 CKB 持单发票，每节点 64 个 keep-alive 线程同步并发发起。
        ab_tasks = []
        ba_tasks = []
        url_a = node_a.client.url
        url_b = node_b.client.url
        for idx in range(150):
            ph_ab = _sha256_hex(self.generate_random_preimage())
            inv_ab = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr11b ab {idx}",
                    "payment_hash": ph_ab,
                    "hash_algorithm": "sha256",
                }
            )
            ab_tasks.append(("ab", url_a, ph_ab, inv_ab["invoice_address"]))

            ph_ba = _sha256_hex(self.generate_random_preimage())
            inv_ba = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr11b ba {idx}",
                    "payment_hash": ph_ba,
                    "hash_algorithm": "sha256",
                }
            )
            ba_tasks.append(("ba", url_b, ph_ba, inv_ba["invoice_address"]))

        log_off_a = _log_size(node_a)
        log_off_b = _log_size(node_b)
        t0 = time.monotonic()
        results, burst_elapsed = self._run_keepalive_burst(
            [(64, ab_tasks), (64, ba_tasks)]
        )

        ab_ok = [ph for d, ph, ok, _, _, _ in results if d == "ab" and ok]
        ab_err = [
            (ph, k, c, det) for d, ph, ok, k, c, det in results if d == "ab" and not ok
        ]
        ba_ok = [ph for d, ph, ok, _, _, _ in results if d == "ba" and ok]
        ba_err = [
            (ph, k, c, det) for d, ph, ok, k, c, det in results if d == "ba" and not ok
        ]
        ab_reached = len(ab_ok) + sum(1 for _, k, _, _ in ab_err if k == "rpc_err")
        ba_reached = len(ba_ok) + sum(1 for _, k, _, _ in ba_err if k == "rpc_err")

        # 2. 等待收敛并记录双方向统计与日志。
        ab_inf, ab_fail, ab_stuck = _wait_payments_settled_from_created(
            client_a, ab_ok, 120.0
        )
        ba_inf, ba_fail, ba_stuck = _wait_payments_settled_from_created(
            client_b, ba_ok, 120.0
        )
        ab_set = set(ab_inf)
        ba_set = set(ba_inf)
        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", ab_set, len(ab_inf) * HOLD_AMOUNT, "A out"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", ab_set, len(ab_inf) * HOLD_AMOUNT, "B in"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Outbound", ba_set, len(ba_inf) * HOLD_AMOUNT, "B out"
        )
        _wait_committed_tlcs(
            client_a, ch_id, "Inbound", ba_set, len(ba_inf) * HOLD_AMOUNT, "A in"
        )
        total_elapsed = time.monotonic() - t0
        time.sleep(0.3)
        panics_a = _find_log_lines_since(node_a, log_off_a, ("panicked at",))
        panics_b = _find_log_lines_since(node_b, log_off_b, ("panicked at",))
        print(
            f"[OBS PCR-11b] burst_s={burst_elapsed:.2f} total_s={total_elapsed:.2f} "
            f"ab=(ok={len(ab_ok)},err={len(ab_err)},inf={len(ab_inf)},fail={len(ab_fail)},stuck={len(ab_stuck)}) "
            f"ba=(ok={len(ba_ok)},err={len(ba_err)},inf={len(ba_inf)},fail={len(ba_fail)},stuck={len(ba_stuck)}) "
            f"panics=({len(panics_a)},{len(panics_b)}) "
            f"ab_err_sample={ab_err[:2]} ba_err_sample={ba_err[:2]}"
        )

        assert not panics_a and not panics_b, f"panic: a={panics_a}, b={panics_b}"
        assert ab_reached >= 140 and ba_reached >= 140, (
            f"requests reaching fnn too low: ab={ab_reached}, ba={ba_reached}, "
            f"ab_err={ab_err[:3]}, ba_err={ba_err[:3]}"
        )
        assert (
            not ab_stuck and not ba_stuck
        ), f"stuck: ab={ab_stuck[:3]}, ba={ba_stuck[:3]}"
        assert len(ab_inf) <= MAX_TLC_IN_FLIGHT and len(ba_inf) <= MAX_TLC_IN_FLIGHT
        assert _balances(_assert_channel_healthy(client_a, ch_id, 1, "A")) == (
            l0,
            r0,
            len(ab_inf) * HOLD_AMOUNT,
            len(ba_inf) * HOLD_AMOUNT,
        )
        assert _balances(_assert_channel_healthy(client_b, ch_id, 1, "B")) == (
            r0,
            l0,
            len(ba_inf) * HOLD_AMOUNT,
            len(ab_inf) * HOLD_AMOUNT,
        )
        assert (
            len(ab_inf) == MAX_TLC_IN_FLIGHT and len(ba_inf) == MAX_TLC_IN_FLIGHT
        ), f"bidirectional burst locked ab={len(ab_inf)}, ba={len(ba_inf)} (expected 125 each)"

    # TEST-MAP: PCR-12
    def test_cooperative_shutdown_with_125_pending_tlcs(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,000 CKB 公开通道（默认上限 125）。
        1. A->B 锁满 125 笔 1 CKB 持单后，A 调用 shutdown_channel(force=False)，记录返回与双端通道状态。
        2. 若进入 ShuttingDown 等待 TLC 清空，则结算 1 笔并取消 124 笔，挖块并等待协作关闭完成（<= 180s），校验 Closed 状态与关闭交易及余额守恒；若明确拒绝，校验 125 笔无损。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)
        ckb_client = self.node.getClient()

        ch_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_a = _wait_channel_ready(sender_client, ch_id, "sender")
        _wait_channel_ready(receiver_client, ch_id, "receiver")
        op = ch_a["channel_outpoint"]
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver.get_pubkey(), "channel_outpoint": op}],
            True,
            "A->B",
        )
        funding_tx_hash = "0x" + op.removeprefix("0x")[:64]

        # 1. 锁满 125 笔 1 CKB 持单并调用 shutdown_channel(force=False)。
        hashes = []
        preimages = {}
        for idx in range(125):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr12a hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment({"invoice": inv["invoice_address"]})
            hashes.append(ph)
            preimages[ph] = pre
        hset = set(hashes)
        _wait_committed_tlcs(
            sender_client, ch_id, "Outbound", hset, 125 * HOLD_AMOUNT, "A"
        )
        _wait_committed_tlcs(
            receiver_client, ch_id, "Inbound", hset, 125 * HOLD_AMOUNT, "B"
        )
        l0, r0, _, _ = _balances(_channels_by_id(sender_client)[ch_id])

        close_err = None
        close_ret = None
        try:
            close_ret = sender_client.shutdown_channel(
                {
                    "channel_id": ch_id,
                    "close_script": {
                        "code_hash": "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8",
                        "hash_type": "type",
                        "args": self.account1["lock_arg"],
                    },
                    "fee_rate": "0x3e8",
                    "force": False,
                }
            )
        except Exception as exc:
            close_err = str(exc)

        time.sleep(1.0)
        state_a = _channels_by_id(sender_client)[ch_id]["state"]
        state_b = _channels_by_id(receiver_client)[ch_id]["state"]
        print(
            f"[OBS PCR-12a] shutdown_ret={close_ret!r} shutdown_err={close_err!r} "
            f"state_a={state_a} state_b={state_b}"
        )

        # 2. 若拒绝则确认 125 笔无损；若接受则结算 1 笔 + 取消 124 笔并等待协作关闭上链。
        if close_err is not None:
            assert (
                _committed_tlc_hashes(_channels_by_id(sender_client)[ch_id], "Outbound")
                == hset
            )
            assert (
                _committed_tlc_hashes(
                    _channels_by_id(receiver_client)[ch_id], "Inbound"
                )
                == hset
            )
            assert state_a["state_name"] == "ChannelReady"
            assert state_b["state_name"] == "ChannelReady"
            return

        assert (
            _committed_tlc_hashes(_channels_by_id(sender_client)[ch_id], "Outbound")
            == hset
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(receiver_client)[ch_id], "Inbound")
            == hset
        )

        receiver_client.settle_invoice(
            {"payment_hash": hashes[0], "payment_preimage": preimages[hashes[0]]}
        )
        for ph in hashes[1:]:
            receiver_client.cancel_invoice({"payment_hash": ph})

        close_fee_from_pool = None
        close_tx_hash = None
        deadline = time.monotonic() + ONCHAIN_SETTLE_TIMEOUT
        while time.monotonic() < deadline:
            for txh in _pool_tx_hashes(ckb_client):
                if txh != funding_tx_hash:
                    close_tx_hash = txh
                    pre = _inspect_ckb_tx(ckb_client, txh)
                    close_fee_from_pool = pre.get("fee")
                    self.Miner.miner_until_tx_committed(self.node, txh)
            ca = _channels_by_id(sender_client)[ch_id]
            cb = _channels_by_id(receiver_client)[ch_id]
            if ca.get("shutdown_transaction_hash"):
                close_tx_hash = ca["shutdown_transaction_hash"]
            if (
                ca["state"]["state_name"] == "Closed"
                and cb["state"]["state_name"] == "Closed"
            ):
                break
            time.sleep(1.0)
        ca = _channels_by_id(sender_client)[ch_id]
        cb = _channels_by_id(receiver_client)[ch_id]
        tx_info = _inspect_ckb_tx(ckb_client, close_tx_hash) if close_tx_hash else None
        print(
            f"[OBS PCR-12a] final state_a={ca['state']} state_b={cb['state']} "
            f"close_tx={tx_info}"
        )
        assert ca["state"]["state_name"] == "Closed", f"A not Closed: {ca['state']}"
        assert cb["state"]["state_name"] == "Closed", f"B not Closed: {cb['state']}"
        assert (
            tx_info and tx_info["status"] == "committed"
        ), f"close tx not committed: {tx_info}"
        full_tx = ckb_client.get_transaction(close_tx_hash, "0x2")["transaction"]
        b_out = sum(
            int(o["capacity"], 16)
            for o in full_tx["outputs"]
            if o["lock"]["args"] == self.account2["lock_arg"]
        )
        a_out = sum(
            int(o["capacity"], 16)
            for o in full_tx["outputs"]
            if o["lock"]["args"] == self.account1["lock_arg"]
        )
        tx_msg = self.get_tx_message(close_tx_hash)
        in_cap = sum(c["capacity"] for c in tx_msg["input_cells"])
        actual_fee = in_cap - (a_out + b_out)
        print(
            f"[OBS PCR-12a] outputs a_out={a_out} b_out={b_out} in_cap={in_cap} "
            f"actual_fee={actual_fee} pool_fee={close_fee_from_pool} l0={l0} r0={r0}"
        )
        assert (
            b_out >= r0 + HOLD_AMOUNT
        ), f"B output {b_out} < r0 + 1 CKB ({r0 + HOLD_AMOUNT})"
        assert 0 < actual_fee < CKB, f"unexpected cooperative close fee: {actual_fee}"

    def _run_force_close_scenario(
        self, label: str, bidir: bool, extra_claims_b: int
    ) -> None:
        wt_cfg = self._fiber_config(fiber_watchtower_check_interval_seconds=5)
        node_a = self.start_new_fiber(self.generate_account(2500), wt_cfg)
        node_b = self.start_new_fiber(self.generate_account(1000), wt_cfg)
        client_a = _single_try_client(node_a)
        client_b = _single_try_client(node_b)
        ckb_client = self.node.getClient()

        consensus = ckb_client.get_consensus()
        max_block_bytes = int(consensus["max_block_bytes"], 16)
        max_block_cycles = int(consensus["max_block_cycles"], 16)

        ch_id = self.open_channel(
            node_a, node_b, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_a = _wait_channel_ready(client_a, ch_id, f"{label} A")
        _wait_channel_ready(client_b, ch_id, f"{label} B")
        op = ch_a["channel_outpoint"]
        funding_tx_hash = "0x" + op.removeprefix("0x")[:64]

        if bidir:
            _wait_route_present(
                client_a,
                [{"pubkey": node_b.get_pubkey(), "channel_outpoint": op}],
                True,
                "A->B",
                400 * CKB,
            )
            ppre = self.generate_random_preimage()
            pph = _sha256_hex(ppre)
            pinv = client_b.new_invoice(
                {
                    "amount": hex(400 * CKB),
                    "currency": "Fibd",
                    "description": f"{label} push",
                    "payment_preimage": ppre,
                    "hash_algorithm": "sha256",
                }
            )
            rt = client_a.build_router(
                {
                    "amount": hex(400 * CKB),
                    "hops_info": [
                        {"pubkey": node_b.get_pubkey(), "channel_outpoint": op}
                    ],
                }
            )["router_hops"]
            client_a.send_payment_with_router(
                {"invoice": pinv["invoice_address"], "router": rt}
            )
            _wait_payment_status(client_a, pph, "Success")
            _wait_invoice_status(client_b, pph, "Paid")
            _wait_committed_tlcs(
                client_a, ch_id, "Outbound", set(), 0, f"{label} A after push"
            )
            _wait_route_present(
                client_b,
                [{"pubkey": node_a.get_pubkey(), "channel_outpoint": op}],
                True,
                "B->A",
            )
        else:
            _wait_route_present(
                client_a,
                [{"pubkey": node_b.get_pubkey(), "channel_outpoint": op}],
                True,
                "A->B",
            )

        ab_hashes, ab_pre = [], {}
        for idx in range(125):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"{label} ab {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment({"invoice": inv["invoice_address"]})
            ab_hashes.append(ph)
            ab_pre[ph] = pre
        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", set(ab_hashes), 125 * HOLD_AMOUNT, "A out"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", set(ab_hashes), 125 * HOLD_AMOUNT, "B in"
        )

        ba_hashes, ba_pre = [], {}
        if bidir:
            for idx in range(125):
                pre = self.generate_random_preimage()
                ph = _sha256_hex(pre)
                inv = client_a.new_invoice(
                    {
                        "amount": hex(HOLD_AMOUNT),
                        "currency": "Fibd",
                        "description": f"{label} ba {idx}",
                        "payment_hash": ph,
                        "hash_algorithm": "sha256",
                    }
                )
                client_b.send_payment({"invoice": inv["invoice_address"]})
                ba_hashes.append(ph)
                ba_pre[ph] = pre
            _wait_committed_tlcs(
                client_b, ch_id, "Outbound", set(ba_hashes), 125 * HOLD_AMOUNT, "B out"
            )
            _wait_committed_tlcs(
                client_a, ch_id, "Inbound", set(ba_hashes), 125 * HOLD_AMOUNT, "A in"
            )

        log_off_a = _log_size(node_a)
        log_off_b = _log_size(node_b)
        existing_pool = set(_pool_tx_hashes(ckb_client))

        fc_err = None
        try:
            client_a.shutdown_channel({"channel_id": ch_id, "force": True})
        except Exception as exc:
            fc_err = str(exc)

        commit_tx = None
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            for txh in _pool_tx_hashes(ckb_client):
                if txh not in existing_pool:
                    commit_tx = txh
                    break
            if commit_tx:
                break
            ca = _channels_by_id(client_a)[ch_id]
            if ca.get("shutdown_transaction_hash"):
                commit_tx = ca["shutdown_transaction_hash"]
                break
            time.sleep(0.5)

        if commit_tx:
            info_pre = _inspect_ckb_tx(ckb_client, commit_tx)
            if info_pre["status"] in ("pending", "proposed"):
                self.Miner.miner_until_tx_committed(self.node, commit_tx)
            for _ in range(3):
                self.Miner.miner_with_version(self.node, "0x0")
            commit_info = _inspect_ckb_tx(ckb_client, commit_tx)
        else:
            commit_info = None

        errs_a = _find_log_lines_since(node_a, log_off_a, CKB_ERROR_KEYWORDS)
        errs_b = _find_log_lines_since(node_b, log_off_b, CKB_ERROR_KEYWORDS)
        all_err_a = _find_log_lines_since(node_a, log_off_a, ("ERROR",), limit=10)
        all_err_b = _find_log_lines_since(node_b, log_off_b, ("ERROR",), limit=10)
        print(
            f"[OBS {label}] consensus=(max_bytes={max_block_bytes},max_cycles={max_block_cycles}) "
            f"fc_err={fc_err!r} commit_info={commit_info} "
            f"ckb_errs_a={errs_a} ckb_errs_b={errs_b} "
            f"err_a={all_err_a[:5]} err_b={all_err_b[:5]}"
        )
        assert fc_err is None, f"{label} force shutdown RPC failed: {fc_err}"
        assert commit_info and commit_info["status"] == "committed", (
            f"{label} commitment tx not committed: {commit_info}; "
            f"errs_a={errs_a}; all_err_a={all_err_a}"
        )

        # 等待 B（及 A）感知到关闭交易后，揭示原像并追踪链上领取交易。
        claim_log_off_a = _log_size(node_a)
        claim_log_off_b = _log_size(node_b)

        def mine_and_wait_trace(
            min_len: int, wait_s: float = ONCHAIN_SETTLE_TIMEOUT
        ) -> list[dict]:
            t_start = time.monotonic()
            t_end = t_start + wait_s
            bumped_epoch = False
            trace = self.get_ln_tx_trace(commit_tx)
            while time.monotonic() < t_end:
                for txh in _pool_tx_hashes(ckb_client):
                    self.Miner.miner_until_tx_committed(self.node, txh)
                trace = self.get_ln_tx_trace(commit_tx)
                if len(trace) >= min_len:
                    return trace
                if not bumped_epoch and time.monotonic() - t_start >= 25.0:
                    ts_before = int(ckb_client.get_tip_header()["timestamp"], 16)
                    ckb_client.generate_epochs("0x2", wait_time=0)
                    ts_after = int(ckb_client.get_tip_header()["timestamp"], 16)
                    print(
                        f"[OBS {label}] generated 2 epochs ts_delta_ms={ts_after - ts_before}"
                    )
                    bumped_epoch = True
                self.Miner.miner_with_version(self.node, "0x0")
                time.sleep(2.0)
            return trace

        # B 揭示第 1 笔 A->B 原像。
        client_b.settle_invoice(
            {"payment_hash": ab_hashes[0], "payment_preimage": ab_pre[ab_hashes[0]]}
        )
        trace1 = mine_and_wait_trace(2)
        claim_infos_1 = [_inspect_ckb_tx(ckb_client, t["tx_hash"]) for t in trace1[1:]]
        print(
            f"[OBS {label}] after B settle 1: trace_len={len(trace1)} claims={claim_infos_1} "
            f"ckb_errs_b={_find_log_lines_since(node_b, claim_log_off_b, CKB_ERROR_KEYWORDS)} "
            f"err_b={_find_log_lines_since(node_b, claim_log_off_b, ('ERROR',), limit=5)}"
        )

        # (b) 追加 B 揭示 5 笔；(c) 追加 A 揭示 1 笔 B->A 原像。
        if extra_claims_b > 0:
            for ph in ab_hashes[1 : 1 + extra_claims_b]:
                client_b.settle_invoice(
                    {"payment_hash": ph, "payment_preimage": ab_pre[ph]}
                )
            prev_len = len(trace1)
            trace2 = mine_and_wait_trace(prev_len + 1)
            claim_infos_2 = [
                _inspect_ckb_tx(ckb_client, t["tx_hash"]) for t in trace2[prev_len:]
            ]
            print(
                f"[OBS {label}] after B settle +{extra_claims_b}: trace_len={len(trace2)} "
                f"new_claims={claim_infos_2} "
                f"ckb_errs_b={_find_log_lines_since(node_b, claim_log_off_b, CKB_ERROR_KEYWORDS)} "
                f"err_b={_find_log_lines_since(node_b, claim_log_off_b, ('ERROR',), limit=5)}"
            )
            assert len(trace1) >= 2, f"{label} B first preimage claim tx missing"
            assert (
                len(trace2) > prev_len
            ), f"{label} B extra {extra_claims_b} claim tx missing"
        elif bidir:
            prev_len = len(trace1)
            client_a.settle_invoice(
                {"payment_hash": ba_hashes[0], "payment_preimage": ba_pre[ba_hashes[0]]}
            )
            trace2 = mine_and_wait_trace(prev_len + 1)
            claim_infos_2 = [
                _inspect_ckb_tx(ckb_client, t["tx_hash"]) for t in trace2[prev_len:]
            ]
            print(
                f"[OBS {label}] after A settle 1: trace_len={len(trace2)} "
                f"new_claims={claim_infos_2} "
                f"ckb_errs_a={_find_log_lines_since(node_a, claim_log_off_a, CKB_ERROR_KEYWORDS)} "
                f"err_a={_find_log_lines_since(node_a, claim_log_off_a, ('ERROR',), limit=5)}"
            )
            assert len(trace1) >= 2, f"{label} B preimage claim tx missing"
            assert len(trace2) > prev_len, f"{label} A preimage claim tx missing"
        else:
            assert len(trace1) >= 2, f"{label} B first preimage claim tx missing"

        final_errs_a = _find_log_lines_since(node_a, log_off_a, CKB_ERROR_KEYWORDS)
        final_errs_b = _find_log_lines_since(node_b, log_off_b, CKB_ERROR_KEYWORDS)
        assert (
            not final_errs_a and not final_errs_b
        ), f"{label} CKB/panic errors in logs: a={final_errs_a}, b={final_errs_b}"

    # TEST-MAP: PCR-12
    def test_force_close_with_125_pending_tlcs_and_onchain_claim(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,200 CKB 公开通道（watchtower_check_interval_seconds=5）。
        1. A->B 锁满 125 笔 1 CKB 持单后由 A 发起 shutdown_channel(force=True)，记录 commitment tx 字节数与 cycles 并确认入块。
        2. B 先揭示 1 笔再揭示 5 笔原像，验证链上 preimage 领取交易入块且无体积/cycles/fee 报错。
        """
        self._run_force_close_scenario("PCR-12b", bidir=False, extra_claims_b=5)

    # TEST-MAP: PCR-12
    def test_force_close_with_250_bidirectional_pending_tlcs_and_claims(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,200 CKB 双向通道（先推送 400 CKB 至 B，watchtower_check_interval_seconds=5）。
        1. A->B 125 笔与 B->A 125 笔（合计 250 笔）全部锁定后由 A 强关，记录 commitment tx 字节数与 cycles 并确认入块。
        2. 分别由 B 揭示 1 笔 A->B 原像、由 A 揭示 1 笔 B->A 原像，验证双向链上 preimage 领取交易均入块且无体积/cycles/fee 报错。
        """
        self._run_force_close_scenario("PCR-12c", bidir=True, extra_claims_b=0)

    # TEST-MAP: PCR-13
    def test_bidirectional_single_channel_250_tlcs_and_restarts(self):
        """
        拓扑：A - B 单条 1,200 CKB 公开通道（先推送 400 CKB 至 B）。
        1. 交替发起 A->B 125 笔与 B->A 125 笔（合计 250 笔）1 CKB 持单，验双端各自 125 Outbound + 125 Inbound。
        2. 双方各自发第 126 笔，验 60s 内均 Failed 且 250 笔无损。
        3. 依次重启 A 与 B（保留数据目录），验恢复 ChannelReady 且 250 笔零丢失。
        4. A->B 结 2 取 1、B->A 结 1 取 1（净转移 1 CKB 至 B），各自补发回 125+125，验双端余额守恒。
        """
        node_a = self.fiber1
        node_b = self.fiber2
        client_a = _single_try_client(node_a)
        client_b = _single_try_client(node_b)

        ch_id = self.open_channel(
            node_a, node_b, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_a = _wait_channel_ready(client_a, ch_id, "A")
        _wait_channel_ready(client_b, ch_id, "B")
        op = ch_a["channel_outpoint"]
        _wait_route_present(
            client_a,
            [{"pubkey": node_b.get_pubkey(), "channel_outpoint": op}],
            True,
            "A->B",
            400 * CKB,
        )
        ppre = self.generate_random_preimage()
        pph = _sha256_hex(ppre)
        pinv = client_b.new_invoice(
            {
                "amount": hex(400 * CKB),
                "currency": "Fibd",
                "description": "pcr13 push",
                "payment_preimage": ppre,
                "hash_algorithm": "sha256",
            }
        )
        rt = client_a.build_router(
            {
                "amount": hex(400 * CKB),
                "hops_info": [{"pubkey": node_b.get_pubkey(), "channel_outpoint": op}],
            }
        )["router_hops"]
        client_a.send_payment_with_router(
            {"invoice": pinv["invoice_address"], "router": rt}
        )
        _wait_payment_status(client_a, pph, "Success")
        _wait_invoice_status(client_b, pph, "Paid")
        ch_a = _wait_committed_tlcs(
            client_a, ch_id, "Outbound", set(), 0, "A after push"
        )
        _wait_route_present(
            client_b,
            [{"pubkey": node_a.get_pubkey(), "channel_outpoint": op}],
            True,
            "B->A",
        )
        l0, r0, _, _ = _balances(ch_a)

        # 1. 交替发起 A->B 125 笔与 B->A 125 笔持单。
        ab_h, ab_pre = [], {}
        ba_h, ba_pre = [], {}
        for idx in range(125):
            pre1 = self.generate_random_preimage()
            ph1 = _sha256_hex(pre1)
            inv1 = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr13 ab {idx}",
                    "payment_hash": ph1,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment({"invoice": inv1["invoice_address"]})
            ab_h.append(ph1)
            ab_pre[ph1] = pre1

            pre2 = self.generate_random_preimage()
            ph2 = _sha256_hex(pre2)
            inv2 = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr13 ba {idx}",
                    "payment_hash": ph2,
                    "hash_algorithm": "sha256",
                }
            )
            client_b.send_payment({"invoice": inv2["invoice_address"]})
            ba_h.append(ph2)
            ba_pre[ph2] = pre2

        ab_set, ba_set = set(ab_h), set(ba_h)
        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", ab_set, 125 * HOLD_AMOUNT, "A out"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", ab_set, 125 * HOLD_AMOUNT, "B in"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Outbound", ba_set, 125 * HOLD_AMOUNT, "B out"
        )
        _wait_committed_tlcs(
            client_a, ch_id, "Inbound", ba_set, 125 * HOLD_AMOUNT, "A in"
        )
        assert _balances(_assert_channel_healthy(client_a, ch_id, 1, "A")) == (
            l0,
            r0,
            125 * HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
        )
        assert _balances(_assert_channel_healthy(client_b, ch_id, 1, "B")) == (
            r0,
            l0,
            125 * HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
        )

        # 2. 双方各自发第 126 笔，验 60s 内均 Failed。
        over_errs = {}
        for tag, pay_c, inv_c in (
            ("ab", client_a, client_b),
            ("ba", client_b, client_a),
        ):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = inv_c.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr13 {tag} 126",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            try:
                res = pay_c.send_payment({"invoice": inv["invoice_address"]})
                failed = _wait_payment_status(pay_c, ph, "Failed")
                over_errs[tag] = (res["status"], failed.get("failed_error"))
            except Exception as exc:
                over_errs[tag] = ("sync_err", str(exc))
            assert inv_c.get_invoice({"payment_hash": ph})["status"] == "Open"
        print(f"[OBS PCR-13] 126th rejections={over_errs}")

        # 3. 依次重启 A 与 B，验 250 笔零丢失。
        pk_a = node_a.get_pubkey()
        pk_b = node_b.get_pubkey()
        node_a.stop()
        _wait_peer_disconnected(client_b, pk_a, "B")
        _wait_port_bindable(self.fiber1_p2p_port)
        _wait_port_bindable(node_a.rpc_port)
        node_a.start(fnn_log_level=self.fnn_log_level)
        client_a = _single_try_client(node_a)
        _ensure_connected(node_a, client_a, node_b)
        _wait_channel_ready(client_a, ch_id, "A post-A-restart")
        _wait_channel_ready(client_b, ch_id, "B post-A-restart")

        node_b.stop()
        _wait_peer_disconnected(client_a, pk_b, "A")
        _wait_port_bindable(self.fiber2_p2p_port)
        _wait_port_bindable(node_b.rpc_port)
        node_b.start(fnn_log_level=self.fnn_log_level)
        client_b = _single_try_client(node_b)
        _ensure_connected(node_a, client_a, node_b)
        _wait_channel_ready(client_a, ch_id, "A post-B-restart")
        _wait_channel_ready(client_b, ch_id, "B post-B-restart")
        _wait_route_present(
            client_a, [{"pubkey": pk_b, "channel_outpoint": op}], True, "A->B post"
        )
        _wait_route_present(
            client_b, [{"pubkey": pk_a, "channel_outpoint": op}], True, "B->A post"
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(client_a)[ch_id], "Outbound")
            == ab_set
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(client_a)[ch_id], "Inbound") == ba_set
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(client_b)[ch_id], "Outbound")
            == ba_set
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(client_b)[ch_id], "Inbound") == ab_set
        )

        # 4. A->B 结 2 取 1、B->A 结 1 取 1（净转移 1 CKB 至 B），各自补发回 125+125。
        for ph in ab_h[:2]:
            client_b.settle_invoice(
                {"payment_hash": ph, "payment_preimage": ab_pre[ph]}
            )
        client_b.cancel_invoice({"payment_hash": ab_h[2]})
        client_a.settle_invoice(
            {"payment_hash": ba_h[0], "payment_preimage": ba_pre[ba_h[0]]}
        )
        client_a.cancel_invoice({"payment_hash": ba_h[1]})

        for ph in ab_h[:2]:
            _wait_payment_status(client_a, ph, "Success")
        _wait_payment_status(client_a, ab_h[2], "Failed")
        _wait_payment_status(client_b, ba_h[0], "Success")
        _wait_payment_status(client_b, ba_h[1], "Failed")

        ab_remain = set(ab_h[3:])
        ba_remain = set(ba_h[2:])
        for idx in range(3):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr13 ab refill {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment({"invoice": inv["invoice_address"]})
            ab_remain.add(ph)
        for idx in range(2):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr13 ba refill {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_b.send_payment({"invoice": inv["invoice_address"]})
            ba_remain.add(ph)

        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", ab_remain, 125 * HOLD_AMOUNT, "A out final"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", ab_remain, 125 * HOLD_AMOUNT, "B in final"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Outbound", ba_remain, 125 * HOLD_AMOUNT, "B out final"
        )
        _wait_committed_tlcs(
            client_a, ch_id, "Inbound", ba_remain, 125 * HOLD_AMOUNT, "A in final"
        )
        assert _balances(_assert_channel_healthy(client_a, ch_id, 1, "A")) == (
            l0 - HOLD_AMOUNT,
            r0 + HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
        )
        assert _balances(_assert_channel_healthy(client_b, ch_id, 1, "B")) == (
            r0 + HOLD_AMOUNT,
            l0 - HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
        )

    # TEST-MAP: PCR-14
    def test_negotiated_asymmetric_max_tlc_100_vs_125(self):
        """
        拓扑：A - B 单条双边出资公开通道（B 在 accept_channel 设 max_tlc_number_in_flight=100，A 保持默认 125）。
        1. 关闭 B 的自动接受后由 A 发起 1,000 CKB open_channel，B 显式以 500 CKB 与 max_tlc_number_in_flight=100 调用 accept_channel 并等待就绪。
        2. A->B 锁定 100 笔持单（跨旧 90 阈值）并验第 101 笔失败；同时 B->A 锁定 125 笔并验第 126 笔失败（验证非对称方向性）。
        3. A->B 与 B->A 各结算 1 笔后补发 1 笔恢复 100 与 125，验双端余额守恒。
        """
        node_a = self.fiber1
        node_b = self.start_new_fiber(
            self.generate_account(2000),
            self._fiber_config(
                fiber_open_channel_auto_accept_min_ckb_funding_amount=10000 * CKB
            ),
        )
        client_a = _single_try_client(node_a)
        client_b = _single_try_client(node_b)
        ckb_client = self.node.getClient()

        node_a.connect_peer(node_b)
        _wait_peer_connected(client_a, node_b.get_pubkey(), "A")
        _wait_peer_connected(client_b, node_a.get_pubkey(), "B")

        # 1. A 发起 open_channel（默认 125），B 显式 accept_channel(max_tlc_number_in_flight=100)。
        tmp = client_a.open_channel(
            {
                "pubkey": node_b.get_pubkey(),
                "funding_amount": hex(1000 * CKB),
                "public": True,
            }
        )
        tmp_id = tmp["temporary_channel_id"]
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            try:
                client_b.accept_channel(
                    {
                        "temporary_channel_id": tmp_id,
                        "funding_amount": hex(500 * CKB),
                        "max_tlc_number_in_flight": hex(100),
                    }
                )
                break
            except Exception:
                time.sleep(0.3)
        else:
            raise AssertionError("B failed to accept_channel within 30s")

        # 挖块确认 funding tx 并等待双端 ChannelReady。
        ch_id = None
        deadline = time.monotonic() + CHANNEL_READY_TIMEOUT
        while time.monotonic() < deadline:
            for txh in _pool_tx_hashes(ckb_client):
                self.Miner.miner_until_tx_committed(self.node, txh)
            chs_a = client_a.list_channels({"pubkey": node_b.get_pubkey()})["channels"]
            chs_b = client_b.list_channels({"pubkey": node_a.get_pubkey()})["channels"]
            if (
                chs_a
                and chs_b
                and chs_a[0]["state"]["state_name"] == "ChannelReady"
                and chs_b[0]["state"]["state_name"] == "ChannelReady"
            ):
                ch_id = chs_a[0]["channel_id"]
                break
            self.Miner.miner_with_version(self.node, "0x0")
            time.sleep(0.5)
        assert ch_id is not None, "asymmetric channel did not reach ChannelReady"
        ch_a = _channels_by_id(client_a)[ch_id]
        op = ch_a["channel_outpoint"]
        _wait_route_present(
            client_a,
            [{"pubkey": node_b.get_pubkey(), "channel_outpoint": op}],
            True,
            "A->B",
        )
        _wait_route_present(
            client_b,
            [{"pubkey": node_a.get_pubkey(), "channel_outpoint": op}],
            True,
            "B->A",
        )
        l0, r0, _, _ = _balances(ch_a)
        assert (
            l0 >= 200 * CKB and r0 >= 200 * CKB
        ), f"unexpected balances: l0={l0}, r0={r0}"

        # 2. A->B 打满 100 拒第 101；B->A 打满 125 拒第 126。
        ab_h, ab_pre = [], {}
        for idx in range(100):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr14 ab {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment({"invoice": inv["invoice_address"]})
            ab_h.append(ph)
            ab_pre[ph] = pre
        ab_set = set(ab_h)
        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", ab_set, 100 * HOLD_AMOUNT, "A out 100"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", ab_set, 100 * HOLD_AMOUNT, "B in 100"
        )

        over_ab = _sha256_hex(self.generate_random_preimage())
        inv_over_ab = client_b.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr14 ab 101",
                "payment_hash": over_ab,
                "hash_algorithm": "sha256",
            }
        )
        try:
            res = client_a.send_payment({"invoice": inv_over_ab["invoice_address"]})
            f_ab = _wait_payment_status(client_a, over_ab, "Failed")
            obs_ab = (res["status"], f_ab.get("failed_error"))
        except Exception as exc:
            obs_ab = ("sync_err", str(exc))
        assert client_b.get_invoice({"payment_hash": over_ab})["status"] == "Open"

        ba_h, ba_pre = [], {}
        for idx in range(125):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr14 ba {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_b.send_payment({"invoice": inv["invoice_address"]})
            ba_h.append(ph)
            ba_pre[ph] = pre
        ba_set = set(ba_h)
        _wait_committed_tlcs(
            client_b, ch_id, "Outbound", ba_set, 125 * HOLD_AMOUNT, "B out 125"
        )
        _wait_committed_tlcs(
            client_a, ch_id, "Inbound", ba_set, 125 * HOLD_AMOUNT, "A in 125"
        )

        over_ba = _sha256_hex(self.generate_random_preimage())
        inv_over_ba = client_a.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr14 ba 126",
                "payment_hash": over_ba,
                "hash_algorithm": "sha256",
            }
        )
        try:
            res = client_b.send_payment({"invoice": inv_over_ba["invoice_address"]})
            f_ba = _wait_payment_status(client_b, over_ba, "Failed")
            obs_ba = (res["status"], f_ba.get("failed_error"))
        except Exception as exc:
            obs_ba = ("sync_err", str(exc))
        assert client_a.get_invoice({"payment_hash": over_ba})["status"] == "Open"
        print(f"[OBS PCR-14] ab_101={obs_ab} ba_126={obs_ba}")

        # 3. A->B 结算 1 笔并补发恢复 100；B->A 结算 2 笔并补发恢复 125（非对称净转移 1 CKB 至 A）。
        client_b.settle_invoice(
            {"payment_hash": ab_h[0], "payment_preimage": ab_pre[ab_h[0]]}
        )
        _wait_payment_status(client_a, ab_h[0], "Success")
        new_ab = _sha256_hex(self.generate_random_preimage())
        inv_nab = client_b.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr14 ab refill",
                "payment_hash": new_ab,
                "hash_algorithm": "sha256",
            }
        )
        client_a.send_payment({"invoice": inv_nab["invoice_address"]})

        for ph in ba_h[:2]:
            client_a.settle_invoice(
                {"payment_hash": ph, "payment_preimage": ba_pre[ph]}
            )
            _wait_payment_status(client_b, ph, "Success")
        new_ba = []
        for idx in range(2):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr14 ba refill {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_b.send_payment({"invoice": inv["invoice_address"]})
            new_ba.append(ph)

        ab_exp = (ab_set - {ab_h[0]}) | {new_ab}
        ba_exp = (ba_set - set(ba_h[:2])) | set(new_ba)
        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", ab_exp, 100 * HOLD_AMOUNT, "A out final"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", ab_exp, 100 * HOLD_AMOUNT, "B in final"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Outbound", ba_exp, 125 * HOLD_AMOUNT, "B out final"
        )
        _wait_committed_tlcs(
            client_a, ch_id, "Inbound", ba_exp, 125 * HOLD_AMOUNT, "A in final"
        )
        assert _balances(_assert_channel_healthy(client_a, ch_id, 1, "A")) == (
            l0 + HOLD_AMOUNT,
            r0 - HOLD_AMOUNT,
            100 * HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
        )
        assert _balances(_assert_channel_healthy(client_b, ch_id, 1, "B")) == (
            r0 - HOLD_AMOUNT,
            l0 + HOLD_AMOUNT,
            125 * HOLD_AMOUNT,
            100 * HOLD_AMOUNT,
        )

    # TEST-MAP: PCR-15
    def test_insufficient_balance_at_119_pending_tlcs(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,000 CKB 公开通道（默认上限 125）。
        1. A->B 锁定 119 笔 1 CKB 持单。
        2. 发第 120 笔金额为 l0 - 119 CKB + 10 CKB（超余额但未超 125 槽），验失败且 119 笔无损。
        3. 再发 1 笔余额充足的 1 CKB 持单，验成功锁定至 120 条（超余额失败未误杀通道）。
        """
        sender = self.fiber1
        receiver = self.fiber2
        sender_client = _single_try_client(sender)
        receiver_client = _single_try_client(receiver)

        ch_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_a = _wait_channel_ready(sender_client, ch_id, "A")
        _wait_channel_ready(receiver_client, ch_id, "B")
        op = ch_a["channel_outpoint"]
        _wait_route_present(
            sender_client,
            [{"pubkey": receiver.get_pubkey(), "channel_outpoint": op}],
            True,
            "A->B",
        )
        l0, r0, _, _ = _balances(ch_a)

        # 1. 锁定 119 笔 1 CKB 持单。
        hashes = []
        for idx in range(119):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = receiver_client.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr15 hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            sender_client.send_payment({"invoice": inv["invoice_address"]})
            hashes.append(ph)
        hset = set(hashes)
        _wait_committed_tlcs(
            sender_client, ch_id, "Outbound", hset, 119 * HOLD_AMOUNT, "A 119"
        )
        _wait_committed_tlcs(
            receiver_client, ch_id, "Inbound", hset, 119 * HOLD_AMOUNT, "B 119"
        )

        # 2. 第 120 笔超剩余余额，验失败。
        over_amount = l0 - 119 * HOLD_AMOUNT + 10 * CKB
        over_ph = _sha256_hex(self.generate_random_preimage())
        over_inv = receiver_client.new_invoice(
            {
                "amount": hex(over_amount),
                "currency": "Fibd",
                "description": "pcr15 over balance",
                "payment_hash": over_ph,
                "hash_algorithm": "sha256",
            }
        )
        sync_err = None
        async_err = None
        try:
            res = sender_client.send_payment({"invoice": over_inv["invoice_address"]})
            failed = _wait_payment_status(sender_client, over_ph, "Failed")
            async_err = (res["status"], failed.get("failed_error"))
        except Exception as exc:
            sync_err = str(exc)
        print(
            f"[OBS PCR-15] l0={l0} over_amount={over_amount} "
            f"sync_err={sync_err!r} async_err={async_err!r}"
        )
        assert sync_err is not None or async_err is not None
        assert (
            receiver_client.get_invoice({"payment_hash": over_ph})["status"] == "Open"
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(sender_client)[ch_id], "Outbound")
            == hset
        )

        # 3. 发 1 笔 1 CKB 持单，验成功锁定至 120 条。
        ok_ph = _sha256_hex(self.generate_random_preimage())
        ok_inv = receiver_client.new_invoice(
            {
                "amount": hex(HOLD_AMOUNT),
                "currency": "Fibd",
                "description": "pcr15 valid 120th",
                "payment_hash": ok_ph,
                "hash_algorithm": "sha256",
            }
        )
        sender_client.send_payment({"invoice": ok_inv["invoice_address"]})
        hset.add(ok_ph)
        _wait_committed_tlcs(
            sender_client, ch_id, "Outbound", hset, 120 * HOLD_AMOUNT, "A 120"
        )
        _wait_committed_tlcs(
            receiver_client, ch_id, "Inbound", hset, 120 * HOLD_AMOUNT, "B 120"
        )
        assert _balances(_assert_channel_healthy(sender_client, ch_id, 1, "A")) == (
            l0,
            r0,
            120 * HOLD_AMOUNT,
            0,
        )

    # TEST-MAP: PCR-16
    def test_real_history_failure_plus_100_pending_tlcs(self):
        """
        拓扑：sender (A) - relay (B) - receiver (C)，ab 与 bc 各 1,200 CKB 公开通道。
        1. B 向 C 自发 1 笔持单将 bc 剩余可用余额压至 150 CKB（仅占 1 槽），A 向 C 发 200 CKB 触发真实远端余额不足并写入历史失败（fail_amount = 200 CKB）。
        2. A 向 C 连续发 100 笔 1 CKB 持单（跨旧两跳 30 笔阈值），验全部 100 笔四视角 Committed（历史概率降低叠加 100 笔在途不被误杀）。
        3. C 取消 B 的占资持单使 bc 恢复 ~1,000 CKB 可用余额，A 未重启再发 200 CKB 普通付款，验仍被 A 侧历史拒绝且 100 笔持单无损。
        """
        sender = self.fiber1
        relay = self.fiber2
        self.faucet(sender.account_private, 2000)
        self.faucet(relay.account_private, 2000)
        receiver = self.start_new_fiber(self.generate_account(1000))
        client_a = _single_try_client(sender)
        client_b = _single_try_client(relay)
        client_c = _single_try_client(receiver)

        ab_id = self.open_channel(
            sender, relay, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        bc_id = self.open_channel(
            relay, receiver, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ab_a = _wait_channel_ready(client_a, ab_id, "A ab")
        _wait_channel_ready(client_b, ab_id, "B ab")
        bc_b = _wait_channel_ready(client_b, bc_id, "B bc")
        _wait_channel_ready(client_c, bc_id, "C bc")
        ab_op = ab_a["channel_outpoint"]
        bc_op = bc_b["channel_outpoint"]
        _wait_graph_channel_fee(client_a, bc_op, relay.get_pubkey(), DEFAULT_FEE_RATE)
        _wait_route_present(
            client_a,
            [
                {"pubkey": relay.get_pubkey(), "channel_outpoint": ab_op},
                {"pubkey": receiver.get_pubkey(), "channel_outpoint": bc_op},
            ],
            True,
            "A->B->C",
        )
        _wait_route_present(
            client_b,
            [{"pubkey": receiver.get_pubkey(), "channel_outpoint": bc_op}],
            True,
            "B->C",
        )
        bc_l0, _, _, _ = _balances(bc_b)

        # 1. B 锁定占资持单留 150 CKB，A 发 200 CKB 触发真实历史失败。
        block_amt = bc_l0 - 150 * CKB
        block_ph = _sha256_hex(self.generate_random_preimage())
        block_inv = client_c.new_invoice(
            {
                "amount": hex(block_amt),
                "currency": "Fibd",
                "description": "pcr16 block",
                "payment_hash": block_ph,
                "hash_algorithm": "sha256",
            }
        )
        rt_bc = client_b.build_router(
            {
                "amount": hex(block_amt),
                "hops_info": [
                    {"pubkey": receiver.get_pubkey(), "channel_outpoint": bc_op}
                ],
            }
        )["router_hops"]
        client_b.send_payment_with_router(
            {"invoice": block_inv["invoice_address"], "router": rt_bc}
        )
        _wait_committed_tlcs(
            client_b, bc_id, "Outbound", {block_ph}, block_amt, "B bc block"
        )
        _wait_committed_tlcs(
            client_c, bc_id, "Inbound", {block_ph}, block_amt, "C bc block"
        )

        fail1_pre = self.generate_random_preimage()
        fail1_ph = _sha256_hex(fail1_pre)
        fail1_inv = client_c.new_invoice(
            {
                "amount": hex(200 * CKB),
                "currency": "Fibd",
                "description": "pcr16 fail 200",
                "payment_preimage": fail1_pre,
                "hash_algorithm": "sha256",
            }
        )
        fail1_res = client_a.send_payment(
            {"invoice": fail1_inv["invoice_address"], "max_fee_amount": hex(5 * CKB)}
        )
        fail1 = _wait_payment_status(client_a, fail1_ph, "Failed")
        print(
            f"[OBS PCR-16] initial 200CKB send_status={fail1_res['status']} "
            f"failed_error={fail1.get('failed_error')!r}"
        )
        assert client_c.get_invoice({"payment_hash": fail1_ph})["status"] == "Open"

        # 2. A 发 100 笔 1 CKB 持单，验全部 100 笔四视角 Committed。
        fee_1 = _forward_fee(HOLD_AMOUNT, DEFAULT_FEE_RATE)
        a_hashes = []
        for idx in range(100):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_c.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr16 hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment({"invoice": inv["invoice_address"]})
            a_hashes.append(ph)
        a_set = set(a_hashes)
        _wait_committed_tlcs(
            client_a, ab_id, "Outbound", a_set, 100 * (HOLD_AMOUNT + fee_1), "A ab"
        )
        _wait_committed_tlcs(
            client_b, ab_id, "Inbound", a_set, 100 * (HOLD_AMOUNT + fee_1), "B ab"
        )
        _wait_committed_tlcs(
            client_b,
            bc_id,
            "Outbound",
            a_set | {block_ph},
            block_amt + 100 * HOLD_AMOUNT,
            "B bc",
        )
        _wait_committed_tlcs(
            client_c,
            bc_id,
            "Inbound",
            a_set | {block_ph},
            block_amt + 100 * HOLD_AMOUNT,
            "C bc",
        )

        # 3. C 取消 B 的占资持单后，A 未重启再发 200 CKB，验仍被 A 侧历史拒绝且 100 笔无损。
        client_c.cancel_invoice({"payment_hash": block_ph})
        _wait_payment_status(client_b, block_ph, "Failed")
        _wait_invoice_status(client_c, block_ph, "Cancelled")
        _wait_committed_tlcs(
            client_b, bc_id, "Outbound", a_set, 100 * HOLD_AMOUNT, "B bc unblocked"
        )
        _wait_committed_tlcs(
            client_c, bc_id, "Inbound", a_set, 100 * HOLD_AMOUNT, "C bc unblocked"
        )

        fail2_pre = self.generate_random_preimage()
        fail2_ph = _sha256_hex(fail2_pre)
        fail2_inv = client_c.new_invoice(
            {
                "amount": hex(200 * CKB),
                "currency": "Fibd",
                "description": "pcr16 retry 200 after unblock",
                "payment_preimage": fail2_pre,
                "hash_algorithm": "sha256",
            }
        )
        sync_err = None
        async_status = None
        try:
            r2 = client_a.send_payment(
                {
                    "invoice": fail2_inv["invoice_address"],
                    "max_fee_amount": hex(5 * CKB),
                }
            )
            f2 = _wait_payment_status(client_a, fail2_ph, "Failed")
            async_status = (r2["status"], f2.get("failed_error"))
        except Exception as exc:
            sync_err = str(exc)
        print(
            f"[OBS PCR-16] post-unblock 200CKB sync_err={sync_err!r} async_status={async_status!r}"
        )
        assert sync_err is not None or async_status is not None
        assert client_c.get_invoice({"payment_hash": fail2_ph})["status"] == "Open"
        assert (
            _committed_tlc_hashes(_channels_by_id(client_a)[ab_id], "Outbound") == a_set
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(client_c)[bc_id], "Inbound") == a_set
        )

    # TEST-MAP: PCR-17
    def test_mpp_hits_full_125_tlc_channel(self):
        """
        拓扑：sender (A) - receiver (B)，单条 1,000 CKB 公开通道（默认上限 125）。
        1. A->B 锁满 125 笔 1 CKB 持单后，B 建 50 CKB allow_mpp=True 发票，A 发起付款；验 <= 120s 内 Failed、无强关、125 笔无损，记录 failed_error 与 TlcNumberExceedLimit 日志增量。
        2. B 结算 1 笔 1 CKB 持单释放 1 槽后，A 依次发 1 CKB、10 CKB、20 CKB 普通付款并记录各笔结果。
        """
        sender = self.fiber1
        receiver = self.fiber2
        client_a = _single_try_client(sender)
        client_b = _single_try_client(receiver)

        ch_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch_a = _wait_channel_ready(client_a, ch_id, "A")
        _wait_channel_ready(client_b, ch_id, "B")
        op = ch_a["channel_outpoint"]
        _wait_route_present(
            client_a,
            [{"pubkey": receiver.get_pubkey(), "channel_outpoint": op}],
            True,
            "A->B",
        )

        # 1. 锁满 125 笔后发起 50 CKB MPP 付款。
        hashes, preimages = [], {}
        for idx in range(125):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr17a hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment({"invoice": inv["invoice_address"]})
            hashes.append(ph)
            preimages[ph] = pre
        hset = set(hashes)
        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", hset, 125 * HOLD_AMOUNT, "A 125"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", hset, 125 * HOLD_AMOUNT, "B 125"
        )
        l0, r0, _, _ = _balances(_channels_by_id(client_a)[ch_id])

        log_off = _log_size(sender)
        mpp_pre = self.generate_random_preimage()
        mpp_ph = _sha256_hex(mpp_pre)
        mpp_inv = client_b.new_invoice(
            {
                "amount": hex(50 * CKB),
                "currency": "Fibd",
                "description": "pcr17a mpp 50",
                "payment_preimage": mpp_pre,
                "hash_algorithm": "sha256",
                "allow_mpp": True,
            }
        )
        mpp_sync_err = None
        mpp_failed_err = None
        mpp_send_status = None
        try:
            res = client_a.send_payment({"invoice": mpp_inv["invoice_address"]})
            mpp_send_status = res["status"]
            failed = _wait_payment_status(client_a, mpp_ph, "Failed", timeout=120.0)
            mpp_failed_err = failed.get("failed_error")
        except Exception as exc:
            mpp_sync_err = str(exc)
        time.sleep(0.5)
        exceed = _count_log_pattern_since(sender, log_off, "TlcNumberExceedLimit")
        print(
            f"[OBS PCR-17a] mpp_50 send_status={mpp_send_status!r} sync_err={mpp_sync_err!r} "
            f"failed_error={mpp_failed_err!r} tlc_exceed_logs={exceed}"
        )
        assert mpp_sync_err is not None or mpp_failed_err is not None
        assert client_b.get_invoice({"payment_hash": mpp_ph})["status"] == "Open"
        assert _balances(_assert_channel_healthy(client_a, ch_id, 1, "A")) == (
            l0,
            r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert (
            _committed_tlc_hashes(_channels_by_id(client_a)[ch_id], "Outbound") == hset
        )

        # 2. 结算 1 笔 1 CKB 后依次发 1、10、20 CKB 普通付款并记录观测。
        client_b.settle_invoice(
            {"payment_hash": hashes[0], "payment_preimage": preimages[hashes[0]]}
        )
        _wait_payment_status(client_a, hashes[0], "Success")
        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", hset - {hashes[0]}, 124 * HOLD_AMOUNT, "A 124"
        )
        probe_obs = []
        for amt_ckb in (1, 10, 20):
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = client_b.new_invoice(
                {
                    "amount": hex(amt_ckb * CKB),
                    "currency": "Fibd",
                    "description": f"pcr17a probe {amt_ckb}",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                }
            )
            try:
                client_a.send_payment({"invoice": inv["invoice_address"]})
                deadline = time.monotonic() + PAYMENT_FINAL_TIMEOUT
                st = None
                while time.monotonic() < deadline:
                    p = client_a.get_payment({"payment_hash": ph})
                    if p["status"] in ("Success", "Failed"):
                        st = (p["status"], p.get("failed_error"))
                        break
                    time.sleep(0.2)
                probe_obs.append((amt_ckb, st))
            except Exception as exc:
                probe_obs.append((amt_ckb, ("sync_err", str(exc))))
        print(f"[OBS PCR-17a] post-release probes={probe_obs}")
        assert _committed_tlc_hashes(_channels_by_id(client_a)[ch_id], "Outbound") == (
            hset - {hashes[0]}
        )

    # TEST-MAP: PCR-17
    def test_mpp_parallel_full_and_idle_channel_succeeds(self):
        """
        拓扑：sender (A) - receiver (B)，两条并行 1,000 CKB 公开通道 ch1、ch2。
        1. 定向在 ch1 锁满 125 笔 1 CKB 持单，ch2 保持 0 笔空闲。
        2. B 建 10 CKB allow_mpp=True 发票，A 发起付款，验经 ch2 Success 且 ch1 125 笔持单无损。
        """
        sender = self.fiber1
        receiver = self.fiber2
        self.faucet(sender.account_private, 3000)
        client_a = _single_try_client(sender)
        client_b = _single_try_client(receiver)

        ch1_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch2_id = self.open_channel(
            sender, receiver, 1000 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ch1_a = _wait_channel_ready(client_a, ch1_id, "A ch1")
        _wait_channel_ready(client_b, ch1_id, "B ch1")
        ch2_a = _wait_channel_ready(client_a, ch2_id, "A ch2")
        _wait_channel_ready(client_b, ch2_id, "B ch2")
        op1 = ch1_a["channel_outpoint"]
        op2 = ch2_a["channel_outpoint"]
        _wait_route_present(
            client_a,
            [{"pubkey": receiver.get_pubkey(), "channel_outpoint": op1}],
            True,
            "A->B ch1",
        )
        _wait_route_present(
            client_a,
            [{"pubkey": receiver.get_pubkey(), "channel_outpoint": op2}],
            True,
            "A->B ch2",
        )
        ch1_l0, ch1_r0, _, _ = _balances(ch1_a)
        ch2_l0, ch2_r0, _, _ = _balances(ch2_a)

        # 1. 定向在 ch1 锁满 125 笔持单。
        rt1 = client_a.build_router(
            {
                "amount": hex(HOLD_AMOUNT),
                "hops_info": [
                    {"pubkey": receiver.get_pubkey(), "channel_outpoint": op1}
                ],
            }
        )["router_hops"]
        hashes = []
        for idx in range(125):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr17b hold {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": rt1}
            )
            hashes.append(ph)
        hset = set(hashes)
        _wait_committed_tlcs(
            client_a, ch1_id, "Outbound", hset, 125 * HOLD_AMOUNT, "A ch1 125"
        )
        _wait_committed_tlcs(
            client_b, ch1_id, "Inbound", hset, 125 * HOLD_AMOUNT, "B ch1 125"
        )
        _wait_all_payments_inflight(client_a, hashes)

        # 2. 发 10 CKB allow_mpp=True 付款，验经 ch2 Success。
        log_off = _log_size(sender)
        mpp_pre = self.generate_random_preimage()
        mpp_ph = _sha256_hex(mpp_pre)
        mpp_inv = client_b.new_invoice(
            {
                "amount": hex(10 * CKB),
                "currency": "Fibd",
                "description": "pcr17b mpp 10",
                "payment_preimage": mpp_pre,
                "hash_algorithm": "sha256",
                "allow_mpp": True,
            }
        )
        client_a.send_payment({"invoice": mpp_inv["invoice_address"]})
        _wait_payment_status(client_a, mpp_ph, "Success", timeout=120.0)
        _wait_invoice_status(client_b, mpp_ph, "Paid")
        time.sleep(0.3)
        exceed = _count_log_pattern_since(sender, log_off, "TlcNumberExceedLimit")
        print(f"[OBS PCR-17b] mpp_10 succeeded via ch2, tlc_exceed_logs={exceed}")
        assert _balances(_assert_channel_healthy(client_a, ch1_id, 2, "A ch1")) == (
            ch1_l0,
            ch1_r0,
            125 * HOLD_AMOUNT,
            0,
        )
        assert _balances(_assert_channel_healthy(client_a, ch2_id, 2, "A ch2")) == (
            ch2_l0 - 10 * CKB,
            ch2_r0 + 10 * CKB,
            0,
            0,
        )
        assert _balances(_assert_channel_healthy(client_b, ch2_id, 2, "B ch2")) == (
            ch2_r0 + 10 * CKB,
            ch2_l0 - 10 * CKB,
            0,
            0,
        )

    # TEST-MAP: PCR-18
    def test_two_hop_dual_source_concurrent_oversubscribe_with_reverse(self):
        """
        拓扑：A - B - C 两跳公开通道 ab 与 bc（各 1,200 CKB，先各推送 300 CKB 使反向流动性充足）。
        1. 使用每线程独立 HTTP keep-alive 连接（32+32+16=80 线程）与 Barrier 同时并发发起：A->C 80 笔、B->C 80 笔（合计 160 笔同时冲击下游 bc 125 上限）、C->A 反向 40 笔。
        2. 等待收敛（<= 120s），验 160+40 笔全部到达节点（无 HTTP 429）、无 panic/无强关/0 笔卡 Created、B->C 严格 <= 125、C->A 全部 40 笔入账且三端四视角 TLC 与余额严格一致。
        """
        node_a = self.fiber1
        node_b = self.fiber2
        self.faucet(node_a.account_private, 2000)
        self.faucet(node_b.account_private, 2000)
        node_c = self.start_new_fiber(self.generate_account(1000))
        client_a = _single_try_client(node_a)
        client_b = _single_try_client(node_b)
        client_c = _single_try_client(node_c)
        pk_a, pk_b, pk_c = node_a.get_pubkey(), node_b.get_pubkey(), node_c.get_pubkey()

        ab_id = self.open_channel(
            node_a, node_b, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        bc_id = self.open_channel(
            node_b, node_c, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        ab_op = _wait_channel_ready(client_a, ab_id, "A ab")["channel_outpoint"]
        _wait_channel_ready(client_b, ab_id, "B ab")
        bc_op = _wait_channel_ready(client_b, bc_id, "B bc")["channel_outpoint"]
        _wait_channel_ready(client_c, bc_id, "C bc")

        _wait_route_present(
            client_a,
            [{"pubkey": pk_b, "channel_outpoint": ab_op}],
            True,
            "A->B",
            300 * CKB,
        )
        _wait_route_present(
            client_b,
            [{"pubkey": pk_c, "channel_outpoint": bc_op}],
            True,
            "B->C",
            300 * CKB,
        )
        for label, fc, tc, tpk, cid, op in [
            ("ab", client_a, client_b, pk_b, ab_id, ab_op),
            ("bc", client_b, client_c, pk_c, bc_id, bc_op),
        ]:
            pre = self.generate_random_preimage()
            ph = _sha256_hex(pre)
            inv = tc.new_invoice(
                {
                    "amount": hex(300 * CKB),
                    "currency": "Fibd",
                    "description": f"pcr18a push {label}",
                    "payment_preimage": pre,
                    "hash_algorithm": "sha256",
                }
            )
            rt = fc.build_router(
                {
                    "amount": hex(300 * CKB),
                    "hops_info": [{"pubkey": tpk, "channel_outpoint": op}],
                }
            )["router_hops"]
            fc.send_payment_with_router(
                {"invoice": inv["invoice_address"], "router": rt}
            )
            _wait_payment_status(fc, ph, "Success")
            _wait_invoice_status(tc, ph, "Paid")
            _wait_committed_tlcs(fc, cid, "Outbound", set(), 0, f"push {label}")

        _wait_graph_channel_fee(client_a, bc_op, pk_b, DEFAULT_FEE_RATE)
        _wait_graph_channel_fee(client_c, ab_op, pk_b, DEFAULT_FEE_RATE)
        _wait_route_present(
            client_a,
            [
                {"pubkey": pk_b, "channel_outpoint": ab_op},
                {"pubkey": pk_c, "channel_outpoint": bc_op},
            ],
            True,
            "A->B->C",
        )
        _wait_route_present(
            client_c,
            [
                {"pubkey": pk_b, "channel_outpoint": bc_op},
                {"pubkey": pk_a, "channel_outpoint": ab_op},
            ],
            True,
            "C->B->A",
        )
        ab_l0, ab_r0, _, _ = _balances(_channels_by_id(client_a)[ab_id])
        bc_l0, bc_r0, _, _ = _balances(_channels_by_id(client_b)[bc_id])

        # 1. 预建 A->C 80、B->C 80、C->A 40 张持单发票并同步并发发起。
        ac_items, bc_items, ca_items = [], [], []
        for idx in range(80):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_c.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18a ac {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            ac_items.append(("ac", node_a.client.url, ph, inv["invoice_address"]))

            ph2 = _sha256_hex(self.generate_random_preimage())
            inv2 = client_c.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18a bc {idx}",
                    "payment_hash": ph2,
                    "hash_algorithm": "sha256",
                }
            )
            bc_items.append(("bc", node_b.client.url, ph2, inv2["invoice_address"]))
        for idx in range(40):
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18a ca {idx}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            ca_items.append(("ca", node_c.client.url, ph, inv["invoice_address"]))

        off_a, off_b, off_c = _log_size(node_a), _log_size(node_b), _log_size(node_c)
        results, burst_s = self._run_keepalive_burst(
            [(32, ac_items), (32, bc_items), (16, ca_items)]
        )

        def split_tag(tag: str):
            ok = [ph for t, ph, is_ok, _, _, _ in results if t == tag and is_ok]
            err = [
                (ph, k, c, d)
                for t, ph, is_ok, k, c, d in results
                if t == tag and not is_ok
            ]
            reached = len(ok) + sum(1 for _, k, _, _ in err if k == "rpc_err")
            return ok, err, reached

        ac_ok, ac_err, ac_reached = split_tag("ac")
        bc_ok, bc_err, bc_reached = split_tag("bc")
        ca_ok, ca_err, ca_reached = split_tag("ca")

        # 2. 等待收敛：两跳超限付款会先短暂进入 Inflight 再异步回退为 Failed，因此联合轮询
        # 三端 get_payment 与四视角 Committed TLC 集合，直到完全一致且无 Created 中间态。
        fee_1 = _forward_fee(HOLD_AMOUNT, DEFAULT_FEE_RATE)
        deadline = time.monotonic() + BATCH_LOCK_TIMEOUT
        last_snap = None
        ac_inf, ac_fail, ac_stuck = [], [], []
        bc_inf, bc_fail, bc_stuck = [], [], []
        ca_inf, ca_fail, ca_stuck = [], [], []
        ac_set, bc_set, ca_set, bc_fwd_set = set(), set(), set(), set()

        def classify(cli: FiberRPCClient, hashes: list[str]):
            inf, fail, other = [], [], []
            for ph in hashes:
                p = cli.get_payment({"payment_hash": ph})
                st = p["status"]
                if st == "Inflight":
                    inf.append(ph)
                elif st == "Failed":
                    fail.append(p)
                else:
                    other.append(p)
            return inf, fail, other

        while time.monotonic() < deadline:
            ac_inf, ac_fail, ac_stuck = classify(client_a, ac_ok)
            bc_inf, bc_fail, bc_stuck = classify(client_b, bc_ok)
            ca_inf, ca_fail, ca_stuck = classify(client_c, ca_ok)
            ac_set, bc_set, ca_set = set(ac_inf), set(bc_inf), set(ca_inf)
            bc_fwd_set = ac_set | bc_set
            a_ab = _channels_by_id(client_a)[ab_id]
            b_chs = _channels_by_id(client_b)
            b_ab, b_bc = b_chs[ab_id], b_chs[bc_id]
            c_bc = _channels_by_id(client_c)[bc_id]
            last_snap = (
                len(ac_inf),
                len(ac_fail),
                len(ac_stuck),
                len(bc_inf),
                len(bc_fail),
                len(bc_stuck),
                len(ca_inf),
                len(ca_fail),
                len(ca_stuck),
                len(_committed_tlc_hashes(a_ab, "Outbound")),
                len(_committed_tlc_hashes(b_bc, "Outbound")),
                len(_committed_tlc_hashes(c_bc, "Outbound")),
            )
            if (
                not ac_stuck
                and not bc_stuck
                and not ca_stuck
                and _committed_tlc_hashes(a_ab, "Outbound") == ac_set
                and _active_tlc_hashes(a_ab, "Outbound") == ac_set
                and _committed_tlc_hashes(b_ab, "Inbound") == ac_set
                and _active_tlc_hashes(b_ab, "Inbound") == ac_set
                and _committed_tlc_hashes(b_bc, "Outbound") == bc_fwd_set
                and _active_tlc_hashes(b_bc, "Outbound") == bc_fwd_set
                and _committed_tlc_hashes(c_bc, "Inbound") == bc_fwd_set
                and _active_tlc_hashes(c_bc, "Inbound") == bc_fwd_set
                and _committed_tlc_hashes(c_bc, "Outbound") == ca_set
                and _active_tlc_hashes(c_bc, "Outbound") == ca_set
                and _committed_tlc_hashes(b_bc, "Inbound") == ca_set
                and _active_tlc_hashes(b_bc, "Inbound") == ca_set
                and _committed_tlc_hashes(b_ab, "Outbound") == ca_set
                and _active_tlc_hashes(b_ab, "Outbound") == ca_set
                and _committed_tlc_hashes(a_ab, "Inbound") == ca_set
                and _active_tlc_hashes(a_ab, "Inbound") == ca_set
            ):
                break
            time.sleep(0.5)
        else:
            raise AssertionError(
                f"PCR-18a did not converge to consistent payment/TLC state within "
                f"{BATCH_LOCK_TIMEOUT}s; last_snap={last_snap}"
            )

        time.sleep(0.3)
        panics = (
            len(_find_log_lines_since(node_a, off_a, ("panicked at",))),
            len(_find_log_lines_since(node_b, off_b, ("panicked at",))),
            len(_find_log_lines_since(node_c, off_c, ("panicked at",))),
        )
        print(
            f"[OBS PCR-18a] burst_s={burst_s:.2f} "
            f"ac=(reached={ac_reached},ok={len(ac_ok)},err={len(ac_err)},inf={len(ac_inf)},fail={len(ac_fail)},stuck={len(ac_stuck)}) "
            f"bc=(reached={bc_reached},ok={len(bc_ok)},err={len(bc_err)},inf={len(bc_inf)},fail={len(bc_fail)},stuck={len(bc_stuck)}) "
            f"bc_total={len(bc_fwd_set)} "
            f"ca=(reached={ca_reached},ok={len(ca_ok)},err={len(ca_err)},inf={len(ca_inf)},fail={len(ca_fail)},stuck={len(ca_stuck)}) "
            f"panics={panics}"
        )

        assert panics == (0, 0, 0), f"panic detected: {panics}"
        assert (
            ac_reached == 80 and bc_reached == 80 and ca_reached == 40
        ), f"dropped before fnn: ac={ac_err[:2]}, bc={bc_err[:2]}, ca={ca_err[:2]}"
        assert not ac_stuck and not bc_stuck and not ca_stuck
        assert len(bc_fwd_set) <= MAX_TLC_IN_FLIGHT, f"bc over limit: {len(bc_fwd_set)}"
        assert len(ca_inf) == 40, f"reverse C->A only locked {len(ca_inf)}/40"
        assert _balances(_assert_channel_healthy(client_a, ab_id, 1, "A ab")) == (
            ab_l0,
            ab_r0,
            len(ac_set) * (HOLD_AMOUNT + fee_1),
            len(ca_set) * HOLD_AMOUNT,
        )
        assert _balances(_assert_channel_healthy(client_b, bc_id, 2, "B bc")) == (
            bc_l0,
            bc_r0,
            len(bc_fwd_set) * HOLD_AMOUNT,
            len(ca_set) * (HOLD_AMOUNT + fee_1),
        )

    # TEST-MAP: PCR-18
    def test_bidirectional_125_boundary_concurrent_churn_and_burst(self):
        """
        拓扑：A - B 单条 1,200 CKB 公开通道（先推送 400 CKB 至 B）。
        1. 双向各锁满 125 笔 1 CKB 持单（合计 250 笔）。
        2. 使用 Barrier 同步并发交错：B 结算 10 笔 + 取消 10 笔 A->B（释放 20 槽）、A 结算 5 笔 + 取消 10 笔 B->A（释放 15 槽，净转移 5 CKB 至 B），同时 A->B 与 B->A 各自通过 20 个 keep-alive 线程并发突发 35 笔新付款（共 70 笔）。
        3. 等待收敛，验无 panic/无强关/0 笔卡 Created、双端 Committed 严格 <= 125、双端余额精确反映净转移 5 CKB；若因 H-1 导致 < 125，记录并探查是否存在槽位泄漏。
        """
        node_a = self.fiber1
        node_b = self.fiber2
        client_a = _single_try_client(node_a)
        client_b = _single_try_client(node_b)
        pk_a, pk_b = node_a.get_pubkey(), node_b.get_pubkey()

        ch_id = self.open_channel(
            node_a, node_b, 1200 * CKB, 0, DEFAULT_FEE_RATE, DEFAULT_FEE_RATE
        )
        op = _wait_channel_ready(client_a, ch_id, "A")["channel_outpoint"]
        _wait_channel_ready(client_b, ch_id, "B")
        _wait_route_present(
            client_a,
            [{"pubkey": pk_b, "channel_outpoint": op}],
            True,
            "A->B",
            400 * CKB,
        )
        ppre = self.generate_random_preimage()
        pph = _sha256_hex(ppre)
        pinv = client_b.new_invoice(
            {
                "amount": hex(400 * CKB),
                "currency": "Fibd",
                "description": "pcr18b push",
                "payment_preimage": ppre,
                "hash_algorithm": "sha256",
            }
        )
        rt = client_a.build_router(
            {
                "amount": hex(400 * CKB),
                "hops_info": [{"pubkey": pk_b, "channel_outpoint": op}],
            }
        )["router_hops"]
        client_a.send_payment_with_router(
            {"invoice": pinv["invoice_address"], "router": rt}
        )
        _wait_payment_status(client_a, pph, "Success")
        _wait_invoice_status(client_b, pph, "Paid")
        ch_a = _wait_committed_tlcs(
            client_a, ch_id, "Outbound", set(), 0, "A after push"
        )
        _wait_route_present(
            client_b, [{"pubkey": pk_a, "channel_outpoint": op}], True, "B->A"
        )
        l0, r0, _, _ = _balances(ch_a)

        # 1. 双向各锁满 125 笔。
        ab_h, ab_pre, ba_h, ba_pre = [], {}, [], {}
        for idx in range(125):
            p1 = self.generate_random_preimage()
            h1 = _sha256_hex(p1)
            i1 = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18b ab {idx}",
                    "payment_hash": h1,
                    "hash_algorithm": "sha256",
                }
            )
            client_a.send_payment({"invoice": i1["invoice_address"]})
            ab_h.append(h1)
            ab_pre[h1] = p1

            p2 = self.generate_random_preimage()
            h2 = _sha256_hex(p2)
            i2 = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18b ba {idx}",
                    "payment_hash": h2,
                    "hash_algorithm": "sha256",
                }
            )
            client_b.send_payment({"invoice": i2["invoice_address"]})
            ba_h.append(h2)
            ba_pre[h2] = p2

        _wait_committed_tlcs(
            client_a, ch_id, "Outbound", set(ab_h), 125 * HOLD_AMOUNT, "A out 125"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Inbound", set(ab_h), 125 * HOLD_AMOUNT, "B in 125"
        )
        _wait_committed_tlcs(
            client_b, ch_id, "Outbound", set(ba_h), 125 * HOLD_AMOUNT, "B out 125"
        )
        _wait_committed_tlcs(
            client_a, ch_id, "Inbound", set(ba_h), 125 * HOLD_AMOUNT, "A in 125"
        )

        # 预建新突发发票：A->B 35、B->A 35。
        new_ab, new_ba = [], []
        for idx in range(35):
            h1 = _sha256_hex(self.generate_random_preimage())
            i1 = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18b new ab {idx}",
                    "payment_hash": h1,
                    "hash_algorithm": "sha256",
                }
            )
            new_ab.append(("ab", node_a.client.url, h1, i1["invoice_address"]))
            h2 = _sha256_hex(self.generate_random_preimage())
            i2 = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18b new ba {idx}",
                    "payment_hash": h2,
                    "hash_algorithm": "sha256",
                }
            )
            new_ba.append(("ba", node_b.client.url, h2, i2["invoice_address"]))

        # 2. 并发交错 settle/cancel + 双向各 35 笔新突发。
        off_a, off_b = _log_size(node_a), _log_size(node_b)
        barrier = threading.Barrier(42)
        burst_results: list[tuple] = []
        res_lock = threading.Lock()

        def churn_b():
            cli = _single_try_client(node_b)
            barrier.wait(timeout=30.0)
            for idx in range(10):
                ph_s = ab_h[idx]
                cli.settle_invoice(
                    {"payment_hash": ph_s, "payment_preimage": ab_pre[ph_s]}
                )
                cli.cancel_invoice({"payment_hash": ab_h[10 + idx]})

        def churn_a():
            cli = _single_try_client(node_a)
            barrier.wait(timeout=30.0)
            for idx in range(10):
                if idx < 5:
                    ph_s = ba_h[idx]
                    cli.settle_invoice(
                        {"payment_hash": ph_s, "payment_preimage": ba_pre[ph_s]}
                    )
                cli.cancel_invoice({"payment_hash": ba_h[5 + idx]})

        def burst_worker(chunk: list[tuple]):
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=1, pool_maxsize=1)
            session.mount("http://", adapter)
            local = []
            try:
                barrier.wait(timeout=30.0)
                for tag, url, ph, addr in chunk:
                    ok, kind, code, detail = self._post_send_payment(
                        url, addr, session=session
                    )
                    local.append((tag, ph, ok, kind, code, detail))
            finally:
                session.close()
            with res_lock:
                burst_results.extend(local)

        chunks = [new_ab[i::20] for i in range(20)] + [new_ba[i::20] for i in range(20)]
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=42) as pool:
            futs = [pool.submit(churn_b), pool.submit(churn_a)]
            futs.extend(pool.submit(burst_worker, c) for c in chunks)
            for fut in futs:
                fut.result()
        elapsed = time.monotonic() - t0

        for ph in ab_h[:10]:
            _wait_payment_status(client_a, ph, "Success")
        for ph in ab_h[10:20]:
            _wait_payment_status(client_a, ph, "Failed")
        for ph in ba_h[:5]:
            _wait_payment_status(client_b, ph, "Success")
        for ph in ba_h[5:15]:
            _wait_payment_status(client_b, ph, "Failed")

        ab_ok = [ph for t, ph, ok, _, _, _ in burst_results if t == "ab" and ok]
        ab_err = [
            (ph, k, c, d)
            for t, ph, ok, k, c, d in burst_results
            if t == "ab" and not ok
        ]
        ba_ok = [ph for t, ph, ok, _, _, _ in burst_results if t == "ba" and ok]
        ba_err = [
            (ph, k, c, d)
            for t, ph, ok, k, c, d in burst_results
            if t == "ba" and not ok
        ]
        ab_reached = len(ab_ok) + sum(1 for _, k, _, _ in ab_err if k == "rpc_err")
        ba_reached = len(ba_ok) + sum(1 for _, k, _, _ in ba_err if k == "rpc_err")

        ab_inf, ab_fail, ab_stuck = _wait_payments_settled_from_created(
            client_a, ab_ok, 120.0
        )
        ba_inf, ba_fail, ba_stuck = _wait_payments_settled_from_created(
            client_b, ba_ok, 120.0
        )

        ab_kept = set(ab_h[20:]) | set(ab_inf)
        ba_kept = set(ba_h[15:]) | set(ba_inf)
        _wait_committed_tlcs(
            client_a,
            ch_id,
            "Outbound",
            ab_kept,
            len(ab_kept) * HOLD_AMOUNT,
            "A out churn",
        )
        _wait_committed_tlcs(
            client_b,
            ch_id,
            "Inbound",
            ab_kept,
            len(ab_kept) * HOLD_AMOUNT,
            "B in churn",
        )
        _wait_committed_tlcs(
            client_b,
            ch_id,
            "Outbound",
            ba_kept,
            len(ba_kept) * HOLD_AMOUNT,
            "B out churn",
        )
        _wait_committed_tlcs(
            client_a,
            ch_id,
            "Inbound",
            ba_kept,
            len(ba_kept) * HOLD_AMOUNT,
            "A in churn",
        )

        # 若因突发 H-1 未填满 125，串行补发验证无槽位泄漏（结算 1 CKB 已抬升 success_amount）。
        ab_refilled = 0
        ab_refill_err = None
        while len(ab_kept) < MAX_TLC_IN_FLIGHT:
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_b.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18b rf ab {ab_refilled}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            try:
                client_a.send_payment({"invoice": inv["invoice_address"]})
                _wait_payment_status(client_a, ph, "Inflight")
                ab_kept.add(ph)
                ab_refilled += 1
            except Exception as exc:
                ab_refill_err = str(exc)
                break
        ba_refilled = 0
        ba_refill_err = None
        while len(ba_kept) < MAX_TLC_IN_FLIGHT:
            ph = _sha256_hex(self.generate_random_preimage())
            inv = client_a.new_invoice(
                {
                    "amount": hex(HOLD_AMOUNT),
                    "currency": "Fibd",
                    "description": f"pcr18b rf ba {ba_refilled}",
                    "payment_hash": ph,
                    "hash_algorithm": "sha256",
                }
            )
            try:
                client_b.send_payment({"invoice": inv["invoice_address"]})
                _wait_payment_status(client_b, ph, "Inflight")
                ba_kept.add(ph)
                ba_refilled += 1
            except Exception as exc:
                ba_refill_err = str(exc)
                break

        _wait_committed_tlcs(
            client_a,
            ch_id,
            "Outbound",
            ab_kept,
            len(ab_kept) * HOLD_AMOUNT,
            "A out final",
        )
        _wait_committed_tlcs(
            client_b,
            ch_id,
            "Inbound",
            ab_kept,
            len(ab_kept) * HOLD_AMOUNT,
            "B in final",
        )
        _wait_committed_tlcs(
            client_b,
            ch_id,
            "Outbound",
            ba_kept,
            len(ba_kept) * HOLD_AMOUNT,
            "B out final",
        )
        _wait_committed_tlcs(
            client_a,
            ch_id,
            "Inbound",
            ba_kept,
            len(ba_kept) * HOLD_AMOUNT,
            "A in final",
        )

        time.sleep(0.3)
        panics = (
            len(_find_log_lines_since(node_a, off_a, ("panicked at",))),
            len(_find_log_lines_since(node_b, off_b, ("panicked at",))),
        )
        print(
            f"[OBS PCR-18b] elapsed_s={elapsed:.2f} "
            f"ab=(reached={ab_reached},new_inf={len(ab_inf)},new_fail={len(ab_fail)},stuck={len(ab_stuck)},refilled={ab_refilled},refill_err={ab_refill_err!r},final={len(ab_kept)}) "
            f"ba=(reached={ba_reached},new_inf={len(ba_inf)},new_fail={len(ba_fail)},stuck={len(ba_stuck)},refilled={ba_refilled},refill_err={ba_refill_err!r},final={len(ba_kept)}) "
            f"panics={panics}"
        )
        assert panics == (0, 0), f"panic detected: {panics}"
        assert ab_reached == 35 and ba_reached == 35
        assert not ab_stuck and not ba_stuck
        assert len(ab_kept) <= MAX_TLC_IN_FLIGHT and len(ba_kept) <= MAX_TLC_IN_FLIGHT
        assert _balances(_assert_channel_healthy(client_a, ch_id, 1, "A")) == (
            l0 - 5 * HOLD_AMOUNT,
            r0 + 5 * HOLD_AMOUNT,
            len(ab_kept) * HOLD_AMOUNT,
            len(ba_kept) * HOLD_AMOUNT,
        )
        assert _balances(_assert_channel_healthy(client_b, ch_id, 1, "B")) == (
            r0 + 5 * HOLD_AMOUNT,
            l0 - 5 * HOLD_AMOUNT,
            len(ba_kept) * HOLD_AMOUNT,
            len(ab_kept) * HOLD_AMOUNT,
        )
