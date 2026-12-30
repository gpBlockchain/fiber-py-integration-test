"""Unit tests for RPC DEBUG log truncation helpers and RPC client logging."""

import json
import logging
import re
from types import SimpleNamespace

import pytest

import framework.fiber_rpc as fiber_rpc
import framework.fnn_cli as fnn_cli
import framework.rpc as rpc
from framework.rpc_log import (
    DEFAULT_RPC_DEBUG_MAX_LEN,
    RPC_DEBUG_MAX_LEN_ENV,
    format_rpc_payload_for_debug,
    get_rpc_debug_max_len,
    truncate_rpc_log_text,
)


def test_small_and_exact_threshold_text_not_truncated(monkeypatch):
    monkeypatch.delenv(RPC_DEBUG_MAX_LEN_ENV, raising=False)
    small = '{"jsonrpc": "2.0", "result": "0x1", "id": 42}'
    exact = "x" * DEFAULT_RPC_DEBUG_MAX_LEN

    assert truncate_rpc_log_text(small) == small
    assert truncate_rpc_log_text(exact) == exact


def test_large_text_truncated_preserves_head_tail_and_exact_counts(monkeypatch):
    monkeypatch.delenv(RPC_DEBUG_MAX_LEN_ENV, raising=False)
    text = "HEAD_" + ("a" * 10000) + "_TAIL"

    truncated = truncate_rpc_log_text(text)

    assert len(truncated) <= DEFAULT_RPC_DEBUG_MAX_LEN
    assert truncated.startswith("HEAD_")
    assert truncated.endswith("_TAIL")

    match = re.search(
        r"\.\.\. \[truncated (\d+) chars, total (\d+) chars\] \.\.\.", truncated
    )
    assert match is not None
    omitted = int(match.group(1))
    total = int(match.group(2))
    assert total == len(text)
    head, tail = truncated.split(match.group(0), 1)
    assert len(head) + omitted + len(tail) == total
    assert head == text[: len(head)]
    assert tail == text[-len(tail) :]


def test_tiny_max_len_thresholds_keep_head_and_valid_counts():
    text = "0123456789abcdefghijklmnopqrstuvwxyz"

    out_small = truncate_rpc_log_text(text, max_len=20)
    assert out_small.startswith("0123456789abcdef")
    assert out_small.endswith("wxyz")
    assert f"[truncated {len(text) - 20} chars, total {len(text)} chars]" in out_small

    out_tiny = truncate_rpc_log_text(text, max_len=3)
    assert (
        out_tiny == f"012... [truncated {len(text) - 3} chars, total {len(text)} chars]"
    )


def test_env_override_and_zero_disables_truncation(monkeypatch):
    text = "START_" + ("b" * 3000) + "_END"

    monkeypatch.setenv(RPC_DEBUG_MAX_LEN_ENV, "300")
    assert get_rpc_debug_max_len() == 300
    overridden = truncate_rpc_log_text(text)
    assert len(overridden) <= 300
    assert overridden.startswith("START_")
    assert overridden.endswith("_END")
    assert f"total {len(text)} chars]" in overridden

    monkeypatch.setenv(RPC_DEBUG_MAX_LEN_ENV, "0")
    assert get_rpc_debug_max_len() == 0
    assert truncate_rpc_log_text(text) == text


@pytest.mark.parametrize("raw_value", ["", "   ", "abc", "-1", "-500", "12.5"])
def test_invalid_env_falls_back_to_default(monkeypatch, raw_value):
    monkeypatch.setenv(RPC_DEBUG_MAX_LEN_ENV, raw_value)
    assert get_rpc_debug_max_len() == DEFAULT_RPC_DEBUG_MAX_LEN

    text = "c" * (DEFAULT_RPC_DEBUG_MAX_LEN + 500)
    truncated = truncate_rpc_log_text(text)
    assert len(truncated) <= DEFAULT_RPC_DEBUG_MAX_LEN
    assert f"total {len(text)} chars]" in truncated


