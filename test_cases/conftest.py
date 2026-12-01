import os
from pathlib import Path
import shutil
import uuid

import pytest

# This scope applies only to the full native CI run. Leave ordinary local pytest
# and the dedicated debug, manual and non-native workflows unchanged.
NATIVE_CI_EXCLUDES = (
    "mutil_sig",  # manual session against existing node state
    "open_channel_debug",
    "remove_tlc",
    "security",
    "send_payment/atomic_mpp",  # AMP is out of scope; ordinary MPP stays in CI.
    "send_payment/debug",
    "send_payment/other_tlc",
    "send_payment/test_01.py",  # empty demonstration
    "spike_stress",
    "stable",
    "test_deploy.py",
    "wasm",
    "watch_tower_debug",
    # Dedicated protocol, fault-injection and adversarial fixtures are not
    # normal release-node regression inputs, even when located in a shared suite.
    "ckb/test_ckb_remove_tx.py",
    "compatibility/test_full_hash_bad_preimage.py",
    "compatibility/test_full_hash_empty_snapshot.py",
    "compatibility/test_full_hash_exact_identity.py",
    "compatibility/test_full_hash_mixed_mpp.py",
    "compatibility/test_full_hash_revoked_commitment.py",
    "connect_peer/test_peer_message_policy.py",
    "graph_channels/test_gossip_policy.py",
    "watch_tower/test_pr1528_abort_scan_on_rpc_error.py",
    "watch_tower_wit_tlc/test_fake_commitment_prefix_witness.py",
)

if os.environ.get("FIBER_FULL_NATIVE_CI") == "1":
    collect_ignore = ["fiber/devnet/" + path for path in NATIVE_CI_EXCLUDES]


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # CI / multi-batch mode: each existing pytest invocation gets its own run.
    # Do not collect harness unit tests (some intentionally mock subprocesses).
    built = os.environ.get("FIBER_COVERAGE_BUILD")
    if not built or not any(
        Path(arg.split("::", 1)[0])
        .resolve()
        .is_relative_to(Path(__file__).resolve().parent / "fiber")
        for arg in config.args
    ):
        return
    if os.environ.get("FIBER_COVERAGE_RUN"):
        raise pytest.UsageError(
            "choose either FIBER_COVERAGE_RUN or FIBER_COVERAGE_BUILD"
        )
    from scripts.fiber_coverage import batch

    built = Path(built).resolve(strict=True)
    parts = Path(os.environ.get("FIBER_COVERAGE_PARTS") or built / "parts").resolve()
    name = "batch-" + uuid.uuid4().hex
    run = parts.parent / (parts.name + "-work") / name
    batch(built, run)
    os.environ["FIBER_COVERAGE_RUN"] = str(run)
    xml = config.option.xmlpath
    if not xml:
        config.option.xmlpath = str(run / "pytest.xml")
    config._fnn_batch = (run, parts / name, Path(config.option.xmlpath).resolve())
    config.add_cleanup(lambda: os.environ.pop("FIBER_COVERAGE_RUN", None))


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    yield  # let pytest finish writing JUnit, including setup/teardown errors
    active = getattr(session.config, "_fnn_batch", None)
    if not active:
        return
    from scripts.fiber_coverage import report

    run, destination, xml = active
    if xml != run / "pytest.xml" and xml.is_file():
        shutil.copyfile(xml, run / "pytest.xml")
    report(run, int(exitstatus), compact=destination)
    # Keep the compact report outside the work dir. Discard only this plugin's
    # private temporary files after the batch has been recorded.
    shutil.rmtree(run)


def pytest_sessionstart(session):
    # A report describes one pytest invocation. In particular, never merge
    # yesterday's profiles with a new JUnit XML after a retry.
    run = os.environ.get("FIBER_COVERAGE_RUN")
    if not run:
        return
    root = Path(run)
    if not (root / "build.json").is_file() or not (root / "raw").is_dir():
        raise pytest.UsageError("FIBER_COVERAGE_RUN must point to a coverage build")
    try:
        (root / "pytest.started").touch(exist_ok=False)
    except FileExistsError:
        raise pytest.UsageError(
            "coverage run already used; build a fresh --run"
        ) from None
    if any((root / "raw").iterdir()):
        raise pytest.UsageError("coverage run already contains profiles")


def pytest_addoption(parser):
    parser.addoption(
        "--run-remote",
        action="store_true",
        default=False,
        help="Run tests that require access to remote authenticated Fiber nodes",
    )


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()

    if report.when == "call" and hasattr(item, "_testcase"):
        item._testcase.did_pass = report.passed
