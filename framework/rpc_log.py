"""Helpers for bounding verbose JSON-RPC DEBUG logs without altering RPC behavior."""

import json
import os
from typing import Any, Optional

RPC_DEBUG_MAX_LEN_ENV = "RPC_DEBUG_MAX_LEN"
DEFAULT_RPC_DEBUG_MAX_LEN = 2000
MAX_TAIL_CHARS = 200


def get_rpc_debug_max_len() -> int:
    """Return the configured character limit for RPC DEBUG logs.

    Reads ``RPC_DEBUG_MAX_LEN`` from the environment:
    - unset, blank, non-integer, or negative -> ``DEFAULT_RPC_DEBUG_MAX_LEN`` (2000)
    - ``0`` -> disable truncation and log the full payload
    - positive integer -> truncate payloads longer than this threshold
    """
    raw = os.environ.get(RPC_DEBUG_MAX_LEN_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_RPC_DEBUG_MAX_LEN
    try:
        value = int(raw.strip())
    except ValueError:
        return DEFAULT_RPC_DEBUG_MAX_LEN
    if value < 0:
        return DEFAULT_RPC_DEBUG_MAX_LEN
    return value


def is_rpc_error_payload(payload: Any) -> bool:
    """Return True when a JSON-RPC payload contains a non-null top-level error."""
    if isinstance(payload, dict):
        return payload.get("error") is not None
    if isinstance(payload, list):
        return any(
            isinstance(item, dict) and item.get("error") is not None for item in payload
        )
    return False


def truncate_rpc_log_text(text: str, max_len: Optional[int] = None) -> str:
    """Truncate overly long text for DEBUG logs while keeping head and tail."""
    limit = get_rpc_debug_max_len() if max_len is None else max_len
    if limit <= 0:
        return text

    total = len(text)
    if total <= limit:
        return text

    # Fit head + marker + tail inside ``limit`` when there is room for readable
    # context; for tiny custom limits, keep ``limit`` payload chars plus marker.
    probe_marker = f"... [truncated {total} chars, total {total} chars] ..."
    if limit > len(probe_marker) + 20:
        keep = limit - len(probe_marker)
    else:
        keep = limit

    tail_len = min(MAX_TAIL_CHARS, keep // 5)
    head_len = keep - tail_len
    omitted = total - head_len - tail_len

    if tail_len > 0:
        marker = f"... [truncated {omitted} chars, total {total} chars] ..."
        return f"{text[:head_len]}{marker}{text[-tail_len:]}"

    marker = f"... [truncated {omitted} chars, total {total} chars]"
    return f"{text[:head_len]}{marker}"


def format_rpc_payload_for_debug(
    payload: Any,
    *,
    indent: Optional[int] = None,
    max_len: Optional[int] = None,
    preserve_error: bool = True,
) -> str:
    """Serialize a JSON-RPC payload for DEBUG logging with optional truncation."""
    serialized = json.dumps(payload, indent=indent)
    if preserve_error and is_rpc_error_payload(payload):
        return serialized
    return truncate_rpc_log_text(serialized, max_len=max_len)
