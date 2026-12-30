"""Harness guards: task I/O cap, time budget, and Hermes cancellation cleanup."""

import asyncio
import json
import os
import subprocess
import time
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
