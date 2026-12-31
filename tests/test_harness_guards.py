"""Harness guards: task I/O cap, time budget, and Hermes cancellation cleanup."""

import asyncio
import base64
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import serve
import taskbridge


class RecordingWebSocket:
    """Minimal WebSocket stand-in that records sent protocol frames."""

    def __init__(self):
        self.frames = []

    async def send(self, frame):
        self.frames.append(json.loads(frame))


def test_seven_task_io_calls_share_six_slots_and_controls_bypass():
    async def scenario():
        ws = RecordingWebSocket()
        session = taskbridge.Session(
            ws,
            {"instruction": "work", "limits": {}, "mcp_servers": []},
        )
        serve.throttle_task_io(session)
        calls = [
            ("exec", {"command": "echo 1"}),
            ("read_file", {"path": "/app/a"}),
            ("write_file", {"path": "/app/b", "content_b64": ""}),
            ("http", {"url": "http://task/mcp/", "method": "POST"}),
            ("exec", {"command": "echo 2"}),
            ("read_file", {"path": "/app/c"}),
            ("write_file", {"path": "/app/d", "content_b64": ""}),
        ]
        tasks = [
            asyncio.create_task(session.request(kind, **fields))
            for kind, fields in calls
        ]
        await asyncio.sleep(0.05)
        sent = [f for f in ws.frames if f["type"] in serve.TASK_IO_KINDS]
        assert len(sent) == 6
        assert all(not task.done() for task in tasks)

        await session.usage("model", input_tokens=1)
        await session.log("still running")
        await session.send({"type": "done", "final_message": "ok"})
        assert [f["type"] for f in ws.frames[-3:]] == ["usage", "log", "done"]
        assert len([f for f in ws.frames if f["type"] in serve.TASK_IO_KINDS]) == 6

        peak = len(session._waiting)  # pylint: disable=protected-access
        assert peak == 6
        while any(not task.done() for task in tasks):
            waiting = [
                (rid, future)
                for rid, future in session._waiting.items()  # pylint: disable=protected-access
                if not future.done()
            ]
            assert len(session._waiting) <= 6  # pylint: disable=protected-access
            peak = max(peak, len(session._waiting))  # pylint: disable=protected-access
            if not waiting:
                await asyncio.sleep(0.01)
                continue
            for rid, future in waiting:
                future.set_result({"type": "result", "id": rid})
            await asyncio.sleep(0.01)
        results = await asyncio.gather(*tasks)
        assert len(results) == 7
        assert peak == 6

    asyncio.run(scenario())


class FakeClock:
    """Fake monotonic clock for budget calculations."""

    def __init__(self, now):
        self.now = now

    def monotonic(self):
        return self.now


def test_budget_plan_short_and_long_with_fake_clock(monkeypatch):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.setenv("ENABLE_GATE_REPAIR", "1")

    sample = serve.plan_budget(600)
    assert (sample.stop, sample.digest, sample.gate) == (30, 30, 90)
    assert sample.deadline == 1000.0 + 600 - 30 - 90

    short = serve.plan_budget(120)
    assert (short.stop, short.digest, short.gate) == (15, 6, 18)
    assert short.deadline == 1000.0 + 120 - 15 - 18

    long = serve.plan_budget(7200)
    assert (long.stop, long.digest, long.gate) == (90, 180, 480)
    assert long.deadline == 1000.0 + 7200 - 90 - 480

    monkeypatch.delenv("ENABLE_GATE_REPAIR")
    disabled = serve.plan_budget(600)
    assert (disabled.stop, disabled.digest, disabled.gate) == (30, 30, 0)
    assert disabled.deadline == 1000.0 + 600 - 30


