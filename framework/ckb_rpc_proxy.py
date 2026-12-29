"""
A simple HTTP reverse proxy for CKB RPC that can be programmatically
toggled between forwarding and blocking modes.

When blocked, the proxy shuts down its listening socket so that clients
receive "Connection refused" errors — the same class of transient network
error that testnet.ckbapp.dev produced in issue #1189.

Additionally supports ``reject_next(n)`` which accepts TCP connections
but immediately closes them without sending any HTTP response, simulating
the "Connection reset by peer" error from the original issue.

Specific JSON-RPC methods can also be blocked with configurable error
codes/messages, which is useful for simulating permanent CKB RPC failures.
"""

import copy
import http.server
import json
import socket
import struct
import threading
import time
import urllib.request
import logging

logger = logging.getLogger(__name__)


class CkbRpcProxy:
    """HTTP reverse proxy sitting between Fiber nodes and CKB RPC.

    Usage:
        proxy = CkbRpcProxy("http://127.0.0.1:8114")
        proxy.start()           # pick a random free port
        print(proxy.url)        # e.g. "http://127.0.0.1:54321"
        proxy.block()           # stop accepting connections
        proxy.unblock()         # resume forwarding
        proxy.reject_next(3)    # next 3 requests get connection-reset
        proxy.stop()            # tear down
    """

    def __init__(self, target_url: str):
        self.target_url = target_url
        self._server = None
        self._thread = None
        self.port = None
        self.url = None
        self._reject_remaining = 0
        self._method_errors = {}
        self._block_after = None  # block after N forwarded requests
        self._forwarded_count = 0
        self._forwarded_total = 0
        self._notify_method = None
        self._notify_event = threading.Event()
        self._auto_block_method = None
        self._auto_blocked = False
        self._recorded_requests = []
        self._recorded_exchanges = []
        self._calls = []
        self._method_handlers = {}
        self._lock = threading.Lock()
        self._call_cond = threading.Condition(self._lock)

    def request_cursor(self) -> int:
        """Return the current count of recorded forwarded JSON-RPC calls."""
        with self._lock:
            return len(self._recorded_requests)

    def recorded_requests(
        self, *, since: int = 0, method: str | None = None
    ) -> list[dict]:
        """Return deep-copied recorded forwarded JSON-RPC calls from ``since``."""
        with self._lock:
            entries = self._recorded_requests[since:]
            if method is not None:
                entries = [entry for entry in entries if entry["method"] == method]
            return copy.deepcopy(entries)

    def exchange_cursor(self) -> int:
        """Return the current count of recorded forwarded JSON-RPC exchanges."""
        with self._lock:
            return len(self._recorded_exchanges)

    def recorded_exchanges(
        self, *, since: int = 0, method: str | None = None
    ) -> list[dict]:
        """Return deep-copied recorded forwarded JSON-RPC request/response pairs."""
        with self._lock:
            entries = self._recorded_exchanges[since:]
            if method is not None:
                entries = [entry for entry in entries if entry["method"] == method]
            return copy.deepcopy(entries)

    def clear_recorded_requests(self):
        """Clear all recorded forwarded JSON-RPC calls and exchanges."""
        with self._lock:
            self._recorded_requests.clear()
            self._recorded_exchanges.clear()

    def reject_next(self, n: int):
        """Make the next *n* requests get an immediate connection reset.

        The proxy stays listening (port is open), but closes the TCP
        connection without sending any HTTP response.  After *n* requests
        are rejected, normal forwarding resumes automatically.
        """
        with self._lock:
            self._reject_remaining = n
        logger.info("CKB RPC proxy will reject next %d requests", n)

    def block_methods(self, methods):
        """Block specific JSON-RPC methods by name.

        Requests with a matching ``method`` field receive an HTTP 200
        response containing a JSON-RPC error object instead of being
        forwarded. All other RPC methods are forwarded normally.
        """
        with self._lock:
            self._method_errors = {
                method: (-1, "CKB RPC proxy: method blocked") for method in methods
            }
        logger.info("CKB RPC proxy blocking methods: %s", methods)

    def block_method_with_error(
        self, method, code=-1, message="CKB RPC proxy: method blocked"
    ):
        """Block one JSON-RPC method with a specific JSON-RPC error."""
        with self._lock:
            self._method_errors[method] = (code, message)
        logger.info(
            "CKB RPC proxy blocking method '%s' with error %s: %s",
            method,
            code,
            message,
        )

    def unblock_methods(self):
        """Clear method-level blocking; resume forwarding all methods."""
        with self._lock:
            self._method_errors.clear()
        logger.info("CKB RPC proxy unblocked all methods")

    def set_method_handler(self, method: str, handler):
        """Register a parameter-aware handler for a JSON-RPC method.

        ``handler(params)`` is invoked under the proxy lock and may return:
        - ``None`` to forward the request normally to upstream CKB;
        - ``("error", code, message)`` to return a JSON-RPC error object;
        - ``("result", value)`` to return a synthetic JSON-RPC result object.
        """
        with self._lock:
            self._method_handlers[method] = handler
        logger.info("CKB RPC proxy registered handler for method '%s'", method)

    def clear_method_handlers(self):
        """Remove all custom JSON-RPC method handlers."""
        with self._lock:
            self._method_handlers.clear()
        logger.info("CKB RPC proxy cleared custom method handlers")

    def _record_call(self, method: str, params, action: str):
        with self._lock:
            self._calls.append(
                {
                    "method": method,
                    "params": copy.deepcopy(params),
                    "action": action,
                }
            )
            self._call_cond.notify_all()

    def get_calls(self, method: str | None = None, *, predicate=None) -> list[dict]:
        """Return a deep-copied snapshot of recorded JSON-RPC calls."""
        with self._lock:
            calls = list(self._calls)
        if method is not None:
            calls = [call for call in calls if call["method"] == method]
        if predicate is not None:
            calls = [call for call in calls if predicate(call)]
        return copy.deepcopy(calls)

    def clear_calls(self):
        """Clear all recorded JSON-RPC call history."""
        with self._lock:
            self._calls.clear()

    def wait_for_call(self, predicate, timeout: float = 30.0) -> dict | None:
        """Wait until any recorded call satisfies ``predicate(call)``."""
        deadline = time.monotonic() + timeout
        with self._call_cond:
            while True:
                for call in self._calls:
                    if predicate(call):
                        return copy.deepcopy(call)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._call_cond.wait(timeout=remaining)

    def block_after(self, n: int):
        """Allow exactly *n* more requests through, then auto-block.

        After *n* requests have been forwarded, all subsequent requests
        get an immediate connection reset (TCP RST) until ``resume()``
        is called.
        """
        with self._lock:
            self._block_after = n
            self._forwarded_count = 0
        logger.info("CKB RPC proxy will block after %d requests", n)

    def resume(self):
        """Clear block_after state; resume normal forwarding."""
        with self._lock:
            self._block_after = None
        logger.info("CKB RPC proxy resumed normal forwarding")

    def notify_on_method(self, method_name: str):
        """Set up notification: when *method_name* is seen, set event.

        The request is still forwarded normally, but the event is set
        so the test thread can react (e.g. call ``block()``).
        """
        with self._lock:
            self._notify_method = method_name
            self._notify_event.clear()
        logger.info("CKB RPC proxy will notify on method '%s'", method_name)

    def wait_for_method(self, timeout: float = 30) -> bool:
        """Block until the notify method is seen. Returns True if seen."""
        return self._notify_event.wait(timeout=timeout)

    def auto_block_on_method(self, method_name: str):
        """When *method_name* is first seen, immediately close the listening
        socket from within the handler thread.

        This produces "Connection refused" for ALL subsequent TCP connections
        — the same error mode as ``block()``, but triggered deterministically
        without timing dependencies.  The current request gets a TCP RST,
        and ALL later requests fail at the TCP level.

        Call ``unblock()`` to restart the proxy afterwards.
        """
        with self._lock:
            self._auto_block_method = method_name
            self._auto_blocked = False
        logger.info("CKB RPC proxy will auto-block on method '%s'", method_name)

    @property
    def auto_blocked(self) -> bool:
        with self._lock:
            return self._auto_blocked

    def start(self, port: int = 0):
        """Start (or restart) the proxy on *port* (0 = auto-assign)."""
        proxy_ref = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            @staticmethod
            def _send_rst(conn):
                """Send TCP RST (Connection reset by peer) instead of graceful FIN."""
                try:
                    conn.setsockopt(
                        socket.SOL_SOCKET,
                        socket.SO_LINGER,
                        struct.pack("ii", 1, 0),
                    )
                    conn.close()
                except Exception:
                    pass

            @staticmethod
            def _parse_rpc(body):
                """Parse JSON-RPC body, returning (method, id, calls)."""
                try:
                    rpc = json.loads(body)
                except Exception:
                    return "", 0, []
                if isinstance(rpc, dict):
                    method = rpc.get("method", "")
                    req_id = rpc.get("id", 0)
                    return (
                        method,
                        req_id,
                        [{"method": method, "params": rpc.get("params", [])}],
                    )
                if isinstance(rpc, list):
                    calls = [
                        {
                            "method": item.get("method", ""),
                            "params": item.get("params", []),
                        }
                        for item in rpc
                        if isinstance(item, dict)
                    ]
                    if calls:
                        first = next(
                            (item for item in rpc if isinstance(item, dict)), {}
                        )
                        return first.get("method", ""), first.get("id", 0), calls
                return "", 0, []

            @staticmethod
            def _build_exchange_records(body, resp_body):
                """Pair forwarded JSON-RPC requests with upstream responses."""
                try:
                    req_payload = json.loads(body)
                    resp_payload = json.loads(resp_body)
                except Exception:
                    return []
                if isinstance(req_payload, dict):
                    resp_dict = resp_payload if isinstance(resp_payload, dict) else {}
                    return [
                        {
                            "method": req_payload.get("method", ""),
                            "params": req_payload.get("params", []),
                            "result": resp_dict.get("result"),
                            "error": resp_dict.get("error"),
                        }
                    ]
                if isinstance(req_payload, list):
                    req_items = [item for item in req_payload if isinstance(item, dict)]
                    resp_list = (
                        [item for item in resp_payload if isinstance(item, dict)]
                        if isinstance(resp_payload, list)
                        else []
                    )
                    resp_by_id = {
                        item.get("id"): item for item in resp_list if "id" in item
                    }
                    exchanges = []
                    for idx, req_item in enumerate(req_items):
                        resp_item = resp_by_id.get(req_item.get("id"))
                        if resp_item is None and idx < len(resp_list):
                            resp_item = resp_list[idx]
                        if resp_item is None:
                            resp_item = {}
                        exchanges.append(
                            {
                                "method": req_item.get("method", ""),
                                "params": req_item.get("params", []),
                                "result": resp_item.get("result"),
                                "error": resp_item.get("error"),
                            }
                        )
                    return exchanges
                return []

            def do_POST(self):
                # --- Pre-body check: reject_next (no need to read body) ---
                with proxy_ref._lock:
                    if proxy_ref._reject_remaining > 0:
                        proxy_ref._reject_remaining -= 1
                        logger.info(
                            "CKB RPC proxy REJECTING request (%d remaining)",
                            proxy_ref._reject_remaining,
                        )
                        self._send_rst(self.connection)
                        return

                content_length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_length)
                method, req_id, rpc_calls = self._parse_rpc(body)

                # --- auto_block: close listening socket on trigger method ---
                with proxy_ref._lock:
                    if proxy_ref._auto_blocked:
                        self._send_rst(self.connection)
                        return
                    if (
                        proxy_ref._auto_block_method
                        and method == proxy_ref._auto_block_method
                    ):
                        proxy_ref._auto_block_method = None
                        proxy_ref._auto_blocked = True
                        logger.info(
                            "CKB RPC proxy AUTO-BLOCK triggered by '%s' "
                            "— closing listening socket",
                            method,
                        )
                        try:
                            proxy_ref._server.socket.close()
                        except Exception:
                            pass
                        self._send_rst(self.connection)
                        return

                # --- Method errors: return JSON-RPC error for specific methods ---
                first_params = rpc_calls[0]["params"] if rpc_calls else []
                with proxy_ref._lock:
                    method_error = proxy_ref._method_errors.get(method)
                if method_error is not None:
                    code, message = method_error
                    logger.info(
                        "CKB RPC proxy BLOCKING method '%s' with error %s: %s",
                        method,
                        code,
                        message,
                    )
                    proxy_ref._record_call(method, first_params, "method_error")
                    err_body = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": code,
                                "message": message,
                            },
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(err_body)
                    return

                # --- Custom method handlers (parameter-aware errors/results) ---
                handler_decision = None
                with proxy_ref._lock:
                    handler = proxy_ref._method_handlers.get(method)
                    if handler is not None:
                        handler_decision = handler(first_params)
                if handler_decision is not None:
                    kind = handler_decision[0]
                    if kind == "error":
                        _, code, message = handler_decision
                        proxy_ref._record_call(method, first_params, "custom_error")
                        resp_payload = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": code, "message": message},
                        }
                    elif kind == "result":
                        _, result_value = handler_decision
                        proxy_ref._record_call(method, first_params, "custom_result")
                        resp_payload = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": result_value,
                        }
                    else:
                        raise ValueError(f"unsupported handler decision: {kind!r}")
                    resp_bytes = json.dumps(resp_payload).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(resp_bytes)
                    return

                # --- block_after: RST after N forwarded requests ---
                with proxy_ref._lock:
                    if proxy_ref._block_after is not None:
                        if proxy_ref._forwarded_count >= proxy_ref._block_after:
                            logger.info(
                                "CKB RPC proxy BLOCKED request #%d (method=%s, limit=%d)",
                                proxy_ref._forwarded_count + 1,
                                method,
                                proxy_ref._block_after,
                            )
                            self._send_rst(self.connection)
                            return
                        proxy_ref._forwarded_count += 1

                # --- Notify trigger (one-shot) and read-only call recording ---
                with proxy_ref._lock:
                    if proxy_ref._notify_method and method == proxy_ref._notify_method:
                        proxy_ref._notify_method = None
                        proxy_ref._notify_event.set()
                        logger.info("CKB RPC proxy TRIGGER: saw method '%s'", method)
                    proxy_ref._forwarded_total += 1
                    _cnt = proxy_ref._forwarded_total
                    proxy_ref._recorded_requests.extend(rpc_calls)
                    for item in rpc_calls:
                        proxy_ref._calls.append(
                            {
                                "method": item["method"],
                                "params": copy.deepcopy(item["params"]),
                                "action": "forwarded",
                            }
                        )
                    proxy_ref._call_cond.notify_all()

                logger.info("CKB RPC proxy forwarding #%d: %s", _cnt, method or "?")

                # --- Forward to upstream CKB RPC ---
                try:
                    req = urllib.request.Request(
                        proxy_ref.target_url,
                        data=body,
                        headers={"Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        resp_body = resp.read()
                        exchanges = self._build_exchange_records(body, resp_body)
                        if exchanges:
                            with proxy_ref._lock:
                                proxy_ref._recorded_exchanges.extend(exchanges)
                        self.send_response(resp.status)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(resp_body)
                except Exception as e:
                    logger.debug("Proxy forward error: %s", e)
                    self.send_error(502, "Proxy forwarding error")

            def log_message(self, format, *args):
                pass  # suppress per-request logs

        self._server = http.server.HTTPServer(("127.0.0.1", port), _Handler)
        actual_port = self._server.server_address[1]
        self.port = actual_port
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info("CKB RPC proxy started on %s → %s", self.url, self.target_url)

    def block(self):
        """Stop accepting connections — clients will get *Connection refused*."""
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            if self._thread:
                self._thread.join(timeout=5)
            self._server = None
            self._thread = None
            logger.info("CKB RPC proxy BLOCKED (port %s closed)", self.port)

    def unblock(self):
        """Re-open the proxy on the same port."""
        with self._lock:
            self._auto_blocked = False
            self._auto_block_method = None
        if self._server is not None:
            # Server object exists but socket may have been closed by auto_block
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            if self._thread:
                self._thread.join(timeout=5)
            self._server = None
            self._thread = None
        self.start(port=self.port)
        logger.info("CKB RPC proxy UNBLOCKED (port %s re-opened)", self.port)

    def stop(self):
        """Tear everything down."""
        self.block()
        self.port = None
        self.url = None
