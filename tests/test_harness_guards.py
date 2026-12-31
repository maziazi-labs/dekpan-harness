"""Harness guards: task I/O cap, time budget, and Hermes cancellation cleanup."""

import asyncio
import json
import os
import subprocess
import time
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