def test_solve_uses_limits_and_monotonic_clock(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.setenv("ENABLE_GATE_REPAIR", "1")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")
    captured = {}

    async def fake_run(argv, session, **kwargs):
        captured["argv"] = argv
        captured["deadline"] = kwargs["deadline"]
        return taskbridge.Finished(0, "", False)

    monkeypatch.setattr(serve, "_run_hermes", fake_run)
    session = SimpleNamespace(
        instruction="work",
        workdir="/app",
        mcp_servers=[],
        limits={"agent_timeout_sec": 600},
        final_message="",
        log=AsyncMock(),
        usage=AsyncMock(),
    )
    asyncio.run(serve.solve(session))
    assert captured["deadline"] == 1000.0 + 600 - 30 - 90
    budget_index = captured["argv"].index("--run-budget")
    assert captured["argv"][budget_index + 1] == str(serve.run_budget(480))


FAKE_HERMES = """#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

if os.environ.get("FAKE_IGNORE_TERM") == "1":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([
    sys.executable,
    "-c",
    "import signal, time\\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
    "time.sleep(60)\\n",
])
Path(os.environ["FAKE_HERMES_PIDS"]).write_text(
    f"{os.getpid()}\\n{child.pid}\\n"
)
print(json.dumps({"type": "text", "text": "partial answer"}), flush=True)
time.sleep(60)
"""


def install_fake_hermes(tmp_path, monkeypatch, *, ignore_term):
    hermes = tmp_path / "hermes"
    hermes.write_text(FAKE_HERMES)
    hermes.chmod(0o700)
    pid_file = tmp_path / "hermes.pids"
    monkeypatch.setattr(serve, "HERMES", str(hermes))
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")
    monkeypatch.setenv("FAKE_HERMES_PIDS", str(pid_file))
    if ignore_term:
        monkeypatch.setenv("FAKE_IGNORE_TERM", "1")
    else:
        monkeypatch.delenv("FAKE_IGNORE_TERM", raising=False)
    return pid_file


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return bool(stat) and not stat.startswith("Z")


def wait_gone(pids, timeout=5.0):
    remaining = set(pids)
    deadline = time.monotonic() + timeout
    while remaining and time.monotonic() < deadline:
        remaining = {pid for pid in remaining if process_alive(pid)}
        if remaining:
            time.sleep(0.05)
    return not remaining


def read_pids(pid_file):
    return [int(line) for line in pid_file.read_text().splitlines() if line]


def test_asyncio_cancel_stops_the_process_group(tmp_path, monkeypatch):
    pid_file = install_fake_hermes(tmp_path, monkeypatch, ignore_term=False)
    session = SimpleNamespace(
        instruction="work",
        workdir="/app",
        mcp_servers=[],
        limits={"agent_timeout_sec": 60},
        final_message="",
        log=AsyncMock(),
        usage=AsyncMock(),
    )

    async def scenario():
        task = asyncio.create_task(serve.solve(session))
        while not pid_file.exists():
            await asyncio.sleep(0.01)
        pids = read_pids(pid_file)
        task.cancel()
        result = await asyncio.wait_for(task, timeout=10)
        return result, pids

    result, pids = asyncio.run(scenario())
    assert result
    assert len(pids) == 2
    assert wait_gone(pids)


class CancellingWebSocket:
    """Fake evaluator socket that sends one cancel frame once Hermes is up."""

    def __init__(self, task_message, pid_file):
        self.task_message = json.dumps(task_message)
        self.pid_file = pid_file
        self.frames = []
        self.cancel_time = None

    async def recv(self):
        return self.task_message

    async def send(self, frame):
        self.frames.append((time.monotonic(), json.loads(frame)))

    def __aiter__(self):
        return self

    async def __anext__(self):
        while not self.pid_file.exists():
            await asyncio.sleep(0.01)
        if self.cancel_time is not None:
            raise StopAsyncIteration
        self.cancel_time = time.monotonic()
        return json.dumps({"type": "cancel", "reason": "timeout"})


def test_taskbridge_cancel_kills_term_ignoring_group_once(tmp_path, monkeypatch):
    pid_file = install_fake_hermes(tmp_path, monkeypatch, ignore_term=True)
    ws = CancellingWebSocket(
        {
            "type": "task",
            "instruction": "work",
            "workdir": "/app",
            "limits": {"agent_timeout_sec": 600},
            "mcp_servers": [],
        },
        pid_file,
    )

    async def scenario():
        await asyncio.wait_for(taskbridge._session(ws, serve.solve), timeout=15)

    asyncio.run(scenario())
    done_frames = [
        (at, frame) for at, frame in ws.frames if frame.get("type") == "done"
    ]
    assert ws.cancel_time is not None
    assert len(done_frames) == 1
    done_at, _ = done_frames[0]
    elapsed = done_at - ws.cancel_time
    assert serve.KILL_GRACE_SEC <= elapsed < 8.0
    pids = read_pids(pid_file)
    assert len(pids) == 2
    assert wait_gone(pids)


DIGEST_FIXTURE = {
    "root": "/app",
    "inventory": [
        {
            "path": "spec.txt",
            "size": 42,
            "sha256": "a" * 64,
            "kind": "other",
            "status": "ok",
        }
    ],
    "rules": [{"source": "spec.txt", "line": 2, "text": "Door width 900 mm"}],
    "tables": [],
    "cad": [],
    "conflicts": [
        {
            "id": "conflict-abc123def456",
            "source": "spec.txt",
            "line": 4,
            "anchor": "spec.txt:4",
            "kind": "superseded",
            "text": "Rev B supersedes Rev A",
        }
    ],
    "warnings": [],
}
DIGEST_STDOUT = json.dumps(DIGEST_FIXTURE, ensure_ascii=False, separators=(",", ":"))

REGISTER_GUIDANCE = (
    "## Evidence register\n"
    "Write /app/register.json before generating deliverables with:\n"
    '- "expected_artifact": relative deliverable path or list of paths under /app;\n'
    '- "verify_tokens": exact strings from the instruction or controlling documents;\n'
    '- "verify_numbers": list of {"val": number, "unit": text, "rel_tol": number};\n'
    '- "conflict_ids": governing conflict IDs from the digest.\n'
    "Then lock it: python3 /tmp/_ple_tools/ple_dataplane.py lock-register "
    "/app/register.json --tools-dir /tmp/_ple_tools --app-root /app\n"
    "Re-run lock-register after editing; a missing register is allowed, but an "
    "invalid or unlocked register is not.\n"
    "\n"
    "## Scratch and lossless spilling\n"
    "Keep scratch work and long command output under /tmp/_ple_work/, outside "
    "/app. Redirect complete output to a file there and print only the bounded "
    "excerpt you need, so nothing is lost and /app holds only inputs and "
    "deliverables."
)

MEMO_GUIDANCE = (
    "Focus on the written deliverable. Keep every figure traceable to the "
    "inputs or verified evidence, cite exact source locations and conflict "
    "IDs, and match the requested audience and format."
)
DESIGN_GUIDANCE = (
    "Focus on the engineering artifact and its calculations. Show governing "
    "values, units, formulas and checks, resolve authority conflicts by "
    "conflict ID, and verify every deliverable opens and calculates cleanly."
)
HYBRID_GUIDANCE = (
    "Deliver both the written response and the engineering artifact. Keep "
    "figures identical across them, resolve authority conflicts by conflict "
    "ID, and verify every deliverable before finishing."
)

GOLDEN_QUERIES = {
    ("MEMO", "ok"): (
        "Write a validation memo summarizing the fire test results.\n"
        "\n"
        "## Task profile: MEMO\n"
        f"{MEMO_GUIDANCE}\n"
        "\n"
        "## Evidence digest\n"
        "Bounded digest output from /app (lossless copy at "
        "/tmp/_ple_work/digest.json; helper and index in /tmp/_ple_tools/):\n"
        f"{DIGEST_STDOUT}\n"
        "\n"
        "## Conflict IDs\n"
        "- conflict-abc123def456\n"
        "\n"
        f"{REGISTER_GUIDANCE}"
    ),
    ("DESIGN", "ok"): (
        "Create an IFC model and a spreadsheet calculation for the foundation "
        "sizing.\n"
        "\n"
        "## Task profile: DESIGN\n"
        f"{DESIGN_GUIDANCE}\n"
        "\n"
        "## Evidence digest\n"
        "Bounded digest output from /app (lossless copy at "
        "/tmp/_ple_work/digest.json; helper and index in /tmp/_ple_tools/):\n"
        f"{DIGEST_STDOUT}\n"
        "\n"
        "## Conflict IDs\n"
        "- conflict-abc123def456\n"
        "\n"
        f"{REGISTER_GUIDANCE}"
    ),
    ("HYBRID", "ok"): (
        "Build a spreadsheet calculation and write a memo explaining the "
        "recommendations.\n"
        "\n"
        "## Task profile: HYBRID\n"
        f"{HYBRID_GUIDANCE}\n"
        "\n"
        "## Evidence digest\n"
        "Bounded digest output from /app (lossless copy at "
        "/tmp/_ple_work/digest.json; helper and index in /tmp/_ple_tools/):\n"
        f"{DIGEST_STDOUT}\n"
        "\n"
        "## Conflict IDs\n"
        "- conflict-abc123def456\n"
        "\n"
        f"{REGISTER_GUIDANCE}"
    ),
    ("MEMO", "disabled"): "Write a validation memo summarizing the fire test results.",
    ("DESIGN", "unavailable"): (
        "Create an IFC model and a spreadsheet calculation for the foundation "
        "sizing.\n"
        "\n"
        "## Task profile: DESIGN\n"
        f"{DESIGN_GUIDANCE}\n"
        "\n"
        "## Evidence digest\n"
        "The evidence digest was unavailable; continue with the original "
        "instruction and inspect the files under /app directly.\n"
        "\n"
        "## Conflict IDs\n"
        "(digest unavailable)\n"
        "\n"
        f"{REGISTER_GUIDANCE}"
    ),
    ("HYBRID", "timeout"): (
        "Build a spreadsheet calculation and write a memo explaining the "
        "recommendations.\n"
        "\n"
        "## Task profile: HYBRID\n"
        f"{HYBRID_GUIDANCE}\n"
        "\n"
        "## Evidence digest\n"
        "The evidence digest timed out within the digest budget; continue "
        "with the original instruction and inspect the files under /app "
        "directly.\n"
        "\n"
        "## Conflict IDs\n"
        "(digest unavailable)\n"
        "\n"
        f"{REGISTER_GUIDANCE}"
    ),
}

PROFILE_INSTRUCTIONS = {
    "MEMO": "Write a validation memo summarizing the fire test results.",
    "DESIGN": (
        "Create an IFC model and a spreadsheet calculation for the foundation sizing."
    ),
    "HYBRID": (
        "Build a spreadsheet calculation and write a memo explaining the "
        "recommendations."
    ),
}


def test_classify_profiles_from_instruction_text_and_document_tie_breaks():
    import harness

    for profile, instruction in PROFILE_INSTRUCTIONS.items():
        assert harness.classify_instruction(instruction) == profile
    # Presence wins over repetition or order.
    assert (
        harness.classify_instruction("memo memo memo letter report model") == "HYBRID"
    )
    assert harness.classify_instruction("design the model; write the memo") == "HYBRID"
    # No cues falls back to the written-response profile.
    assert harness.classify_instruction("") == "MEMO"
    assert harness.classify_instruction("respond to the customer") == "MEMO"


def test_golden_queries_cover_profiles_and_digest_paths():
    import harness

    for (profile, status), expected in GOLDEN_QUERIES.items():
        instruction = PROFILE_INSTRUCTIONS[profile]
        digest = DIGEST_STDOUT if status == "ok" else None
        query = harness.build_query(instruction, profile, digest=digest, status=status)
        assert query == expected
        assert query.startswith(instruction)


class FakeContainerSession:
    """Exec script for deploy and digest calls in the task container."""

    def __init__(self, exec_results, *, instruction="work", task=None):
        self.exec_results = list(exec_results)
        self.commands = []
        self.instruction = instruction
        self.workdir = "/app"
        self.mcp_servers = []
        self.limits = {"agent_timeout_sec": 600}
        self.final_message = ""
        self.task = task or {}
        self.log = AsyncMock()
        self.usage = AsyncMock()

    async def exec(self, command, timeout_sec=120):
        self.commands.append((command, timeout_sec))
        item = self.exec_results.pop(0)
        if callable(item):
            return await item(command, timeout_sec)
        if isinstance(item, BaseException):
            raise item
        return item


def test_prepare_query_deploys_spills_and_runs_digest_within_budget(monkeypatch):
    import harness

    monkeypatch.setenv("ENABLE_DIGEST_REGISTER", "1")
    session = FakeContainerSession(
        [
            {"exit_code": 0, "output": ""},
            {"exit_code": 0, "output": DIGEST_STDOUT + "\n"},
        ],
        instruction=PROFILE_INSTRUCTIONS["DESIGN"],
    )

    query = asyncio.run(
        harness.prepare_query(
            session,
            session.instruction,
            "DESIGN",
            digest_seconds=30,
        )
    )

    assert query == GOLDEN_QUERIES[("DESIGN", "ok")]
    assert len(session.commands) == 2
    deploy_cmd, deploy_timeout = session.commands[0]
    digest_cmd, digest_timeout = session.commands[1]
    assert "base64 -d > /tmp/_ple_tools/ple_dataplane.py" in deploy_cmd
    assert deploy_cmd.startswith("mkdir -p /tmp/_ple_tools /tmp/_ple_work")
    assert 0 < deploy_timeout <= 30
    assert "digest /app --tools-dir /tmp/_ple_tools" in digest_cmd
    assert "| tee /tmp/_ple_work/digest.json" in digest_cmd
    assert 0 < digest_timeout <= 30


def test_prepare_query_degrades_when_tools_are_unavailable(monkeypatch):
    import harness

    monkeypatch.setenv("ENABLE_DIGEST_REGISTER", "1")
    session = FakeContainerSession(
        [taskbridge.TaskError("container unavailable")],
        instruction=PROFILE_INSTRUCTIONS["DESIGN"],
    )

    query = asyncio.run(
        harness.prepare_query(
            session,
            session.instruction,
            "DESIGN",
            digest_seconds=30,
        )
    )

    assert query == GOLDEN_QUERIES[("DESIGN", "unavailable")]
    assert query.startswith(session.instruction)
    assert len(session.commands) == 1


def test_prepare_query_degrades_on_digest_timeout_within_budget(monkeypatch):
    import harness

    monkeypatch.setenv("ENABLE_DIGEST_REGISTER", "1")

    async def hang(command, timeout_sec):
        await asyncio.sleep(60)
        return {"exit_code": 0, "output": ""}

    session = FakeContainerSession(
        [{"exit_code": 0, "output": ""}, hang],
        instruction=PROFILE_INSTRUCTIONS["HYBRID"],
    )
    started = time.monotonic()
    query = asyncio.run(
        harness.prepare_query(
            session,
            session.instruction,
            "HYBRID",
            digest_seconds=0.05,
        )
    )
    elapsed = time.monotonic() - started

    assert query == GOLDEN_QUERIES[("HYBRID", "timeout")]
    assert query.startswith(session.instruction)
    assert elapsed < 1.0
    assert len(session.commands) == 2


def test_prepare_query_bypasses_enrichment_when_digest_disabled(monkeypatch):
    import harness

    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    session = FakeContainerSession(
        [], instruction=PROFILE_INSTRUCTIONS["MEMO"], task={"id": "a"}
    )

    query = asyncio.run(
        harness.prepare_query(
            session,
            session.instruction,
            "MEMO",
            digest_seconds=30,
        )
    )

    assert query == PROFILE_INSTRUCTIONS["MEMO"]
    assert session.commands == []


def test_solve_propagates_classified_profile_query_and_effort(monkeypatch):
    monkeypatch.delenv("TASK_PROFILE", raising=False)
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")
    captured = {}

    async def fake_run(argv, session, **kwargs):
        query_path = argv[argv.index("--query-file") + 1]
        captured["query"] = Path(query_path).read_text(encoding="utf-8")
        captured["config"] = json.loads(
            (Path(kwargs["cwd"]) / "config.yaml").read_text(encoding="utf-8")
        )
        return taskbridge.Finished(0, "", False)

    monkeypatch.setattr(serve, "_run_hermes", fake_run)
    results = []
    for task_id in ("renamed-one", "renamed-two"):
        session = FakeContainerSession(
            [],
            instruction=PROFILE_INSTRUCTIONS["DESIGN"],
            task={"id": task_id, "title": task_id},
        )
        asyncio.run(serve.solve(session))
        results.append((captured["query"], captured["config"]))
    first_query, first_config = results[0]
    second_query, second_config = results[1]
    assert first_query == second_query
    assert first_query == PROFILE_INSTRUCTIONS["DESIGN"]
    assert first_config["agent"]["reasoning_effort"] == "high"
    assert second_config["agent"]["reasoning_effort"] == "high"


def test_solve_with_digest_enabled_appends_evidence_and_high_effort(monkeypatch):
    monkeypatch.delenv("TASK_PROFILE", raising=False)
    monkeypatch.setenv("ENABLE_DIGEST_REGISTER", "1")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")
    captured = {}

    async def fake_run(argv, session, **kwargs):
        query_path = argv[argv.index("--query-file") + 1]
        captured["query"] = Path(query_path).read_text(encoding="utf-8")
        captured["config"] = json.loads(
            (Path(kwargs["cwd"]) / "config.yaml").read_text(encoding="utf-8")
        )
        return taskbridge.Finished(0, "", False)

    monkeypatch.setattr(serve, "_run_hermes", fake_run)
    session = FakeContainerSession(
        [
            {"exit_code": 0, "output": ""},
            {"exit_code": 0, "output": DIGEST_STDOUT + "\n"},
        ],
        instruction=PROFILE_INSTRUCTIONS["HYBRID"],
    )

    asyncio.run(serve.solve(session))

    assert captured["query"] == GOLDEN_QUERIES[("HYBRID", "ok")]
    assert captured["config"]["agent"]["reasoning_effort"] == "high"
    assert len(session.commands) == 2


def test_prepare_query_degrades_when_digest_output_is_missing(monkeypatch):
    import harness

    monkeypatch.setenv("ENABLE_DIGEST_REGISTER", "1")
    session = FakeContainerSession(
        [
            {"exit_code": 0, "output": ""},
            {"exit_code": 0, "output": ""},
        ],
        instruction=PROFILE_INSTRUCTIONS["DESIGN"],
    )

    query = asyncio.run(
        harness.prepare_query(
            session,
            session.instruction,
            "DESIGN",
            digest_seconds=30,
        )
    )

    assert query == GOLDEN_QUERIES[("DESIGN", "unavailable")]
    assert query.startswith(session.instruction)


# --- Issue #16: loop guard, intervention delivery, register reminder and gate ---

ROOT = Path(__file__).resolve().parents[1]


class GuardSession:
    """Fake task session that records exec commands and serves queued results."""

    def __init__(
        self, exec_results=(), instruction="work /app/report.md", workdir="/app"
    ):
        self.instruction = instruction
        self.workdir = workdir
        self.commands = []
        self.exec_results = list(exec_results)
        self.logged = []

    async def exec(self, command, timeout_sec=120):
        self.commands.append((command, timeout_sec))
        item = self.exec_results.pop(0)
        if callable(item):
            return await item(command, timeout_sec)
        return item

    async def log(self, text):
        self.logged.append(text)


def guard_tool_use(key, name, args):
    return {"type": "tool_use", "tool_call_id": key, "name": name, "input": args}


def guard_tool_result(key, name, output, is_error=False):
    return {
        "type": "tool_result",
        "tool_call_id": key,
        "name": name,
        "output": output,
        "is_error": is_error,
    }


def guard_notes(notes_dir):
    return sorted(notes_dir.glob("*.json"))


def guard_note_text(path):
    return json.loads(path.read_text(encoding="utf-8"))["note"]


def test_tool_result_normalization_and_window_hash_ignore_volatile_fields():
    assert (
        serve.normalize_tool_result(
            "pid=42   at\t2026-12-31T12:00:00Z 12.5 ms 1767225600"
        )
        == "pid <pid> at <timestamp> <duration> <epoch>"
    )
    first = (
        "build 2026-12-31T12:00:00.123Z epoch 1767225600 "
        "took 12.5 ms and 0.250s pid 4242\n" + "middle " * 3000 + "\ndone pid=77 3.5s"
    )
    second = (
        "build 2026-01-01T01:02:03+07:00 epoch 1798761600 "
        "took 987.0ms and 3.500s pid=99\n" + "middle " * 3000 + "\ndone pid 1234 0.25 s"
    )
    assert serve.tool_result_digest(first) == serve.tool_result_digest(second)
    assert serve.tool_result_digest(first + "\n   ") == serve.tool_result_digest(first)
    middle = len(first) // 2
    assert serve.tool_result_digest(
        first[:middle] + "X" + first[middle:]
    ) == serve.tool_result_digest(first)
    assert serve.tool_result_digest(
        "different tail " + first
    ) != serve.tool_result_digest(first)


def test_guard_ignores_active_solver_polling_with_fake_clock(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    session = GuardSession()
    notes_dir = tmp_path / "notes"
    guard = serve.LoopGuard(session, notes_dir)

    async def scenario():
        for index in range(20):
            command = "sleep 2; pgrep -f solver || cat /tmp/_ple_work/solver.log"
            output = (
                f"running pid={4242 + index} at 2026-12-31T00:00:{index % 60:02d}Z "
                f"for 0.{100 + index}s"
            )
            await guard.on_event(
                guard_tool_use(f"p{index}", "terminal", {"command": command})
            )
            await guard.on_event(guard_tool_result(f"p{index}", "terminal", output))

    asyncio.run(scenario())
    assert guard_notes(notes_dir) == []
    assert not guard.terminated
    assert not guard.stop_event.is_set()
    assert session.commands == []


def test_eight_repeated_results_queue_one_intervention_then_repeat_terminates(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    session = GuardSession()
    notes_dir = tmp_path / "notes"
    guard = serve.LoopGuard(session, notes_dir)

    async def feed(start, stop):
        for index in range(start, stop):
            output = (
                f"same result pid {100 + index} at 2026-12-31T12:00:{index % 60:02d}Z "
                f"in 0.{500 + index}s"
            )
            await guard.on_event(
                guard_tool_use(f"t{index}", "read_file", {"path": "/app/a"})
            )
            await guard.on_event(guard_tool_result(f"t{index}", "read_file", output))

    async def scenario():
        await feed(0, 7)
        assert guard_notes(notes_dir) == []
        await feed(7, 8)
        notes = guard_notes(notes_dir)
        assert len(notes) == 1
        assert guard_note_text(notes[0]).endswith("[HARNESS INTERVENTION]")
        assert not guard.terminated
        await feed(8, 16)
        assert len(guard_notes(notes_dir)) == 1
        assert guard.terminated
        assert guard.reason == "repeated stagnation"
        assert guard.stop_event.is_set()

    asyncio.run(scenario())


def test_register_reminder_fires_once_after_five_tool_turns_and_allows_writes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.setenv("ENABLE_DIGEST_REGISTER", "1")
    gate_pass = {"ok": True, "exit_code": 0, "output": json.dumps({"pass": True})}
    snap_ok = {
        "ok": True,
        "exit_code": 0,
        "output": json.dumps({"label": "last_valid"}),
    }
    session = GuardSession(
        exec_results=[
            {"ok": True, "exit_code": 1, "output": ""},
            gate_pass,
            snap_ok,
        ],
        instruction="Write /app/report.md",
    )
    notes_dir = tmp_path / "notes"
    guard = serve.LoopGuard(session, notes_dir)

    async def scenario():
        for index in range(5):
            await guard.on_event(
                guard_tool_use(f"r{index}", "read_file", {"path": "/app/a"})
            )
            await guard.on_event(
                guard_tool_result(f"r{index}", "read_file", f"file {index}")
            )
        notes = guard_notes(notes_dir)
        assert len(notes) == 1
        assert "register.json" in guard_note_text(notes[0])
        assert not guard_note_text(notes[0]).endswith("[HARNESS INTERVENTION]")
        assert len(session.commands) == 1
        assert session.commands[0][0].startswith("test -f /app/register.json")
        for index in range(5, 7):
            await guard.on_event(
                guard_tool_use(f"r{index}", "read_file", {"path": "/app/a"})
            )
            await guard.on_event(
                guard_tool_result(f"r{index}", "read_file", f"file {index}")
            )
        await guard.on_event(
            guard_tool_use(
                "w1", "write_file", {"path": "/app/report.md", "content": "x"}
            )
        )
        await guard.on_event(
            guard_tool_result("w1", "write_file", "wrote /app/report.md")
        )
        assert len(guard_notes(notes_dir)) == 1
        assert not guard.terminated
        assert guard.last_valid
        assert len(session.commands) == 3
        assert "file_gate" in session.commands[1][0]
        assert "snapshot save last_valid" in session.commands[2][0]

    asyncio.run(scenario())


def test_register_present_after_five_tool_turns_queues_no_reminder(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.setenv("ENABLE_DIGEST_REGISTER", "1")
    session = GuardSession(exec_results=[{"ok": True, "exit_code": 0, "output": ""}])
    notes_dir = tmp_path / "notes"
    guard = serve.LoopGuard(session, notes_dir)

    async def scenario():
        for index in range(5):
            await guard.on_event(
                guard_tool_use(f"r{index}", "read_file", {"path": "/app/a"})
            )
            await guard.on_event(
                guard_tool_result(f"r{index}", "read_file", f"file {index}")
            )

    asyncio.run(scenario())
    assert guard_notes(notes_dir) == []
    assert len(session.commands) == 1


def test_file_gate_debounced_120s_and_snapshot_saved_only_on_pass(
    tmp_path, monkeypatch
):
    clock = FakeClock(1000.0)
    monkeypatch.setattr(serve, "time", clock)
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    gate_pass = {"ok": True, "exit_code": 0, "output": json.dumps({"pass": True})}
    gate_fail = {"ok": True, "exit_code": 0, "output": json.dumps({"pass": False})}
    snap_ok = {
        "ok": True,
        "exit_code": 0,
        "output": json.dumps({"label": "last_valid"}),
    }
    session = GuardSession(
        exec_results=[gate_pass, snap_ok, gate_fail, gate_pass, snap_ok],
        instruction="Write /app/report.md",
    )
    guard = serve.LoopGuard(session, tmp_path / "notes")

    async def write(index):
        await guard.on_event(
            guard_tool_use(
                f"w{index}", "write_file", {"path": "/app/report.md", "content": "x"}
            )
        )
        await guard.on_event(
            guard_tool_result(f"w{index}", "write_file", f"wrote {index} bytes")
        )

    async def scenario():
        await write(1)
        assert len(session.commands) == 2
        clock.now = 1050.0
        await write(2)
        assert len(session.commands) == 2
        clock.now = 1119.0
        await write(3)
        assert len(session.commands) == 2
        clock.now = 1120.0
        await write(4)
        assert len(session.commands) == 3
        assert guard.last_valid
        clock.now = 1240.0
        await write(5)
        assert len(session.commands) == 5

    asyncio.run(scenario())
    gate_commands = [
        command for command, _timeout in session.commands if "file_gate" in command
    ]
    snapshots = [
        command
        for command, _timeout in session.commands
        if "snapshot save last_valid" in command
    ]
    assert len(gate_commands) == 3
    assert len(snapshots) == 2
    assert "--instruction-file /tmp/_ple_work/instruction.md" in gate_commands[0]
    assert "--source /app --tools-dir /tmp/_ple_tools" in snapshots[0]


def test_guard_restores_last_valid_only_when_a_passing_snapshot_exists(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    missing = GuardSession()
    empty_guard = serve.LoopGuard(missing, tmp_path / "empty")

    async def feed(guard):
        for index in range(16):
            output = f"repeat pid {index} 0.{100 + index}s"
            await guard.on_event(
                guard_tool_use(f"t{index}", "read_file", {"path": "/app/a"})
            )
            await guard.on_event(guard_tool_result(f"t{index}", "read_file", output))

    asyncio.run(feed(empty_guard))
    assert empty_guard.terminated
    assert asyncio.run(empty_guard.restore()) is False
    assert missing.commands == []

    gate_pass = {"ok": True, "exit_code": 0, "output": json.dumps({"pass": True})}
    snap_ok = {
        "ok": True,
        "exit_code": 0,
        "output": json.dumps({"label": "last_valid"}),
    }
    restore_ok = {
        "ok": True,
        "exit_code": 0,
        "output": json.dumps({"label": "last_valid", "verified": True}),
    }
    session = GuardSession(
        exec_results=[gate_pass, snap_ok],
        instruction="Write /app/report.md",
    )
    guard = serve.LoopGuard(session, tmp_path / "restore")

    async def scenario():
        await guard.on_event(
            guard_tool_use(
                "w0", "write_file", {"path": "/app/report.md", "content": "x"}
            )
        )
        await guard.on_event(
            guard_tool_result("w0", "write_file", "wrote /app/report.md")
        )
        assert guard.last_valid
        await feed(guard)
        assert guard.terminated
        session.exec_results.append(restore_ok)
        return await guard.restore()

    assert asyncio.run(scenario()) is True
    restore_command = session.commands[-1][0]
    assert "snapshot restore last_valid --source /app" in restore_command
    assert "--tools-dir /tmp/_ple_tools --snapshots-dir /tmp/_ple_snapshots" in (
        restore_command
    )


TASK_ENV_STUB = """
import importlib.util
import json
import sys
import types

for name in (
    "agent",
    "agent.terminal_env_provider",
    "tools",
    "tools.environments",
    "tools.environments.base",
    "tools.environments.base_output",
):
    sys.modules[name] = types.ModuleType(name)
sys.modules["agent.terminal_env_provider"].TerminalEnvironmentProvider = object
sys.modules["tools.environments.base"].BaseEnvironment = object
sys.modules["tools.environments.base_output"]._ThreadedProcessHandle = object
spec = importlib.util.spec_from_file_location(
    "task_env_under_test", sys.argv[1] + "/task_env/__init__.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(json.dumps({
    "first": module._append_guard_notes("PRIOR BYTES\\nline"),
    "second": module._append_guard_notes("second result"),
}))
"""


def test_task_env_appends_intervention_cross_process_and_preserves_prior_bytes(
    tmp_path,
):
    notes_dir = tmp_path / "notes"
    serve.queue_guard_note(
        notes_dir, "Change approach now.\n" + serve.INTERVENTION_MARKER
    )
    env = {**os.environ, "HARNESS_GUARD_NOTES_DIR": str(notes_dir)}
    completed = subprocess.run(
        [sys.executable, "-c", TASK_ENV_STUB, str(ROOT)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    payload = json.loads(completed.stdout)
    assert payload["first"].startswith("PRIOR BYTES\nline")
    assert payload["first"].endswith("[HARNESS INTERVENTION]")
    assert "Change approach now." in payload["first"]
    assert payload["second"] == "second result"


def test_task_env_run_appends_pending_note_to_next_tool_result(tmp_path, monkeypatch):
    task_env = None
    for name in (
        "agent",
        "agent.terminal_env_provider",
        "tools",
        "tools.environments",
        "tools.environments.base",
        "tools.environments.base_output",
    ):
        module = type(sys)(name)
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules["agent.terminal_env_provider"].TerminalEnvironmentProvider = object
    sys.modules["tools.environments.base"].BaseEnvironment = object
    sys.modules["tools.environments.base_output"]._ThreadedProcessHandle = object
    spec = importlib.util.spec_from_file_location(
        "task_env_under_test", ROOT / "task_env" / "__init__.py"
    )
    task_env = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(task_env)

    class RelayHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            self.rfile.read(length)
            body = json.dumps(
                {"ok": True, "output": "raw output\n", "exit_code": 0}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), RelayHandler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        notes_dir = tmp_path / "notes"
        serve.queue_guard_note(
            notes_dir, "Change approach now.\n" + serve.INTERVENTION_MARKER
        )
        monkeypatch.setenv("TASK_RELAY_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HARNESS_GUARD_NOTES_DIR", str(notes_dir))
        first, first_code = task_env._run("echo raw", None, 5, False)
        second, second_code = task_env._run("echo next", None, 5, False)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert (first_code, second_code) == (0, 0)
    assert first.startswith("raw output\n")
    assert first.endswith("[HARNESS INTERVENTION]")
    assert second == "raw output\n"


FAKE_LOOPING_HERMES = """#!/usr/bin/env python3
import json
import os
import signal
import sys
import time
from pathlib import Path


def stop(signum, frame):
    path = Path(os.environ["FAKE_TERM_FILE"])
    count = int(path.read_text()) if path.exists() else 0
    path.write_text(str(count + 1))
    sys.exit(0)


signal.signal(signal.SIGTERM, stop)
Path(os.environ["FAKE_HERMES_PIDS"]).write_text(str(os.getpid()))
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
for index in range(20):
    print(json.dumps({
        "type": "tool_use",
        "tool_call_id": f"c{index}",
        "name": "read_file",
        "input": {"path": "/app/a"},
    }), flush=True)
    print(json.dumps({
        "type": "tool_result",
        "tool_call_id": f"c{index}",
        "name": "read_file",
        "output": (
            f"same pid {100 + index} at 2026-12-31T00:00:{index:02d}Z "
            f"in 0.{500 + index}s"
        ),
        "is_error": False,
    }), flush=True)
time.sleep(60)
"""


class QuietWebSocket:
    """Fake evaluator socket that stays open while solve runs."""

    def __init__(self, task_message):
        self.task_message = json.dumps(task_message)
        self.frames = []

    async def recv(self):
        return self.task_message

    async def send(self, frame):
        self.frames.append(json.loads(frame))

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(30)
        raise StopAsyncIteration


def test_loop_guard_terminates_hermes_once_and_returns_final_response(
    tmp_path, monkeypatch
):
    hermes = tmp_path / "hermes"
    hermes.write_text(FAKE_LOOPING_HERMES)
    hermes.chmod(0o700)
    term_file = tmp_path / "term.count"
    pid_file = tmp_path / "hermes.pids"
    monkeypatch.setattr(serve, "HERMES", str(hermes))
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")
    monkeypatch.setenv("FAKE_TERM_FILE", str(term_file))
    monkeypatch.setenv("FAKE_HERMES_PIDS", str(pid_file))
    ws = QuietWebSocket(
        {
            "type": "task",
            "instruction": "work",
            "workdir": "/app",
            "limits": {"agent_timeout_sec": 60},
            "mcp_servers": [],
        }
    )

    async def scenario():
        await asyncio.wait_for(taskbridge._session(ws, serve.solve), timeout=20)

    asyncio.run(scenario())
    done_frames = [frame for frame in ws.frames if frame.get("type") == "done"]
    assert len(done_frames) == 1
    assert done_frames[0]["final_message"].strip()
    assert "loop guard" in done_frames[0]["final_message"]
    assert term_file.read_text().strip() == "1"
    assert wait_gone([int(pid_file.read_text())])
    assert [
        frame for frame in ws.frames if frame.get("type") in serve.TASK_IO_KINDS
    ] == []


def test_three_pure_text_model_responses_terminate_and_tool_calls_reset(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    guard = serve.LoopGuard(GuardSession(), tmp_path / "notes")
    outgoing = {"tools": [{"type": "function", "function": {"name": "read_file"}}]}
    plain = json.dumps({"choices": [{"message": {"content": "thinking"}}]}).encode()
    tool_sse = (
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    anthropic_sse = (
        b'data: {"type":"content_block_start","content_block":{"type":"tool_use"}}\n\n'
    )
    anthropic_plain = b'{"content":[{"type":"text","text":"hi"}]}'

    async def scenario():
        assert (
            guard.observe_model_response({}, "openai", plain, "application/json")
            is None
        )
        assert (
            guard.observe_model_response(outgoing, "openai", plain, "application/json")
            is False
        )
        assert (
            guard.observe_model_response(outgoing, "openai", plain, "application/json")
            is False
        )
        assert not guard.terminated
        assert (
            guard.observe_model_response(
                outgoing, "openai", tool_sse, "text/event-stream"
            )
            is True
        )
        for _ in range(2):
            assert (
                guard.observe_model_response(
                    outgoing, "openai", plain, "application/json"
                )
                is False
            )
        assert not guard.terminated
        assert (
            guard.observe_model_response(
                outgoing, "anthropic", anthropic_sse, "text/event-stream"
            )
            is True
        )
        for _ in range(2):
            assert (
                guard.observe_model_response(
                    outgoing, "anthropic", anthropic_plain, "application/json"
                )
                is False
            )
        assert not guard.terminated
        assert (
            guard.observe_model_response(
                outgoing, "anthropic", anthropic_plain, "application/json"
            )
            is False
        )
        await asyncio.sleep(0)
        assert guard.terminated
        assert guard.reason == "three pure-text turns"
        assert guard.stop_event.is_set()

    asyncio.run(scenario())


PURE_TEXT_HERMES = """#!/usr/bin/env python3
import json
import os
import signal
import sys
import time
import urllib.request
from pathlib import Path


def stop(signum, frame):
    path = Path(os.environ["FAKE_TERM_FILE"])
    count = int(path.read_text()) if path.exists() else 0
    path.write_text(str(count + 1))
    sys.exit(0)


signal.signal(signal.SIGTERM, stop)
Path(os.environ["FAKE_HERMES_PIDS"]).write_text(str(os.getpid()))
config = json.loads((Path(os.environ["HERMES_HOME"]) / "config.yaml").read_text())
provider = config["providers"]["task-model"]
key = os.environ["TASK_MODEL_API_KEY"]
url = provider["base_url"] + "/chat/completions"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
payload = json.dumps({
    "model": "gemini-4-neon",
    "messages": [{"role": "user", "content": "go"}],
    "tools": [
        {"type": "function", "function": {"name": "read_file", "parameters": {}}}
    ],
}).encode()
for _ in range(3):
    request = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        },
    )
    with opener.open(request, timeout=5) as response:
        response.read()
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
time.sleep(60)
"""


def test_three_pure_text_responses_terminate_hermes_with_one_done(
    tmp_path, monkeypatch
):
    class TextUpstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            self.rfile.read(length)
            body = json.dumps(
                {"choices": [{"message": {"content": "thinking"}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), TextUpstream)
    thread = threading.Thread(
        target=upstream.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    hermes = tmp_path / "hermes"
    hermes.write_text(PURE_TEXT_HERMES)
    hermes.chmod(0o700)
    term_file = tmp_path / "term.count"
    pid_file = tmp_path / "hermes.pids"
    monkeypatch.setattr(serve, "HERMES", str(hermes))
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{upstream.server_port}/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")
    monkeypatch.setenv("FAKE_TERM_FILE", str(term_file))
    monkeypatch.setenv("FAKE_HERMES_PIDS", str(pid_file))
    ws = QuietWebSocket(
        {
            "type": "task",
            "instruction": "work",
            "workdir": "/app",
            "limits": {"agent_timeout_sec": 60},
            "mcp_servers": [],
        }
    )
    try:

        async def scenario():
            await asyncio.wait_for(taskbridge._session(ws, serve.solve), timeout=20)

        asyncio.run(scenario())
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)
    done_frames = [frame for frame in ws.frames if frame.get("type") == "done"]
    assert len(done_frames) == 1
    assert "three pure-text turns" in done_frames[0]["final_message"]
    assert term_file.read_text().strip() == "1"
    assert wait_gone([int(pid_file.read_text())])


def test_repeated_solver_script_reads_count_as_loop_not_polling(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "time", FakeClock(1000.0))
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    session = GuardSession()
    notes_dir = tmp_path / "notes"
    guard = serve.LoopGuard(session, notes_dir)

    async def scenario():
        for index in range(16):
            await guard.on_event(
                guard_tool_use(
                    f"s{index}", "terminal", {"command": "cat /app/solver.py"}
                )
            )
            await guard.on_event(
                guard_tool_result(
                    f"s{index}",
                    "terminal",
                    f"print('solver') pid {100 + index} 0.{100 + index}s",
                )
            )

    asyncio.run(scenario())
    notes = guard_notes(notes_dir)
    assert len(notes) == 1
    assert guard_note_text(notes[0]).endswith("[HARNESS INTERVENTION]")
    assert guard.terminated
    assert guard.reason == "repeated stagnation"


def test_non_200_model_responses_do_not_count_as_pure_text_turns(tmp_path, monkeypatch):
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")

    class StatusUpstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers["Content-Length"])
            self.rfile.read(length)
            status = self.server.status
            payload = (
                {"error": {"message": "rejected"}}
                if status != 200
                else {"choices": [{"message": {"content": "thinking"}}]}
            )
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), StatusUpstream)
    upstream.status = 401
    thread = threading.Thread(
        target=upstream.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{upstream.server_port}/v1")

    async def scenario():
        guard = serve.LoopGuard(GuardSession(), tmp_path / "notes")
        with serve.ModelRelay(None, "MEMO", guard=guard) as relay:
            payload = json.dumps(
                {
                    "model": "gemini-4-neon",
                    "messages": [{"role": "user", "content": "go"}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {"name": "read_file", "parameters": {}},
                        }
                    ],
                }
            ).encode()
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {relay.token}",
            }

            def send():
                request = urllib.request.Request(
                    relay.url + "/v1/chat/completions",
                    data=payload,
                    headers=headers,
                )
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        return response.status
                except urllib.error.HTTPError as exc:
                    exc.read()
                    return exc.code

            for _ in range(3):
                assert await asyncio.to_thread(send) == 401
            assert not guard.terminated
            upstream.status = 200
            for _ in range(2):
                assert await asyncio.to_thread(send) == 200
            await asyncio.sleep(0)
            assert not guard.terminated
            assert await asyncio.to_thread(send) == 200
            await asyncio.sleep(0)
        return guard

    try:
        guard = asyncio.run(scenario())
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)
    assert guard.terminated
    assert guard.reason == "three pure-text turns"


class RepairSession:
    """Fake task session for deterministic gate repair scenarios."""

    def __init__(self, files=None, *, time_left_value=600):
        self.instruction = "produce report"
        self.workdir = "/app"
        self.mcp_servers = []
        self.limits = {"agent_timeout_sec": 3600}
        self.final_message = ""
        self.files = dict(files or {"report.txt": "original"})
        self.snapshots = {}
        self.commands = []
        self.time_left_value = time_left_value
        self.phase = "before"
        self.before_cover = repair_coverage([1, 2, 2, 1], defects=True)
        self.after_cover = repair_coverage([1, 3, 3, 2], defects=False)
        self.before_gate = repair_gate(True)
        self.after_gate = repair_gate(True)
        self.after_fail = False
        self.restores = 0
        self.last_valid_files = None
        self.last_valid_restores = 0
        self.mcp_calls = []
        self.log = AsyncMock()
        self.usage = AsyncMock()

    def time_left(self):
        return self.time_left_value

    async def request(self, kind, **fields):
        if kind == "http":
            self.mcp_calls.append(fields)
        return {"ok": True}

    async def exec(self, command, timeout_sec=120):
        self.commands.append(command)
        if "snapshot save pre_gate" in command:
            self.snapshots["pre_gate"] = dict(self.files)
            view = {"label": "pre_gate", "files": len(self.files)}
            return {"exit_code": 0, "output": json.dumps(view) + "\n"}
        if "snapshot restore pre_gate" in command:
            self.files = dict(self.snapshots["pre_gate"])
            self.restores += 1
            return {"exit_code": 0, "output": json.dumps({"verified": True}) + "\n"}
        if "snapshot save last_valid" in command:
            return {"exit_code": 0, "output": json.dumps({"label": "last_valid"})}
        if "snapshot restore last_valid" in command:
            if self.last_valid_files is None:
                return {"exit_code": 1, "output": ""}
            self.files = dict(self.last_valid_files)
            self.last_valid_restores += 1
            return {"exit_code": 0, "output": json.dumps({"verified": True})}
        if " file_gate " in command:
            view = self.after_gate if self.phase == "after" else self.before_gate
            if self.after_fail and self.phase == "after":
                return {"exit_code": 2, "output": ""}
            return {"exit_code": 0, "output": json.dumps(view)}
        if " verify_coverage " in command:
            view = self.after_cover if self.phase == "after" else self.before_cover
            if self.after_fail and self.phase == "after":
                return {"exit_code": 2, "output": ""}
            return {"exit_code": 0, "output": json.dumps(view)}
        return {"exit_code": 0, "output": "{}"}


def repair_gate(ok, *, targets=None):
    return {
        "pass": ok,
        "targets": targets
        or [{"path": "report.txt", "status": "ok" if ok else "missing"}],
        "defects": []
        if ok
        else [
            {
                "status": "CONFIRMED_DEFECT",
                "bound": "FILE_GATE",
                "code": "missing_deliverable",
                "target": "report.txt",
                "message": "deliverable missing",
            }
        ],
    }


def repair_coverage(rank, *, defects, code="verify_number"):
    items = (
        [
            {
                "status": "CONFIRMED_DEFECT",
                "bound": "HARD",
                "code": code,
                "target": "report.txt",
                "message": "required value missing",
            }
        ]
        if defects
        else []
    )
    return {
        "status": "CONFIRMED_DEFECT" if defects else "CLEAN",
        "pass": not defects,
        "rank": rank,
        "defects": items,
        "file_gate": repair_gate(not defects),
    }


def install_repair_env(monkeypatch):
    monkeypatch.setenv("ENABLE_GATE_REPAIR", "1")
    monkeypatch.delenv("ENABLE_DIGEST_REGISTER", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")


def install_fake_repair_runs(monkeypatch, session, runs):
    calls = []

    async def fake_run(argv, run_session, **kwargs):
        query = Path(argv[argv.index("--query-file") + 1]).read_text()
        index = len(calls)
        calls.append(query)
        run = runs[index] if index < len(runs) else runs[-1]
        if "phase" in run:
            session.phase = run["phase"]
        if "files" in run:
            session.files = dict(run["files"])
        if "final_message" in run:
            session.final_message = run["final_message"]
        if "result_text" in run:
            await kwargs["on_line"](
                json.dumps({"type": "result", "text": run["result_text"]}).encode()
            )
        if "text" in run:
            await kwargs["on_line"](
                json.dumps({"type": "text", "text": run["text"]}).encode()
            )
        for event in run.get("events", []):
            await kwargs["on_line"](json.dumps(event).encode())
        if "call" in run:
            await run["call"]()
        if run.get("cancel"):
            raise taskbridge.Cancelled()
        return taskbridge.Finished(run.get("code", 0), "", False)

    monkeypatch.setattr(serve, "_run_hermes", fake_run)
    return calls


def test_repair_budget_thresholds_are_inclusive(monkeypatch):
    assert serve.repair_budget_ok(120, 5_000_000)
    assert not serve.repair_budget_ok(119.999, 5_000_000)
    assert not serve.repair_budget_ok(120, 4_999_999)
    assert not serve.repair_budget_ok(True, 5_000_000)
    monkeypatch.setenv("ENABLE_GATE_REPAIR", "1")
    ledger = serve.TokenLedger()
    session = SimpleNamespace(time_left=lambda: 120)
    assert serve.repair_allowed(session, ledger, 3600, time.monotonic())
    session = SimpleNamespace(time_left=lambda: 119.999)
    assert not serve.repair_allowed(session, ledger, 3600, time.monotonic())
    ledger.spent = serve.HARD_TOKEN_CAP - 5_000_000
    session = SimpleNamespace(time_left=lambda: 120)
    assert serve.repair_allowed(session, ledger, 3600, time.monotonic())
    ledger.spent += 1
    assert not serve.repair_allowed(session, ledger, 3600, time.monotonic())
    monkeypatch.delenv("ENABLE_GATE_REPAIR")
    ledger.spent = 0
    assert not serve.repair_allowed(session, ledger, 3600, time.monotonic())


def test_repair_invocation_counts_at_and_below_both_thresholds(monkeypatch):
    install_repair_env(monkeypatch)

    def run_case(time_left, spent):
        class ChargedLedger(serve.TokenLedger):
            def __init__(self, session=None):
                super().__init__(session)
                self.spent = spent

        monkeypatch.setattr(serve, "TokenLedger", ChargedLedger)
        session = RepairSession(time_left_value=time_left)
        calls = install_fake_repair_runs(
            monkeypatch,
            session,
            [
                {"result_text": "original", "phase": "before"},
                {
                    "phase": "after",
                    "files": {"report.txt": "repaired"},
                    "result_text": "repaired",
                },
            ],
        )
        asyncio.run(serve.solve(session))
        return len(calls), sum("pre_gate" in c for c in session.commands)

    assert run_case(120, 0) == (2, 1)
    assert run_case(119.999, 0) == (1, 0)
    assert run_case(600, serve.HARD_TOKEN_CAP - 5_000_000) == (2, 1)
    assert run_case(600, serve.HARD_TOKEN_CAP - 4_999_999) == (1, 0)


def test_repair_keeps_equal_or_better_rank_and_matching_message(monkeypatch):
    install_repair_env(monkeypatch)
    for after_rank, after_defects in (([1, 3, 3, 2], False), ([1, 2, 2, 1], False)):
        session = RepairSession()
        session.after_cover = repair_coverage(after_rank, defects=after_defects)
        session.after_gate = repair_gate(not after_defects)
        calls = install_fake_repair_runs(
            monkeypatch,
            session,
            [
                {"phase": "before", "result_text": "original answer"},
                {
                    "phase": "after",
                    "files": {"report.txt": "repaired"},
                    "text": "repaired answer",
                    "result_text": "repaired answer",
                },
            ],
        )
        result = json.loads(asyncio.run(serve.solve(session)))
        assert result["status"] == "success"
        assert result["answer"] == "repaired answer"
        assert result["deliverables"] == ["report.txt"]
        assert result["repair"]["attempted"] is True
        assert result["repair"]["accepted"] is True
        assert result["repair"]["rolled_back"] is False
        assert result["repair"]["rank_before"] == [1, 2, 2, 1]
        assert result["repair"]["rank_after"] == after_rank
        assert session.files == {"report.txt": "repaired"}
        assert session.final_message == "repaired answer"
        assert session.restores == 0
        assert len(calls) == 2
        assert calls[0] in calls[1]
        assert "Focused gate repair" in calls[1]
        assert "verify_number" in calls[1]


def test_repair_restores_bytes_and_original_message_on_rank_regression(monkeypatch):
    install_repair_env(monkeypatch)
    session = RepairSession({"report.txt": "original"})
    session.before_cover = repair_coverage([1, 2, 2, 1], defects=True)
    session.after_cover = repair_coverage([1, 1, 3, 2], defects=True)
    install_fake_repair_runs(
        monkeypatch,
        session,
        [
            {
                "phase": "before",
                "text": "original answer",
                "result_text": "original answer",
            },
            {
                "phase": "after",
                "files": {"report.txt": "repaired"},
                "text": "repaired answer",
                "result_text": "repaired answer",
            },
        ],
    )
    result = json.loads(asyncio.run(serve.solve(session)))
    assert result["answer"] == "original answer"
    assert result["repair"]["accepted"] is False
    assert result["repair"]["rolled_back"] is True
    assert result["repair"]["reason"] == "rank regression"
    assert result["repair"]["rank_after"] == [1, 1, 3, 2]
    assert session.files == {"report.txt": "original"}
    assert session.final_message == "original answer"
    assert session.restores == 1
    assert any("snapshot restore pre_gate" in c for c in session.commands)


def test_repair_restores_on_failed_verification_and_never_repairs_twice(monkeypatch):
    install_repair_env(monkeypatch)
    session = RepairSession({"report.txt": "original"})
    session.after_fail = True
    calls = install_fake_repair_runs(
        monkeypatch,
        session,
        [
            {
                "phase": "before",
                "text": "original answer",
                "result_text": "original answer",
            },
            {
                "phase": "after",
                "files": {"report.txt": "repaired", "extra.txt": "orphan"},
                "text": "repaired answer",
                "result_text": "repaired answer",
            },
        ],
    )
    result = json.loads(asyncio.run(serve.solve(session)))
    assert len(calls) == 2
    assert result["repair"]["accepted"] is False
    assert result["repair"]["rolled_back"] is True
    assert result["repair"]["reason"] == "failed verification"
    assert result["answer"] == "original answer"
    assert session.files == {"report.txt": "original"}
    assert session.final_message == "original answer"
    assert session.restores == 1
    assert sum("verify_coverage" in c for c in session.commands) == 2


def test_repair_structured_final_message_for_loop_token_brake_and_cancel(monkeypatch):
    install_repair_env(monkeypatch)
    loop_session = RepairSession()
    loop_session.before_cover = repair_coverage([1, 2, 2, 1], defects=False)
    loop_session.before_gate = repair_gate(True)
    repeated = []
    for index in range(16):
        repeated += [
            {
                "type": "tool_use",
                "tool_call_id": f"t{index}",
                "name": "read_file",
                "input": {"path": "/app/a"},
            },
            {
                "type": "tool_result",
                "tool_call_id": f"t{index}",
                "name": "read_file",
                "output": "same output",
            },
        ]
    install_fake_repair_runs(
        monkeypatch, loop_session, [{"phase": "before", "events": repeated}]
    )
    loop_result = json.loads(asyncio.run(serve.solve(loop_session)))
    assert loop_result["status"] == "loop"
    assert loop_result["reason"] == "repeated stagnation"
    assert "loop guard" in loop_result["answer"]

    class BrakedLedger(serve.TokenLedger):
        def __init__(self, session=None):
            super().__init__(session)
            self.brake = "hard"

    monkeypatch.setattr(serve, "TokenLedger", BrakedLedger)
    brake_session = RepairSession()
    brake_session.before_cover = repair_coverage([1, 2, 2, 1], defects=False)
    brake_session.before_gate = repair_gate(True)
    install_fake_repair_runs(
        monkeypatch, brake_session, [{"phase": "before", "result_text": "partial"}]
    )
    brake_result = json.loads(asyncio.run(serve.solve(brake_session)))
    assert brake_result["status"] == "token_brake"
    assert brake_result["reason"] == "hard token cap reached"
    assert brake_result["answer"] == "partial"

    cancel_session = RepairSession()
    install_fake_repair_runs(
        monkeypatch, cancel_session, [{"phase": "before", "cancel": True}]
    )
    cancel_result = json.loads(asyncio.run(serve.solve(cancel_session)))
    assert cancel_result["status"] == "cancelled"
    assert cancel_result["reason"] == "cancelled"
    assert cancel_result["answer"] == "hermes stopped before its time budget."


def test_mcp_mutation_guard_denies_duplicates_and_unconfirmed_repair(monkeypatch):
    session = SimpleNamespace()

    async def request(kind, **fields):
        session.calls.append((kind, fields))
        return {"ok": True}

    session.calls = []
    session.request = request
    guard = serve.MCPMutationGuard(session)
    guard.install()

    def rpc(method, params=None):
        payload = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            payload["params"] = params
        return base64.b64encode(json.dumps(payload).encode()).decode()

    async def scenario():
        fields = {"url": "http://task/mcp/srv/", "method": "POST"}
        assert (await session.request("http", **fields, body_b64=rpc("tools/list")))[
            "ok"
        ]
        assert (await session.request("http", **fields, body_b64=rpc("tools/list")))[
            "ok"
        ]
        read = rpc("tools/call", {"name": "get_status", "arguments": {}})
        assert (await session.request("http", **fields, body_b64=read))["ok"]
        assert (await session.request("http", **fields, body_b64=read))["ok"]
        send = rpc("tools/call", {"name": "send_email", "arguments": {"to": "a"}})
        assert (await session.request("http", **fields, body_b64=send))["ok"]
        denied = await session.request("http", **fields, body_b64=send)
        assert denied["ok"] is False
        assert "duplicate" in denied["error"]
        other = rpc("tools/call", {"name": "send_email", "arguments": {"to": "b"}})
        guard.phase = "repair"
        denied = await session.request("http", **fields, body_b64=other)
        assert denied["ok"] is False
        assert "outstanding" in denied["error"]
        guard.outstanding = True
        assert (await session.request("http", **fields, body_b64=other))["ok"]
        denied = await session.request("http", **fields, body_b64=other)
        assert denied["ok"] is False
        assert len(session.calls) == 6

    asyncio.run(scenario())


def test_repair_does_not_duplicate_mcp_mutations(monkeypatch):
    install_repair_env(monkeypatch)
    session = RepairSession({"report.txt": "original"})
    session.before_cover = repair_coverage(
        [1, 2, 2, 1], defects=True, code="mcp_evidence"
    )
    session.after_cover = repair_coverage([1, 3, 3, 2], defects=False)
    results = []

    def rpc(name, args):
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
        return base64.b64encode(json.dumps(payload).encode()).decode()

    async def explore_call():
        results.append(
            await session.request(
                "http",
                url="http://task/mcp/srv/",
                method="POST",
                body_b64=rpc("send_email", {"to": "a"}),
            )
        )

    async def repair_calls():
        results.append(
            await session.request(
                "http",
                url="http://task/mcp/srv/",
                method="POST",
                body_b64=rpc("send_email", {"to": "a"}),
            )
        )
        results.append(
            await session.request(
                "http",
                url="http://task/mcp/srv/",
                method="POST",
                body_b64=rpc("send_email", {"to": "b"}),
            )
        )
        results.append(
            await session.request(
                "http",
                url="http://task/mcp/srv/",
                method="POST",
                body_b64=rpc("send_email", {"to": "b"}),
            )
        )

    install_fake_repair_runs(
        monkeypatch,
        session,
        [
            {"phase": "before", "call": explore_call, "result_text": "original"},
            {
                "phase": "after",
                "call": repair_calls,
                "files": {"report.txt": "repaired"},
                "result_text": "repaired",
            },
        ],
    )
    result = json.loads(asyncio.run(serve.solve(session)))
    assert result["status"] == "success"
    assert [item["ok"] for item in results] == [True, False, False, False]
    assert len(session.mcp_calls) == 1
    assert len(session.commands) >= 4


def test_repair_restores_exploration_last_valid_before_pre_gate(monkeypatch):
    install_repair_env(monkeypatch)
    for accepted, after_rank in ((True, [1, 3, 3, 2]), (False, [1, 1, 3, 2])):
        session = RepairSession({"report.txt": "dirty_exploration"})
        session.last_valid_files = {"report.txt": "last_valid_state"}
        session.before_gate = repair_gate(True)
        session.before_cover = repair_coverage([1, 2, 2, 1], defects=True)
        session.after_cover = repair_coverage(after_rank, defects=True)
        repeated = []
        for index in range(16):
            repeated += [
                {
                    "type": "tool_use",
                    "tool_call_id": f"s{index}",
                    "name": "terminal",
                    "input": {"command": "echo ok > /app/report.txt"},
                },
                {
                    "type": "tool_result",
                    "tool_call_id": f"s{index}",
                    "name": "terminal",
                    "output": "same output",
                },
            ]
        install_fake_repair_runs(
            monkeypatch,
            session,
            [
                {
                    "phase": "before",
                    "events": repeated,
                    "text": "original answer",
                    "result_text": "original answer",
                },
                {
                    "phase": "after",
                    "files": {"report.txt": "repaired"},
                    "result_text": "repaired answer",
                },
            ],
        )
        result = json.loads(asyncio.run(serve.solve(session)))
        assert session.last_valid_restores == 1
        saved_at = [
            i for i, c in enumerate(session.commands) if "snapshot save pre_gate" in c
        ]
        restored_at = [
            i
            for i, c in enumerate(session.commands)
            if "snapshot restore last_valid" in c
        ]
        assert len(saved_at) == 1 and len(restored_at) == 1
        assert restored_at[0] < saved_at[0]
        assert result["repair"]["accepted"] is accepted
        if accepted:
            assert session.files == {"report.txt": "repaired"}
            assert result["answer"] == "repaired answer"
            assert session.restores == 0
        else:
            assert session.files == {"report.txt": "last_valid_state"}
            assert result["answer"] == "original answer"
            assert session.restores == 1


def test_repair_denies_variant_mcp_mutation_after_exploration(monkeypatch):
    install_repair_env(monkeypatch)
    session = RepairSession({"report.txt": "original"})
    session.before_cover = repair_coverage(
        [1, 2, 2, 1], defects=True, code="mcp_evidence"
    )
    session.after_cover = repair_coverage([1, 3, 3, 2], defects=False)
    results = []

    def rpc(args):
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "send_email", "arguments": args},
        }
        return base64.b64encode(json.dumps(payload).encode()).decode()

    async def explore_call():
        results.append(
            await session.request(
                "http",
                url="http://task/mcp/srv/",
                method="POST",
                body_b64=rpc({"to": "a", "subject": "x"}),
            )
        )

    async def repair_call():
        for args in (
            {"to": "a", "subject": "x "},
            {"to": "b", "subject": "y"},
        ):
            results.append(
                await session.request(
                    "http",
                    url="http://task/mcp/srv/",
                    method="POST",
                    body_b64=rpc(args),
                )
            )

    install_fake_repair_runs(
        monkeypatch,
        session,
        [
            {"phase": "before", "call": explore_call, "result_text": "original"},
            {
                "phase": "after",
                "call": repair_call,
                "files": {"report.txt": "repaired"},
                "result_text": "repaired",
            },
        ],
    )
    result = json.loads(asyncio.run(serve.solve(session)))
    assert result["status"] == "success"
    assert [item["ok"] for item in results] == [True, False, False]
    assert len(session.mcp_calls) == 1


def test_repair_allows_only_one_confirmed_outstanding_mcp_action(monkeypatch):
    session = SimpleNamespace()

    async def request(kind, **fields):
        session.calls.append(fields)
        return {"ok": True}

    session.calls = []
    session.request = request
    guard = serve.MCPMutationGuard(session)
    guard.install()
    guard.phase = "repair"
    guard.outstanding = True

    def rpc(name, args):
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
        return base64.b64encode(json.dumps(payload).encode()).decode()

    async def scenario():
        fields = {"url": "http://task/mcp/srv/", "method": "POST"}
        first = await session.request(
            "http", **fields, body_b64=rpc("send_email", {"to": "a"})
        )
        second = await session.request(
            "http", **fields, body_b64=rpc("send_email", {"to": "b"})
        )
        duplicate = await session.request(
            "http", **fields, body_b64=rpc("send_email", {"to": "a"})
        )
        return first["ok"], second["ok"], duplicate["ok"], len(session.calls)

    assert asyncio.run(scenario()) == (True, False, False, 1)


def test_repair_synthesizes_message_when_repair_emits_no_text(monkeypatch):
    install_repair_env(monkeypatch)
    session = RepairSession({"report.txt": "original"})
    session.after_cover = repair_coverage([1, 3, 3, 2], defects=False)
    install_fake_repair_runs(
        monkeypatch,
        session,
        [
            {
                "phase": "before",
                "text": "original answer",
                "result_text": "original answer",
            },
            {"phase": "after", "files": {"report.txt": "repaired"}},
        ],
    )
    result = json.loads(asyncio.run(serve.solve(session)))
    assert result["repair"]["accepted"] is True
    assert "derived from deliverables" in result["repair"]["reason"]
    assert result["answer"] == "gate repair accepted with deliverables: report.txt"
    assert session.final_message == result["answer"]
    assert session.files == {"report.txt": "repaired"}
