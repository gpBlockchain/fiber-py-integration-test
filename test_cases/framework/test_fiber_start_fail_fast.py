"""Unit tests ensuring wait_for_port fails fast when the spawned process exits."""

import socket
import subprocess
import sys

import pytest

from framework.test_fiber import wait_for_port


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_wait_for_port_fails_fast_when_process_exits_with_log_tail(tmp_path):
    port = _unused_port()
    log_path = tmp_path / "node.log"
    log_path.write_text("line1\nlisten tentacle: Address already in use\n")

    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(101)"])
    try:
        with pytest.raises(RuntimeError) as exc_info:
            wait_for_port(
                port,
                timeout=30,
                open=True,
                process=proc,
                log_path=str(log_path),
            )
    finally:
        proc.wait(timeout=5)

    message = str(exc_info.value)
    assert "exited with code 101" in message
    assert "Address already in use" in message
