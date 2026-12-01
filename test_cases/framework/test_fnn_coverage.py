"""Devnet coverage wiring, without starting services or requiring LLVM in normal pytest."""

import json
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from framework import test_fiber
from framework.test_fiber import Fiber, FiberConfigPath
from scripts import fiber_coverage
from test_cases.conftest import pytest_sessionstart


def start_node(tmp_path, monkeypatch, version, code):
    node = Fiber.init_by_port(version, "0x00", "unused", 12345, 12346)
    node.tmp_path = str(tmp_path)
    child = Mock(pid=123, **{"poll.return_value": None, "wait.return_value": code})
    popen = Mock(return_value=child)
    monkeypatch.setattr(test_fiber.subprocess, "Popen", popen)
    monkeypatch.setattr(test_fiber, "wait_for_port", Mock())
    node.start()
    return node, child, popen.call_args


@pytest.mark.parametrize(
    "version", [FiberConfigPath.CURRENT_DEV, FiberConfigPath.CURRENT_CCH]
)
def test_profile_each_start_and_preserve_deliberate_crash(
    tmp_path, monkeypatch, version
):
    (tmp_path / "raw").mkdir()
    monkeypatch.setenv("FIBER_COVERAGE_RUN", str(tmp_path))
    pending = []
    for force in (False, True):
        node, child, args = start_node(
            tmp_path, monkeypatch, version, -9 if force else 0
        )
        assert args.args[0][0] == str(tmp_path / "fnn")
        profile = Path(args.kwargs["env"]["LLVM_PROFILE_FILE"])
        pending.append(profile)
        profile.write_bytes(b"runtime opened file")
        if force:
            node.force_stop()
            child.kill.assert_called_once()
            child.terminate.assert_not_called()
        else:
            node.stop_after_test()
            child.terminate.assert_called_once()
            child.kill.assert_not_called()
        child.wait.assert_called_once_with(timeout=30)
        assert profile.with_suffix(".profraw").is_file() == (not force)
    assert pending[0].parent != pending[1].parent


@pytest.mark.parametrize(
    "version,enabled",
    [
        (FiberConfigPath.CURRENT_DEV, False),
        (FiberConfigPath.V091_DEV, True),
        (FiberConfigPath.CURRENT_DEV_DEBUG, True),
        (FiberConfigPath.CURRENT_MAINNET, True),
        (FiberConfigPath.CURRENT_TESTNET, True),
    ],
)
def test_normal_binary_and_shutdown_unchanged(tmp_path, monkeypatch, version, enabled):
    monkeypatch.delenv("LLVM_PROFILE_FILE", raising=False)
    if enabled:
        monkeypatch.setenv("FIBER_COVERAGE_RUN", str(tmp_path))
    else:
        monkeypatch.delenv("FIBER_COVERAGE_RUN", raising=False)
    node, _, args = start_node(tmp_path, monkeypatch, version, 0)
    assert (
        args.args[0][0] == f"{test_fiber.get_project_root()}/{version.fiber_bin_path}"
    )
    assert "LLVM_PROFILE_FILE" not in args.kwargs["env"]
    node.force_stop = Mock()
    node.stop_after_test()
    node.force_stop.assert_called_once_with()


def test_partial_report_keeps_failed_test_and_excludes_unowned_profile(
    tmp_path, monkeypatch
):
    (tmp_path / "build.json").write_text(
        json.dumps(
            dict(backend="rocksdb", product_commit="a" * 40, binary_sha256="b" * 64)
        )
    )
    raw = tmp_path / "raw"
    for name in ("fnn-one", "fnn-two"):
        (raw / name).mkdir(parents=True)
        (raw / name / "started-by").write_text("test_example (setup)")
    good = raw / "fnn-one" / "fnn.profraw"
    good.write_bytes(b"finalized")
    good.with_name("exit-code").write_text("0\n")
    (raw / "fnn-two" / "fnn.pending").touch()
    (raw / "stale.profraw").write_bytes(b"not from a supervised node")
    (tmp_path / "pytest.xml").write_text(
        '<testsuite><testcase name="x"><failure/></testcase></testsuite>'
    )
    exporter = Mock(return_value=dict(covered=5, count=9, by_crate={}))
    monkeypatch.setattr(fiber_coverage, "export", exporter)
    assert fiber_coverage.report(tmp_path, 1) == 1
    assert exporter.call_args.args[-1] == [good]
    data = json.loads((tmp_path / "product-coverage/rocksdb/summary.json").read_text())
    assert (data["status"], data["profiles"], data["selected"]) == ("partial", 1, 2)
    assert data["cases"][0]["result"] == "failure" and data["pytest_exit"] == 1
    with pytest.raises(FileExistsError):
        fiber_coverage.report(tmp_path, 1)


