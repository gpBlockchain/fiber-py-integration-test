"""Session-level build fixture for the black-box Hosted LSP SDK client driver."""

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
        collection_path.name.startswith("test_")
        and (fiber_source / "Cargo.toml").is_file()
    ):
        sdk_agent = fiber_source / "tests/fiber-lsp-sdk-agent/Cargo.toml"
        if not sdk_agent.is_file():
            return True
    return None


@pytest.fixture(scope="session")
def lsp_sdk_driver_build(tmp_path_factory):
    from fcntl import LOCK_EX, flock

    fiber_source = _fiber_source_dir()
    if not (fiber_source / "Cargo.toml").is_file():
        pytest.fail(
            f"Fiber source is missing at {fiber_source}. "
            "Run make prepare from the repository root or set FIBER_SOURCE_DIR."
        )
    output = tmp_path_factory.mktemp("lsp-sdk-driver")
    lock_path = ROOT / "download/fiber/lsp-sdk-driver-build.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        flock(lock, LOCK_EX)
        subprocess.run(
            [
                "sh",
                str(ROOT / "scripts/build_lsp_sdk_driver.sh"),
                str(fiber_source),
                str(output),
            ],
            check=True,
        )
    return output


@pytest.fixture(scope="session", autouse=True)
def lsp_sdk_driver(lsp_sdk_driver_build):
    from test_cases.fiber.devnet.lsp._lsp_test import _LspTenantMixin

    _LspTenantMixin.lsp_driver_assets = lsp_sdk_driver_build
    return lsp_sdk_driver_build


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
