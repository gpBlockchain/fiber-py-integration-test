import os
from pathlib import Path
import subprocess

import pytest

from framework.util import get_project_root

ROOT = Path(get_project_root())


def _fiber_source_dir() -> Path:
    override = os.environ.get("FIBER_SOURCE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return ROOT / "fiber"


def pytest_ignore_collect(collection_path):
    fiber_source = _fiber_source_dir()
    if (
        collection_path.name.startswith("test_hosted_watchtower_")
        and (fiber_source / "Cargo.toml").is_file()
    ):
        sdk_agent = fiber_source / "tests/fiber-lsp-sdk-agent/Cargo.toml"
        sdk_session = fiber_source / "crates/fiber-lsp-sdk/src/session.rs"
        if not sdk_agent.is_file() or not sdk_session.is_file():
            return True
        if "fn confirm_external_funding_onchain" not in sdk_session.read_text():
            return True
    return None


@pytest.fixture(scope="session")
def hosted_wallet_build(tmp_path_factory):
    from fcntl import LOCK_EX, flock

    fiber_source = _fiber_source_dir()
    if not (fiber_source / "Cargo.toml").is_file():
        pytest.fail(
            f"Fiber source is missing at {fiber_source}. "
            "Run make prepare from the repository root or set FIBER_SOURCE_DIR."
        )
    output = tmp_path_factory.mktemp("hosted-watchtower-wallet")
    lock_path = ROOT / "download/fiber/hosted-wallet-build.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        flock(lock, LOCK_EX)
        subprocess.run(
            [
                "sh",
                str(ROOT / "scripts/build_hosted_wallet.sh"),
                str(fiber_source),
                str(output),
            ],
            check=True,
        )
    return output


@pytest.fixture(scope="class")
def hosted_watchtower_wallet(request, hosted_wallet_build):
    request.cls.hosted_wallet_assets = hosted_wallet_build