def test_no_profiles_is_unavailable_not_zero(tmp_path):
    (tmp_path / "build.json").write_text(
        json.dumps(
            dict(backend="rocksdb", product_commit="a" * 40, binary_sha256="b" * 64)
        )
    )
    assert fiber_coverage.report(tmp_path, 5) == 1
    data = json.loads((tmp_path / "product-coverage/rocksdb/summary.json").read_text())
    assert data["status"] == "unavailable" and data["lines"] is None


def test_retry_requires_a_fresh_run(tmp_path, monkeypatch):
    (tmp_path / "build.json").write_text("{}")
    (tmp_path / "raw").mkdir()
    monkeypatch.setenv("FIBER_COVERAGE_RUN", str(tmp_path))
    pytest_sessionstart(None)
    with pytest.raises(pytest.UsageError, match="already used"):
        pytest_sessionstart(None)


@pytest.fixture
def batch_artifacts(tmp_path):
    built = tmp_path / "build"
    built.mkdir()
    (built / "fnn").write_bytes(b"one immutable executable")
    meta = dict(
        backend="rocksdb",
        binary_sha256=fiber_coverage.sha256(built / "fnn"),
        product_commit="a" * 40,
    )
    (built / "build.json").write_text(json.dumps(meta))
    inputs = []
    for ident in ("invoice", "payment"):
        p = tmp_path / ident
        p.mkdir()
        raw = p / "suite.profdata"
        raw.write_bytes(ident.encode())
        data = dict(
            meta,
            batch_id=ident,
            selected=2,
            profiles=2,
            status="complete",
            errors=[],
            cases=[],
            pytest_exit=0,
            profdata_sha256=fiber_coverage.sha256(raw),
        )
        (p / "summary.json").write_text(json.dumps(data))
        inputs.append(p)
    return built, inputs


def test_merge_missing_group_keeps_valid_data_and_pytest_failure(
    batch_artifacts, tmp_path, monkeypatch
):
    built, parts = batch_artifacts
    first = parts[0] / "summary.json"
    data = json.loads(first.read_text())
    first.write_text(json.dumps(dict(data, pytest_exit=1)))
    exporter = Mock(return_value=dict(covered=9, count=14))
    monkeypatch.setattr(fiber_coverage, "export", exporter)
    out = tmp_path / "result"
    assert fiber_coverage.merge(built, out, parts + [tmp_path / "missing"]) == 1
    summary = json.loads((out / "product-coverage/rocksdb/summary.json").read_text())
    assert (summary["status"], summary["failed_test_batches"], summary["profiles"]) == (
        "partial",
        1,
        4,
    )
    assert exporter.call_args.args[-1] == [p / "suite.profdata" for p in parts]


@pytest.mark.parametrize(
    "mismatch", ["product_commit", "binary_sha256", "backend", "duplicate", "corrupt"]
)
def test_no_percentage_from_mismatched_or_duplicate_batches(
    batch_artifacts, tmp_path, mismatch
):
    built, parts = batch_artifacts
    path = parts[1] / "summary.json"
    data = json.loads(path.read_text())
    if mismatch == "duplicate":
        parts.append(parts[1])
    elif mismatch == "corrupt":
        (parts[1] / "suite.profdata").write_bytes(b"damaged")
    else:
        path.write_text(json.dumps(dict(data, **{mismatch: "different"})))
    out = tmp_path / "result"
    assert fiber_coverage.merge(built, out, parts) == 1
    summary = json.loads((out / "product-coverage/rocksdb/summary.json").read_text())
    assert (
        summary["status"] == "unavailable"
        and summary["lines"] is None
        and summary["errors"]
    )


