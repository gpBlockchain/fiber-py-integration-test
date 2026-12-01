"""Build a native devnet fnn and report only the Rust product code it executed."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET

# Native crates linked by fnn. Do not count the integration harness, fnn-cli,
# WASM, external Cargo dependencies, build scripts or test targets.
CRATES = (
    "fiber-bin",
    "fiber-lib",
    "fiber-store",
    "fiber-types",
    "fiber-json-types",
    "fiber-lsp-sdk",
)
NON_PRODUCT = re.compile(
    r"(?:^|[-_.])(?:tests?|testutils?|testkit|mocks?|benches|bench|fixtures?|fuzz|harness)(?:$|[-_.])"
)


def output(args, cwd):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def revision(source):
    if (
        Path(output(["git", "rev-parse", "--show-toplevel"], source)).resolve()
        != source
    ):
        raise ValueError("--source must be the root of the Fiber product repository")
    if output(["git", "status", "--porcelain", "--untracked-files=normal"], source):
        raise ValueError(
            "product checkout is dirty; use a clean checkout of the tested commit"
        )
    return output(["git", "rev-parse", "HEAD"], source)


def sha256(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def build(source, run):
    backend = "rocksdb"
    source = source.resolve(strict=True)
    if run.is_relative_to(source):
        raise ValueError("keep --run outside the product checkout")
    sha = revision(source)
    packages = json.loads(
        output(
            ["cargo", "metadata", "--locked", "--no-deps", "--format-version", "1"],
            source,
        )
    )["packages"]
    features = next((p["features"] for p in packages if p["name"] == "fiber-bin"), None)
    if features is None:
        raise ValueError("fiber-bin is not in this product workspace")
    active, todo = set(), ["default"]
    while todo:
        feature = todo.pop()
        if feature not in active:
            active.add(feature)
            todo.extend(features.get(feature, ()))
    stores = {f.rsplit("/", 1)[-1] for f in active} & {"rocksdb", "sqlite"}
    if stores != {"rocksdb"}:
        raise ValueError(
            "this Fiber revision does not select RocksDB alone in its default release build"
        )
    compiler = output(["rustc", "-vV"], source)
    host = next(
        line.split()[1] for line in compiler.splitlines() if line.startswith("host:")
    )
    llvm = Path(output(["rustc", "--print", "target-libdir"], source)).parent / "bin"
    for tool in ("llvm-profdata", "llvm-cov"):
        if not (llvm / tool).is_file():
            raise ValueError(
                f"missing {llvm / tool}; run rustup component add llvm-tools-preview in {source}"
            )
    run.mkdir(parents=True, exist_ok=False)
    (run / "raw").mkdir()
    target = run / "target"
    cmd = [
        "cargo",
        "build",
        "--release",
        "--locked",
        "--target",
        host,
        "-p",
        "fiber-bin",
        "--bin",
        "fnn",
    ]
    env = dict(
        os.environ, CARGO_TARGET_DIR=str(target), RUSTFLAGS="-C instrument-coverage"
    )
    env.pop("CARGO_ENCODED_RUSTFLAGS", None)
    subprocess.run(cmd, cwd=source, env=env, check=True)
    if revision(source) != sha:
        raise ValueError("product changed during the build")
    binary = run / "fnn"
    shutil.copy2(target / host / "release" / "fnn", binary)
    write_json(
        run / "build.json",
        dict(
            product_commit=sha,
            binary_sha256=sha256(binary),
            backend=backend,
            source=str(source),
            llvm_bin=str(llvm),
            compiler=compiler,
            toolchain=output(["rustup", "show", "active-toolchain"], source).split()[0],
            command=cmd,
            rustflags=env["RUSTFLAGS"],
            profile_overrides={
                k: v for k, v in env.items() if k.startswith("CARGO_PROFILE_RELEASE_")
            },
        ),
    )
    print(f"Built {backend} fnn at {sha}; FIBER_COVERAGE_RUN={run}")


def product_files(source):
    roots = [f"crates/{crate}/src/" for crate in CRATES]
    names = subprocess.check_output(["git", "ls-files", "-z", "--", *roots], cwd=source)
    return [
        source / name
        for raw in names.split(b"\0")
        if raw
        if (name := os.fsdecode(raw)).endswith(".rs")
        and not any(NON_PRODUCT.search(part) for part in Path(name).parts)
    ]


def rocksdb_build(root):
    meta = json.loads((root / "build.json").read_text())
    if meta.get("backend") != "rocksdb":
        raise ValueError("expected a RocksDB fnn build")
    if sha256(root / "fnn") != meta["binary_sha256"]:
        raise ValueError("fnn differs from the measured build")
    return meta


def batch(built, run):
    """Reuse one exact executable for an independent pytest invocation."""
    meta = rocksdb_build(built)
    run.mkdir(parents=True, exist_ok=False)
    (run / "raw").mkdir()
    (run / "fnn").symlink_to((built / "fnn").resolve(strict=True))
    meta["batch_id"] = uuid.uuid4().hex
    write_json(run / "build.json", meta)


def merge_profiles(meta, profiles, destination):
    tool = (
        Path(os.environ.get("FIBER_COVERAGE_LLVM", meta["llvm_bin"])) / "llvm-profdata"
    )
    p = subprocess.run(
        [tool, "merge", "-sparse", "-failure-mode=any", *profiles, "-o", destination],
        capture_output=True,
        text=True,
    )
    if p.returncode or p.stderr.strip():
        raise ValueError(f"llvm-profdata ({p.returncode}): {p.stderr.strip()}")


def export(run, meta, out, profiles):
    recorded = Path(meta["source"])
    source = Path(meta.get("report_source", recorded))
    binary = run / "fnn"
    if (
        revision(source) != meta["product_commit"]
        or sha256(binary) != meta["binary_sha256"]
    ):
        raise ValueError("product checkout or fnn differs from the measured build")

    def llvm(tool, *args, stdout=None):
        p = subprocess.run(
            [
                Path(os.environ.get("FIBER_COVERAGE_LLVM", meta["llvm_bin"])) / tool,
                *args,
            ],
            cwd=source,
            stdout=stdout or subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # LLVM can warn and still return success for a binary/profile mismatch.
        if p.returncode or p.stderr.strip():
            raise ValueError(f"{tool} ({p.returncode}): {p.stderr.strip()}")
        return p.stdout

    merged = out / "suite.profdata"
    merge_profiles(meta, profiles, merged)
    sources = product_files(source)
    if not sources:
        raise ValueError("no tracked native Fiber product sources")
    mapping = [f"-path-equivalence={recorded},{source}"] if recorded != source else []
    args = [binary, f"-instr-profile={merged}", *mapping, "-sources", *sources]
    data = json.loads(llvm("llvm-cov", "export", "-summary-only", *args))
    allowed = set(sources)
    files = {}
    for entry in data["data"][0]["files"]:
        # LLVM may keep the recorded absolute filename in JSON/LCOV even
        # with -path-equivalence. Only strip the verified build root.
        mapped = Path(entry["filename"])
        if mapped.is_relative_to(recorded):
            mapped = mapped.relative_to(recorded)
        path = (source / mapped).resolve()
        if path not in allowed:
            raise ValueError(f"source outside native product scope: {path}")
        files[path.relative_to(source).as_posix()] = entry["summary"]
    for crate in ("fiber-bin", "fiber-lib"):
        if not any(p.startswith(f"crates/{crate}/src/") for p in files):
            raise ValueError(f"missing coverage map for {crate}")
    by_crate = {}
    for path, counts in files.items():
        scope = by_crate.setdefault(Path(path).parts[1], {"covered": 0, "count": 0})
        for k in scope:
            scope[k] += counts["lines"][k]
    hit = sum(s["covered"] for s in by_crate.values())
    total = sum(s["count"] for s in by_crate.values())
    if not hit:
        raise ValueError("no recorded executions of native product lines")
    with (out / "lcov.info").open("w") as stream:
        llvm("llvm-cov", "export", "-format=lcov", *args, stdout=stream)
    llvm(
        "llvm-cov",
        "show",
        "-format=html",
        "-show-instantiations=false",
        f"-output-dir={out / 'html'}",
        *args,
    )
    write_json(out / "files.json", files)
    return dict(covered=hit, count=total, by_crate=by_crate)


def report(run, pytest_exit, compact=None):
    meta = json.loads((run / "build.json").read_text())
    if meta.get("backend") != "rocksdb":
        raise ValueError("expected a RocksDB fnn build")
    out = compact if compact is not None else run / "product-coverage" / "rocksdb"
    out.mkdir(parents=True, exist_ok=False)
    rows, profiles, errors = [], [], []
    for d in sorted((run / "raw").glob("fnn-*")):
        raw = d / "fnn.profraw"
        label = (
            (d / "started-by").read_text().strip()
            if (d / "started-by").is_file()
            else None
        )
        code = (
            (d / "exit-code").read_text().strip()
            if (d / "exit-code").is_file()
            else None
        )
        ok = (
            bool(label)
            and code == "0"
            and raw.is_file()
            and raw.stat().st_size > 0
            and not (d / "fnn.pending").exists()
        )
        rows.append(dict(start=d.name, started_by=label, exit=code, finalized=ok))
        if ok:
            profiles.append(raw)
        else:
            errors.append(f"{d.name}: no finalized profile (node exit {code})")
    cases = []
    try:
        for case in ET.parse(run / "pytest.xml").iter("testcase"):
            state = next(
                (
                    s
                    for s in ("error", "failure", "skipped")
                    if case.find(s) is not None
                ),
                "passed",
            )
            cases.append(
                dict(
                    name=case.get("name"), classname=case.get("classname"), result=state
                )
            )
        if not cases or pytest_exit not in (0, 1):
            errors.append(
                f"pytest did not finish a test selection (exit {pytest_exit})"
            )
        elif (pytest_exit == 1) != any(
            c["result"] in ("failure", "error") for c in cases
        ):
            errors.append("pytest exit disagrees with JUnit results")
        if any(c["result"] == "error" for c in cases):
            errors.append("pytest reported a setup, teardown or collection error")
    except (OSError, ET.ParseError) as e:
        errors.append(f"pytest.xml: {e}")

    excluded = sorted(p.name for p in (run / "excluded").glob("*"))
    outside = (
        not rows
        and not errors
        and (bool(excluded) or all(c["result"] == "skipped" for c in cases))
    )
    lines, valid = None, False
    try:
        if outside:
            pass
        elif not profiles:
            raise ValueError("no finalized fnn profiles")
        elif compact is not None:
            if sha256(run / "fnn") != meta["binary_sha256"]:
                raise ValueError("fnn changed during this pytest invocation")
            merge_profiles(meta, profiles, out / "suite.profdata")
        else:
            lines = export(run, meta, out, profiles)
        valid = bool(profiles)
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        subprocess.CalledProcessError,
    ) as e:
        errors.append(str(e))
    status = (
        "not_measured"
        if outside
        else "unavailable" if not valid else "partial" if errors else "complete"
    )
    write_json(
        out / "summary.json",
        dict(
            backend=meta["backend"],
            product_commit=meta["product_commit"],
            binary_sha256=meta["binary_sha256"],
            status=status,
            profiles=len(profiles),
            selected=len(rows),
            lines=lines,
            pytest_exit=pytest_exit,
            batch_id=meta.get("batch_id") or uuid.uuid4().hex,
            profdata_sha256=(
                sha256(out / "suite.profdata")
                if valid and (out / "suite.profdata").is_file()
                else None
            ),
            cases=cases,
            excluded_nodes=excluded,
            starts=rows,
            errors=errors,
        ),
    )
    md = [
        f"### Native fnn ({meta['backend']}): {status}",
        f"Product `{meta['product_commit']}`; finalized fnn starts: {len(profiles)}/{len(rows)}; "
        f"pytest: {len(cases)} cases, exit {pytest_exit}.",
    ]
    if lines:
        md.append(
            f"Executed native product lines: {lines['covered']}/{lines['count']} "
            f"({lines['covered']/lines['count']:.2%})."
        )
        for crate, values in sorted(lines["by_crate"].items()):
            md.append(f"- {crate}: {values['covered']}/{values['count']}")
    md.extend(f"- {e}" for e in errors)
    (out / "summary.md").write_text("\n".join(md) + "\n")
    if compact is not None and (run / "pytest.xml").is_file():
        shutil.copyfile(run / "pytest.xml", out / "pytest.xml")
    print("\n".join(md))
    return int(status not in ("complete", "not_measured"))


def merge(built, out, inputs, *, missing=(), source=None):
    """Combine indexed LLVM profiles, not per-run percentages or line totals."""
    meta = rocksdb_build(built)
    if source:
        meta["report_source"] = str(source.resolve(strict=True))
    out = out / "product-coverage" / "rocksdb"
    out.mkdir(parents=True, exist_ok=False)
    errors, rows, profiles, seen = list(missing), [], [], set()
    lines, test_failures, selected, finalized = None, 0, 0, 0
    try:
        for folder in inputs:
            summaries = (
                [folder] if folder.is_file() else sorted(folder.rglob("summary.json"))
            )
            if not summaries:
                errors.append(f"missing batch: {folder}")
            for path in summaries:
                d = json.loads(path.read_text())
                if any(
                    meta[k] != d.get(k)
                    for k in ("backend", "product_commit", "binary_sha256")
                ):
                    raise ValueError(
                        f"mixed backend, product revision or fnn binary: {path}"
                    )
                if "batches" in d:
                    raise ValueError(
                        f"select original batches, not a prior union: {path}"
                    )
                key = d.get("batch_id") or sha256(
                    path
                )  # supports earlier single-run artifacts
                if key in seen:
                    raise ValueError(f"duplicate batch: {path}")
                seen.add(key)
                status = d["status"]
                if status not in ("complete", "partial", "unavailable", "not_measured"):
                    raise ValueError(f"invalid batch status: {path}")
                rows.append(
                    dict(
                        batch=key,
                        group=path.parent.parent.name,
                        status=status,
                        profiles=d["profiles"],
                        selected=d["selected"],
                        pytest_exit=d["pytest_exit"],
                        cases=d["cases"],
                        errors=d["errors"],
                        excluded_nodes=d.get("excluded_nodes", []),
                    )
                )
                selected += d["selected"]
                finalized += d["profiles"]
                test_failures += int(d["pytest_exit"] != 0)
                if status == "not_measured" and not (
                    d["selected"] or d["profiles"] or d["errors"]
                ):
                    continue
                if (
                    status != "complete"
                    or d["errors"]
                    or d["profiles"] != d["selected"]
                ):
                    errors.append(
                        f"{path}: {status} ({d['profiles']}/{d['selected']} finalized)"
                    )
                if status == "unavailable":
                    continue
                prof = path.with_name("suite.profdata")
                if not prof.is_file():
                    errors.append(f"missing profile: {prof}")
                    continue
                if d.get("profdata_sha256") and sha256(prof) != d["profdata_sha256"]:
                    raise ValueError(f"corrupt indexed profile: {prof}")
                profiles.append(prof)
        if not profiles:
            raise ValueError("no mergeable RocksDB profiles")
        lines = export(built, meta, out, profiles)
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        subprocess.CalledProcessError,
    ) as e:
        errors.append(str(e))
    status = "unavailable" if lines is None else "partial" if errors else "complete"
    write_json(
        out / "summary.json",
        dict(
            backend="rocksdb",
            product_commit=meta["product_commit"],
            binary_sha256=meta["binary_sha256"],
            status=status,
            profiles=finalized,
            selected=selected,
            lines=lines,
            batches=rows,
            errors=errors,
            failed_test_batches=test_failures,
        ),
    )
    msg = [
        f"### RocksDB union: {status}",
        f"Product `{meta['product_commit']}`; "
        f"{len(profiles)} indexed inputs from {len(rows)} recorded batches, {finalized}/{selected} finalized starts; "
        f"{test_failures} pytest batches returned nonzero.",
    ]
    if lines:
        msg.append(
            f"Unique executed native product lines: {lines['covered']}/{lines['count']} ({lines['covered']/lines['count']:.2%})."
        )
    msg.extend(f"- {e}" for e in errors)
    (out / "summary.md").write_text("\n".join(msg) + "\n")
    print("\n".join(msg))
    return int(status != "complete" or bool(test_failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    b = sub.add_parser("build", help="build into a new run directory")
    b.add_argument("--source", type=Path, required=True)
    b.add_argument(
        "--backend", choices=("rocksdb",), default="rocksdb", help=argparse.SUPPRESS
    )
    part = sub.add_parser(
        "batch", help="create a fresh pytest run from the existing RocksDB binary"
    )
    part.add_argument("--build", type=Path, required=True)
    r = sub.add_parser(
        "report", help="export a completed pytest run; never overwrites an old report"
    )
    r.add_argument("--pytest-exit", type=int, required=True)
    for p in (b, r, part):
        p.add_argument("--run", type=Path, required=True)
    m = sub.add_parser(
        "merge", help="union independent RocksDB batches from the same build"
    )
    m.add_argument("--build", type=Path, required=True)
    m.add_argument("--out", type=Path, required=True)
    m.add_argument(
        "--source",
        type=Path,
        help="clean local product checkout, if relocated from the build machine",
    )
    m.add_argument("--input", action="append", type=Path, default=[])
    m.add_argument("--missing", action="append", default=[], help=argparse.SUPPRESS)
    a = parser.parse_args()
    if a.action == "merge":
        return merge(
            a.build.resolve(),
            a.out.resolve(),
            [p.resolve() for p in a.input],
            missing=a.missing,
            source=a.source,
        )
    run = a.run.resolve()
    if a.action == "build":
        build(a.source, run)
        return 0
    if a.action == "batch":
        batch(a.build.resolve(), run)
        return 0
    return report(run, a.pytest_exit)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
