"""Unit tests for read-only JSON-RPC call recording in CkbRpcProxy."""

import http.server
import json
import threading
import urllib.request

from framework.ckb_rpc_proxy import CkbRpcProxy


class _EchoCkbHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length))
        if isinstance(payload, list):
            resp = [
                {"jsonrpc": "2.0", "id": item.get("id", 0), "result": {"ok": True}}
                for item in payload
            ]
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": payload.get("id", 0),
                "result": {"ok": True},
            }
        body = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def _post_json(url, payload):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def test_ckb_rpc_proxy_records_forwarded_single_and_batch_calls_with_cursor():
    upstream = http.server.HTTPServer(("127.0.0.1", 0), _EchoCkbHandler)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()
    proxy = CkbRpcProxy(f"http://127.0.0.1:{upstream.server_address[1]}")
    proxy.start()
    try:
        assert proxy.request_cursor() == 0
        _post_json(
            proxy.url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "get_live_cell",
                "params": [{"tx_hash": "0x" + "aa" * 32, "index": "0x0"}, False],
            },
        )
        cursor = proxy.request_cursor()
        assert cursor == 1

        _post_json(
            proxy.url,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "get_live_cell",
                "params": [{"tx_hash": "0x" + "bb" * 32, "index": "0x1"}, True],
            },
        )
        _post_json(
            proxy.url,
            [
                {"jsonrpc": "2.0", "id": 3, "method": "get_tip_header", "params": []},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "send_transaction",
                    "params": [{"version": "0x0"}, "passthrough"],
                },
            ],
        )

        window = proxy.recorded_requests(since=cursor)
        assert [item["method"] for item in window] == [
            "get_live_cell",
            "get_tip_header",
            "send_transaction",
        ]
        live_calls = proxy.recorded_requests(since=cursor, method="get_live_cell")
        assert live_calls == [
            {
                "method": "get_live_cell",
                "params": [{"tx_hash": "0x" + "bb" * 32, "index": "0x1"}, True],
            }
        ]

        # Returned copies must not alias internal proxy state.
        live_calls[0]["params"][0]["index"] = "0x9"
        assert (
            proxy.recorded_requests(since=cursor, method="get_live_cell")[0]["params"][
                0
            ]["index"]
            == "0x1"
        )

        proxy.clear_recorded_requests()
        assert proxy.request_cursor() == 0
        assert proxy.recorded_requests() == []
    finally:
        proxy.stop()
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=5)