def test_outside_native_scope_is_not_a_lost_profile(tmp_path):
    (tmp_path / "build.json").write_text(
        json.dumps(
            dict(backend="rocksdb", product_commit="a" * 40, binary_sha256="b" * 64)
        )
    )
    (tmp_path / "excluded").mkdir()
    (tmp_path / "excluded" / "CURRENT_DEV_DEBUG").touch()
    (tmp_path / "pytest.xml").write_text(
        '<testsuite><testcase name="debug"/></testsuite>'
    )
    out = tmp_path / "part"
    assert fiber_coverage.report(tmp_path, 0, compact=out) == 0
    summary = json.loads((out / "summary.json").read_text())
    assert summary["status"] == "not_measured" and summary["lines"] is None


def test_current_migration_confirmation_uses_owned_profile(tmp_path, monkeypatch):
    from framework.helper import fiber_ops

    (tmp_path / "raw").mkdir()
    node = Fiber.init_by_port(
        FiberConfigPath.CURRENT_DEV, "0x00", "unused", 12345, 12346
    )
    node.tmp_path = str(tmp_path)
    proc = Mock(**{"poll.return_value": None, "wait.return_value": 0})
    launch = Mock(return_value=proc)
    monkeypatch.setenv("FIBER_COVERAGE_RUN", str(tmp_path))
    monkeypatch.setattr(test_fiber.subprocess, "Popen", launch)
    sock = MagicMock()
    sock.return_value.__enter__.return_value.connect_ex.return_value = 0
    monkeypatch.setattr(fiber_ops.socket, "socket", sock)
    fiber_ops.start_with_confirm(node)
    assert launch.call_args.args[0][0] == str(tmp_path / "fnn")
    proc.stdin.write.assert_called_once_with(b"y\n")
    pending = Path(launch.call_args.kwargs["env"]["LLVM_PROFILE_FILE"])
    pending.write_bytes(b"runtime output")
    node.stop()
    proc.terminate.assert_called_once()
    assert pending.with_suffix(".profraw").exists()


def test_union_waits_for_every_native_ci_group():
    import yaml

    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/fiber.yml"
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    native = {name for name, job in jobs.items() if job.get("needs") == "prepare"} - {
        "fiber_test_wasm",
        "fiber_test_security_list_payments",
    }
    assert set(jobs["rocksdb_coverage_union"]["needs"]) == native | {"prepare"}
    for name in native:
        steps = [
            s["with"]
            for s in jobs[name]["steps"]
            if s.get("uses") == "./.github/actions/fnn-coverage"
        ]
        assert [s["phase"] for s in steps] == ["enable", "publish"], name
        if "shard" in jobs[name].get("strategy", {}).get("matrix", {}):
            assert steps[1]["suffix"] == "-${{ matrix.shard }}"


def test_full_native_ci_assigns_each_devnet_module_once():
    """A new native directory must go to a worker, not silently lose coverage."""
    import re

    import yaml

    from test_cases.conftest import NATIVE_CI_EXCLUDES

    root = Path(__file__).resolve().parents[2]
    jobs = yaml.safe_load((root / ".github/workflows/fiber.yml").read_text())["jobs"]
    native = set(jobs["rocksdb_coverage_union"]["needs"]) - {"prepare"}
    scopes = []
    for job in native:
        for step in jobs[job]["steps"]:
            if "!inputs.rocksdb_coverage" in step.get("if", ""):
                continue
            # The macOS smoke step reuses a file from the Linux fake-time suite.
            if step.get("if") == "runner.os == 'macOS'":
                continue
            selectors = (
                step.get("run", "")
                + " "
                + step.get("env", {}).get("FIBER_TEST_DEMO", "")
            )
            scopes.extend(
                root / path
                for path in re.findall(r"test_cases/fiber/[\w./-]+", selectors)
            )
    assert all(path.exists() for path in scopes)
    devnet = root / "test_cases/fiber/devnet"
    excluded = {devnet / path for path in NATIVE_CI_EXCLUDES}
    for scope in scopes:
        assert not any(scope.is_relative_to(path) for path in excluded), scope
    for suite in (
        devnet,
        *(devnet.parent / s for s in ("BiscuitAuth", "config", "cch")),
    ):
        for file in suite.rglob("test_*.py"):
            if any(file.is_relative_to(path) for path in excluded):
                continue
            owners = [path for path in scopes if file.is_relative_to(path)]
            assert len(owners) == 1, (file.relative_to(root), owners)
    for name in ("fiber_test_wasm", "fiber_test_security_list_payments"):
        assert "!inputs.rocksdb_coverage" in jobs[name]["if"]
