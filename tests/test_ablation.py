"""Offline tests for pre-gate ablation capture and A1/A2 reconstruction."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

import harness

TOOL = Path(__file__).resolve().parents[1] / "tools" / "build_pre_gate_artifacts.py"
TASK = "demo-task"
A1_MESSAGE = "A1 exploration final message"
A2_MESSAGE = "A2 repaired final message"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run(command: str, cwd: str, timeout_sec: int):
    return subprocess.run(
        ["bash", "-c", command],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )


def _write(path: str, payload: bytes, append: bool) -> int:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("ab" if append else "wb") as handle:
        handle.write(payload)
    return target.stat().st_size


class LocalSession:
    """Runs task commands on a local temporary directory like a task container."""

    def __init__(self, workdir: Path, final_message: str = ""):
        self.workdir = str(workdir)
        self.final_message = final_message

    async def exec(self, command: str, timeout_sec: int = 120) -> dict:
        proc = await asyncio.to_thread(_run, command, self.workdir, timeout_sec)
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "output": proc.stdout + proc.stderr,
            "timed_out": False,
        }

    async def write_file(
        self, path: str, data: bytes | str, append: bool = False
    ) -> int:
        payload = data.encode() if isinstance(data, str) else bytes(data)
        return await asyncio.to_thread(_write, path, payload, append)

    async def read_file(self, path: str) -> bytes:
        return await asyncio.to_thread(Path(path).read_bytes)


def write_snapshot(tmp_path: Path, app: Path) -> Path:
    """Creates a pre_gate snapshot matching scripts/ple_dataplane.py layout."""
    snapshots = tmp_path / "snapshots"
    snap = snapshots / "pre_gate"
    files_dir = snap / "files"
    files_dir.mkdir(parents=True)
    a1_report = b"# Report\nA1 exploration bytes\n"
    appendix = b"appendix from exploration\n"
    baseline = b"baseline input untouched by exploration\n"
    (app / "files").mkdir(parents=True)
    (app / "files" / "report.md").write_bytes(a1_report)
    (app / "files" / "appendix.txt").write_bytes(appendix)
    (app / "files" / "baseline.txt").write_bytes(baseline)
    for rel, data in (
        ("files/report.md", a1_report),
        ("files/appendix.txt", appendix),
    ):
        target = files_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest = {
        "version": 1,
        "label": "pre_gate",
        "root": str(app.resolve()),
        "files": {
            "files/report.md": digest(a1_report),
            "files/appendix.txt": digest(appendix),
            "files/baseline.txt": digest(baseline),
        },
        "stored": {
            "files/report.md": digest(a1_report),
            "files/appendix.txt": digest(appendix),
        },
        "deleted": ["files/legacy.txt"],
    }
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return snap


def patch_harness(monkeypatch, tmp_path: Path):
    work = tmp_path / "work"
    monkeypatch.setattr(harness, "WORK_DIR", str(work))
    monkeypatch.setattr(
        harness, "ABLATION_MESSAGE_FILE", str(work / "pre_gate_final_message.txt")
    )
    monkeypatch.setattr(harness, "ABLATION_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setenv("EXPORT_PRE_GATE_FOR_ABLATION", "1")


def make_artifacts(tmp_path: Path, app: Path, *, include_capture: bool = True) -> Path:
    """Simulates a PLE export of the repaired run under an artifacts root."""
    artifacts = tmp_path / "artifacts"
    task = artifacts / TASK
    prefix = app.resolve().as_posix().lstrip("/")
    files = {
        "report.md": b"# Report\nA2 repaired bytes\n",
        "appendix.txt": b"appendix from exploration\n",
        "repair_only.txt": b"repair only payload\n",
    }
    for name, data in files.items():
        target = task / "files" / prefix / "files" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    capture = app / harness.ABLATION_DIRNAME
    if include_capture and capture.is_dir():
        target = task / "files" / prefix / harness.ABLATION_DIRNAME
        target.parent.mkdir(parents=True, exist_ok=True)
        import shutil

        shutil.copytree(capture, target)
    (task / "final_message.md").write_text(A2_MESSAGE, encoding="utf-8")
    (task / "deleted.txt").write_text(
        f"{app.resolve()}/files/legacy.txt\n", encoding="utf-8"
    )
    (artifacts / "manifest.json").write_text(
        '{"submission":"sentinel"}\n', encoding="utf-8"
    )
    return artifacts


def tree_digest(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): digest(path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def run_tool(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def build_fixture(tmp_path: Path, monkeypatch, *, include_capture: bool = True):
    patch_harness(monkeypatch, tmp_path)
    app = tmp_path / "app"
    snap = write_snapshot(tmp_path, app)
    session = LocalSession(app)
    result = asyncio.run(harness.capture_pre_gate_ablation(session, A1_MESSAGE))
    assert result is not None, result
    artifacts = make_artifacts(tmp_path, app, include_capture=include_capture)
    return app, snap, session, artifacts


def test_capture_and_build_reconstructs_exact_a1_and_a2(tmp_path, monkeypatch):
    app, _snap, _session, artifacts = build_fixture(tmp_path, monkeypatch)
    prefix = app.resolve().as_posix().lstrip("/")
    capture = app / harness.ABLATION_DIRNAME
    assert capture.is_dir()
    captured = json.loads((capture / "manifest.json").read_text(encoding="utf-8"))
    assert captured["root"] == str(app.resolve())
    assert set(captured["files"]) == {"files/report.md", "files/appendix.txt"}
    assert captured["deleted"] == ["files/legacy.txt"]
    assert (capture / "pre_gate_final_message.txt").read_bytes() == A1_MESSAGE.encode()
    assert (capture / "deleted.txt").read_text(encoding="utf-8") == (
        f"{app.resolve()}/files/legacy.txt\n"
    )
    before = tree_digest(artifacts)
    result = run_tool(str(artifacts), "--task", TASK)
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["omitted_repair_only"] == [f"/{prefix}/files/repair_only.txt"]
    assert summary["restored_deletions"] == []
    assert tree_digest(artifacts) == before
    assert (artifacts / "manifest.json").read_text(
        encoding="utf-8"
    ) == '{"submission":"sentinel"}\n'
    a1 = tmp_path / "artifacts_a1" / TASK
    a2 = tmp_path / "artifacts_a2" / TASK
    assert (
        (a1 / "files" / prefix / "files" / "report.md")
        .read_bytes()
        .startswith(b"# Report\nA1 exploration bytes")
    )
    assert (a1 / "files" / prefix / "files" / "appendix.txt").read_bytes() == (
        b"appendix from exploration\n"
    )
    assert not (a1 / "files" / prefix / "files" / "repair_only.txt").exists()
    assert (a1 / "final_message.md").read_text(encoding="utf-8") == A1_MESSAGE
    assert (a1 / "deleted.txt").read_text(encoding="utf-8") == (
        f"{app.resolve()}/files/legacy.txt\n"
    )
    assert (
        (a2 / "files" / prefix / "files" / "report.md")
        .read_bytes()
        .startswith(b"# Report\nA2 repaired bytes")
    )
    assert (a2 / "files" / prefix / "files" / "repair_only.txt").read_bytes() == (
        b"repair only payload\n"
    )
    assert (a2 / "final_message.md").read_text(encoding="utf-8") == A2_MESSAGE
    for tree in (a1, a2):
        assert not any(
            harness.ABLATION_DIRNAME in p.as_posix() for p in tree.rglob("*")
        )


def test_retrieve_local_snapshot_builds_without_embedded_capture(tmp_path, monkeypatch):
    app, _snap, session, artifacts = build_fixture(
        tmp_path, monkeypatch, include_capture=False
    )
    local = tmp_path / "retrieved"
    retrieved = asyncio.run(harness.retrieve_pre_gate_ablation(session, local))
    assert retrieved is not None and retrieved["files"] == 2
    assert (local / "pre_gate_final_message.txt").read_bytes() == A1_MESSAGE.encode()
    assert (
        (local / "files" / "files" / "report.md")
        .read_bytes()
        .startswith(b"# Report\nA1 exploration bytes")
    )
    result = run_tool(
        str(artifacts),
        "--task",
        TASK,
        "--snapshot",
        str(local),
        "--a1",
        str(tmp_path / "local_a1"),
        "--a2",
        str(tmp_path / "local_a2"),
    )
    assert result.returncode == 0, result.stderr
    prefix = app.resolve().as_posix().lstrip("/")
    a1 = tmp_path / "local_a1" / TASK
    assert (
        (a1 / "files" / prefix / "files" / "report.md")
        .read_bytes()
        .startswith(b"# Report\nA1 exploration bytes")
    )
    assert not (a1 / "files" / prefix / "files" / "repair_only.txt").exists()


@pytest.mark.parametrize(
    "mutation",
    ["missing", "unsafe-path", "corrupt-file", "corrupt-message", "symlink"],
)
def test_build_rejects_missing_unsafe_or_corrupt_snapshot(
    tmp_path, monkeypatch, mutation
):
    app, _snap, _session, artifacts = build_fixture(tmp_path, monkeypatch)
    prefix = app.resolve().as_posix().lstrip("/")
    capture = artifacts / TASK / "files" / prefix / harness.ABLATION_DIRNAME
    args = [str(artifacts), "--task", TASK]
    if mutation == "missing":
        args += ["--a1", str(tmp_path / "out_a1"), "--a2", str(tmp_path / "out_a2")]
        import shutil

        shutil.rmtree(capture)
    elif mutation == "unsafe-path":
        manifest = json.loads((capture / "manifest.json").read_text(encoding="utf-8"))
        rel = "files/../escape.txt"
        manifest["files"] = {rel: manifest["files"]["files/report.md"]}
        manifest["present"] = manifest["present"] + [rel]
        (capture / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    elif mutation == "corrupt-file":
        (capture / "files" / "files" / "report.md").write_bytes(b"tampered")
    elif mutation == "corrupt-message":
        (capture / "pre_gate_final_message.txt").write_bytes(b"tampered")
    else:
        target = capture / "files" / "files" / "appendix.txt"
        target.unlink()
        target.symlink_to(capture / "files" / "files" / "report.md")
    before = tree_digest(artifacts)
    out_a1 = tmp_path / "reject_a1"
    out_a2 = tmp_path / "reject_a2"
    if mutation != "missing":
        args += ["--a1", str(out_a1), "--a2", str(out_a2)]
    result = run_tool(*args)
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    assert "error:" in result.stderr and "Traceback" not in result.stderr
    assert not result.stdout
    assert not out_a1.exists() and not out_a2.exists()
    assert tree_digest(artifacts) == before


def test_build_rejects_baseline_file_missing_from_delta(tmp_path, monkeypatch):
    app, _snap, _session, artifacts = build_fixture(tmp_path, monkeypatch)
    prefix = app.resolve().as_posix().lstrip("/")
    target = artifacts / TASK / "files" / prefix / "files" / "baseline.txt"
    target.write_bytes(b"repair changed a baseline file\n")
    result = run_tool(str(artifacts), "--task", TASK)
    assert result.returncode == 2
    assert "missing pre-gate bytes" in result.stderr


def test_prepare_query_hook_captures_only_pre_gate_and_retrieves_locally(
    tmp_path, monkeypatch
):
    patch_harness(monkeypatch, tmp_path)
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    local = tmp_path / "local-export"
    monkeypatch.setenv("ABLATION_LOCAL_EXPORT_DIR", str(local))
    app = tmp_path / "app"
    _snap = write_snapshot(tmp_path, app)
    fake = tmp_path / "fake_helper.py"
    fake.write_text(
        "import json, sys; print(json.dumps({'label': sys.argv[2], 'ok': True}))\n",
        encoding="utf-8",
    )
    session = LocalSession(app, final_message=A1_MESSAGE)
    asyncio.run(harness.prepare_query(session, "instruction", "MEMO", digest_seconds=0))
    last_valid = asyncio.run(
        session.exec(f"{sys.executable} {fake} snapshot save last_valid --source {app}")
    )
    assert last_valid["exit_code"] == 0
    capture = app / harness.ABLATION_DIRNAME
    assert not capture.exists()
    saved = asyncio.run(
        session.exec(f"{sys.executable} {fake} snapshot save pre_gate --source {app}")
    )
    assert saved["exit_code"] == 0
    assert (capture / "pre_gate_final_message.txt").read_bytes() == A1_MESSAGE.encode()
    assert local.is_dir()
    assert (local / "pre_gate_final_message.txt").read_bytes() == A1_MESSAGE.encode()
    import shutil

    shutil.rmtree(capture)
    restored = asyncio.run(
        session.exec(
            f"{sys.executable} {fake} snapshot restore pre_gate --source {app}"
        )
    )
    assert restored["exit_code"] == 0
    assert (capture / "pre_gate_final_message.txt").read_bytes() == A1_MESSAGE.encode()


@pytest.mark.parametrize("repair_message", ["repair message", ""])
def test_restore_recapture_keeps_pre_gate_message(
    tmp_path, monkeypatch, repair_message
):
    patch_harness(monkeypatch, tmp_path)
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    app = tmp_path / "app"
    _snap = write_snapshot(tmp_path, app)
    fake = tmp_path / "fake_helper.py"
    fake.write_text(
        "import json, sys; print(json.dumps({'label': sys.argv[2], 'ok': True}))\n",
        encoding="utf-8",
    )
    import serve

    session = LocalSession(app, final_message="")
    asyncio.run(harness.prepare_query(session, "instruction", "MEMO", digest_seconds=0))
    events = serve.Events(session)
    asyncio.run(
        events.on_line(json.dumps({"type": "result", "text": A1_MESSAGE}).encode())
    )
    assert events.answer == A1_MESSAGE
    saved = asyncio.run(
        session.exec(f"{sys.executable} {fake} snapshot save pre_gate --source {app}")
    )
    assert saved["exit_code"] == 0
    capture = app / harness.ABLATION_DIRNAME
    assert (capture / "pre_gate_final_message.txt").read_bytes() == A1_MESSAGE.encode()
    repair_events = serve.Events(session)
    asyncio.run(
        repair_events.on_line(
            json.dumps({"type": "result", "text": repair_message}).encode()
        )
    )
    assert repair_events.answer == repair_message
    import shutil

    shutil.rmtree(capture)
    restored = asyncio.run(
        session.exec(
            f"{sys.executable} {fake} snapshot restore pre_gate --source {app}"
        )
    )
    assert restored["exit_code"] == 0
    assert (capture / "pre_gate_final_message.txt").read_bytes() == A1_MESSAGE.encode()


def test_events_answer_is_recorded_for_pre_gate_capture(tmp_path, monkeypatch):
    patch_harness(monkeypatch, tmp_path)
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    app = tmp_path / "app"
    app.mkdir()
    session = LocalSession(app)
    import serve

    asyncio.run(harness.prepare_query(session, "instruction", "MEMO", digest_seconds=0))
    events = serve.Events(session)
    asyncio.run(events.on_line(b'{"type":"result","text":"exact A1 answer"}'))
    assert events.answer == "exact A1 answer"
    assert session._ple_ablation_message == "exact A1 answer"


def test_capture_disabled_without_environment_flag(tmp_path, monkeypatch):
    work = tmp_path / "work"
    monkeypatch.setattr(harness, "WORK_DIR", str(work))
    monkeypatch.setattr(harness, "ABLATION_MESSAGE_FILE", str(work / "m.txt"))
    monkeypatch.setattr(harness, "ABLATION_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.delenv("EXPORT_PRE_GATE_FOR_ABLATION", raising=False)
    app = tmp_path / "app"
    write_snapshot(tmp_path, app)
    session = LocalSession(app, final_message=A1_MESSAGE)
    asyncio.run(harness.prepare_query(session, "instruction", "MEMO", digest_seconds=0))
    assert asyncio.run(harness.capture_pre_gate_ablation(session, A1_MESSAGE)) is None
    assert session.exec.__name__ == "exec"
    assert not (app / harness.ABLATION_DIRNAME).exists()