def test_error_response_payload_not_truncated_but_null_error_is(monkeypatch):
    monkeypatch.setenv(RPC_DEBUG_MAX_LEN_ENV, "200")
    error_payload = {
        "jsonrpc": "2.0",
        "id": 42,
        "error": {
            "code": -32602,
            "message": "TransactionFailedToVerify: " + ("detail " * 100),
        },
    }
    formatted_error = format_rpc_payload_for_debug(error_payload)
    assert formatted_error == json.dumps(error_payload)
    assert "[truncated " not in formatted_error

    ok_payload_with_null_error = {
        "jsonrpc": "2.0",
        "id": 42,
        "error": None,
        "result": {"failed_error": None, "blob": "0x" + ("ab" * 500)},
    }
    formatted_ok = format_rpc_payload_for_debug(ok_payload_with_null_error)
    assert len(formatted_ok) <= 200
    assert "[truncated " in formatted_ok


def test_ckb_rpc_truncates_large_genesis_response_without_altering_result(
    monkeypatch, caplog
):
    monkeypatch.delenv(RPC_DEBUG_MAX_LEN_ENV, raising=False)
    genesis_result = {
        "header": {"number": "0x0", "hash": "0x" + ("11" * 32)},
        "transactions": [
            {
                "hash": "0x" + ("22" * 32),
                "outputs_data": ["0x" + ("ab" * 20000), "0x" + ("cd" * 15000)],
            }
        ],
    }
    raw_response = {"jsonrpc": "2.0", "result": genesis_result, "id": 42}
    sent_bodies = []

    def fake_post(url, data, headers, **kwargs):
        sent_bodies.append(data)
        return SimpleNamespace(json=lambda: raw_response)

    monkeypatch.setattr(rpc.requests, "post", fake_post)

    client = rpc.RPCClient("http://127.0.0.1:8114", try_count=1)
    with caplog.at_level(logging.DEBUG, logger=rpc.LOGGER.name):
        actual = client.get_block_by_number("0x0")

    assert actual == genesis_result
    assert len(sent_bodies) == 1
    assert json.loads(sent_bodies[0])["method"] == "get_block_by_number"

    response_logs = [m for m in caplog.messages if m.startswith("response:\n")]
    assert len(response_logs) == 1
    logged_payload = response_logs[0].split("response:\n", 1)[1]
    full_len = len(json.dumps(raw_response))
    assert full_len > 70000
    assert len(logged_payload) <= DEFAULT_RPC_DEBUG_MAX_LEN
    assert f"total {full_len} chars]" in logged_payload
    assert '"header": {"number": "0x0"' in logged_payload
    assert logged_payload.endswith('"id": 42}')


def test_ckb_rpc_truncates_large_request_and_preserves_error_response(
    monkeypatch, caplog
):
    monkeypatch.setenv(RPC_DEBUG_MAX_LEN_ENV, "300")
    large_tx = {"outputs_data": ["0x" + ("ff" * 2000)]}
    error_message = "Script verification failed: " + ("reason_" * 80)
    error_response = {
        "jsonrpc": "2.0",
        "id": 42,
        "error": {"code": -302, "message": error_message},
    }
    sent_bodies = []

    def fake_post(url, data, headers, **kwargs):
        sent_bodies.append(data)
        return SimpleNamespace(json=lambda: error_response)

    monkeypatch.setattr(rpc.requests, "post", fake_post)

    client = rpc.RPCClient("http://127.0.0.1:8114", try_count=1)
    with caplog.at_level(logging.DEBUG, logger=rpc.LOGGER.name):
        with pytest.raises(Exception, match="Script verification failed:"):
            client.send_transaction(large_tx)

    assert json.loads(sent_bodies[0])["params"][0] == large_tx

    request_logs = [m for m in caplog.messages if m.startswith("request:url:")]
    assert len(request_logs) == 1
    req_payload = request_logs[0].split(",data:\n", 1)[1]
    assert len(req_payload) <= 300
    assert '"method": "send_transaction"' in req_payload
    assert "[truncated " in req_payload

    response_logs = [m for m in caplog.messages if m.startswith("response:\n")]
    assert len(response_logs) == 1
    assert error_message in response_logs[0]
    assert "[truncated " not in response_logs[0]


def test_fiber_rpc_truncates_large_payloads_and_preserves_error(monkeypatch, caplog):
    monkeypatch.setenv(RPC_DEBUG_MAX_LEN_ENV, "400")
    huge_channels = [
        {"channel_outpoint": f"0x{i:064x}", "capacity": "0x619a44600"}
        for i in range(60)
    ]
    large_response = {
        "jsonrpc": "2.0",
        "result": {"channels": huge_channels, "last_cursor": "0xdeadbeef"},
        "id": 42,
    }
    large_param = {"router_hops": [{"target": f"02{i:064x}"} for i in range(40)]}
    sent_bodies = []

    def fake_post(url, data, headers, timeout):
        sent_bodies.append(data)
        return SimpleNamespace(json=lambda: large_response)

    monkeypatch.setattr(fiber_rpc.requests, "post", fake_post)

    client = fiber_rpc.FiberRPCClient("http://127.0.0.1:8227", try_count=1)
    with caplog.at_level(logging.DEBUG, logger=fiber_rpc.LOGGER.name):
        result = client.send_payment_with_router(large_param)

    assert result == large_response["result"]
    assert json.loads(sent_bodies[0])["params"] == [large_param]

    curl_logs = [m for m in caplog.messages if m.startswith("curl --location")]
    assert len(curl_logs) == 1
    assert '"method": "send_payment_with_router"' in curl_logs[0]
    assert "[truncated " in curl_logs[0]

    resp_logs = [m for m in caplog.messages if m.startswith("response:\n")]
    assert len(resp_logs) == 1
    resp_payload = resp_logs[0].split("response:\n", 1)[1]
    assert len(resp_payload) <= 400
    assert "[truncated " in resp_payload
    assert resp_payload.endswith('"id": 42}')

    caplog.clear()
    long_error = "Invalid parameter: " + ("bad_field " * 80)
    error_response = {
        "jsonrpc": "2.0",
        "id": 42,
        "error": {"code": -32602, "message": long_error},
    }
    monkeypatch.setattr(
        fiber_rpc.requests,
        "post",
        lambda *a, **kw: SimpleNamespace(json=lambda: error_response),
    )

    with caplog.at_level(logging.DEBUG, logger=fiber_rpc.LOGGER.name):
        with pytest.raises(Exception, match="Invalid parameter:"):
            client.list_channels({})

    error_resp_logs = [m for m in caplog.messages if m.startswith("response:\n")]
    assert len(error_resp_logs) == 1
    assert long_error in error_resp_logs[0]
    assert "[truncated " not in error_resp_logs[0]


def test_fnn_cli_truncates_success_stdout_and_preserves_failure_logs(
    monkeypatch, caplog
):
    monkeypatch.setenv(RPC_DEBUG_MAX_LEN_ENV, "250")
    huge_output = json.dumps(
        {"channels": [{"channel_id": f"0x{i:064x}"} for i in range(30)]}
    )

    monkeypatch.setattr(
        fnn_cli.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=huge_output, stderr=""),
    )

    cli = fnn_cli.FnnCli("http://127.0.0.1:8227", bin_path="/fake/fnn-cli")
    with caplog.at_level(logging.DEBUG, logger=fnn_cli.LOGGER.name):
        parsed = cli.list_channels()

    assert len(parsed["channels"]) == 30
    stdout_logs = [m for m in caplog.messages if m.startswith("fnn-cli stdout: ")]
    assert len(stdout_logs) == 1
    assert "[truncated " in stdout_logs[0]
    assert len(stdout_logs[0]) < len(huge_output)

    caplog.clear()
    long_stderr = "RPC error: " + ("failure_detail " * 40)
    monkeypatch.setattr(
        fnn_cli.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=1, stdout="", stderr=long_stderr),
    )
    with caplog.at_level(logging.DEBUG, logger=fnn_cli.LOGGER.name):
        with pytest.raises(Exception, match="failure_detail"):
            cli.list_channels()

    stderr_logs = [m for m in caplog.messages if m.startswith("fnn-cli stderr: ")]
    assert len(stderr_logs) == 1
    assert long_stderr in stderr_logs[0]
    assert "[truncated " not in stderr_logs[0]
