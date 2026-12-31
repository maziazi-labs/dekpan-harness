"""Offline integration of the full solve control flow.

Every scenario drives ``serve.solve`` through a mock task WebSocket, a real
local SSE server standing in for Neon and the small scripted Hermes fixture in
``tests/fixtures/integration``. Only loopback endpoints are allowed; real
provider credentials are removed from the environment.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import harness
import serve
import taskbridge

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "integration"
FAKE_HERMES = FIXTURES / "fake_hermes.py"
UPSTREAM_KEY = "fixture-upstream-key-not-real"
UPSTREAM_MODEL = "gemini-4-neon"
ALLOWED_PATHS = frozenset({"/v1/chat/completions"})
ALLOWED_TOP_LEVEL = frozenset(
    {
        "model",
        "messages",
        "tools",
        "max_tokens",
        "reasoning_effort",
        "stream",
        "stream_options",
    }
)
FORBIDDEN_FIELDS = frozenset(
    {
        "thinkingBudget",
        "cache_control",
        "web_search_options",
        "google_search",
        "code_execution",
        "reasoning",
        "thinking",
        "thinking_budget",
        "reasoningEffort",
        "budget_tokens",
        "temperature",
        "top_p",
        "top_k",
    }
)
ALLOWED_TOOLS = frozenset({"bash", "read_file"})


def _forbidden_paths(value, prefix="$"):
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}"
            if key in FORBIDDEN_FIELDS:
                found.append(path)
            found.extend(_forbidden_paths(item, path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_forbidden_paths(item, f"{prefix}[{index}]"))
    return found


class MockNeonHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        server = self.server
        if self.path not in ALLOWED_PATHS:
            server.unexpected.append(("POST", self.path))
            self._json(404, {"error": "unexpected endpoint"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        server.traffic += 1
        try:
            payload = json.loads(raw)
        except ValueError:
            server.violations.append("payload was not JSON")
            self._json(400, {"error": "bad json"})
            return
        if not isinstance(payload, dict):
            server.violations.append("payload was not an object")
            self._json(400, {"error": "bad payload"})
            return
        if self.headers.get("Authorization") != f"Bearer {server.expected_key}":
            server.violations.append("upstream authorization mismatch")
        if server.expected_key.encode() in raw:
            server.violations.append("upstream key echoed in payload")
        extra = sorted(set(payload) - ALLOWED_TOP_LEVEL)
        if extra:
            server.violations.append(f"extra top-level fields: {extra}")
        forbidden = _forbidden_paths(payload)
        if forbidden:
            server.violations.append(f"forbidden fields: {forbidden}")
        if payload.get("model") != server.expected_model:
            server.violations.append("model was not rewritten to Neon")
        if payload.get("stream") is not True:
            server.violations.append("stream was not forced")
        if payload.get("stream_options") != {"include_usage": True}:
            server.violations.append("stream_options did not include usage")
        if payload.get("max_tokens") != serve.NEON_MAX_OUTPUT:
            server.violations.append("max_tokens was not capped to Neon output")
        if payload.get("reasoning_effort") != server.expected_effort:
            server.violations.append("reasoning_effort did not match the profile")
        tools = payload.get("tools")
        if not isinstance(tools, list) or not tools:
            server.violations.append("tools were missing")
        else:
            for tool in tools:
                if not isinstance(tool, dict) or tool.get("type") != "function":
                    server.violations.append("non-function tool reached upstream")
                    continue
                name = (tool.get("function") or {}).get("name")
                if name not in ALLOWED_TOOLS:
                    server.violations.append(f"unexpected tool {name!r}")
                if "google_search" in (tool.get("function") or {}):
                    server.violations.append("google_search leaked into a tool")

        index = len(server.calls)
        server.calls.append(
            {
                "path": self.path,
                "payload": payload,
                "authorization": self.headers.get("Authorization"),
            }
        )
        step = server.script[min(index, len(server.script) - 1)]
        status = step.get("status", 200)
        interrupted = bool(step.get("interrupted"))
        server.served.append(
            {"index": index, "status": status, "interrupted": interrupted}
        )
        if status != 200:
            self._json(status, {"error": step.get("error", {"message": "rejected"})})
            return
        chunks = [
            f"data: {json.dumps(event, separators=(',', ':'))}\n\n".encode()
            for event in step.get("events", [])
        ]
        if not interrupted:
            chunks.append(b"data: [DONE]\n\n")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(chunk)
            self.wfile.flush()
        # An interrupted step closes without finish_reason or [DONE].

    def _json(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _other(self):
        self.server.unexpected.append((self.command, self.path))
        self._json(405, {"error": "unexpected method"})

    do_GET = _other
    do_PUT = _other
    do_DELETE = _other
    do_PATCH = _other


@contextmanager
def mock_neon(script, *, expected_effort="medium"):
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockNeonHandler)
    server.daemon_threads = True
    server.script = list(script)
    server.calls = []
    server.served = []
    server.violations = []
    server.unexpected = []
    server.traffic = 0
    server.expected_key = UPSTREAM_KEY
    server.expected_model = UPSTREAM_MODEL
    server.expected_effort = expected_effort
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _run_shell(command, cwd, timeout):
    try:
        result = subprocess.run(
            ["bash", "-s"],
            input=command,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return {
            "exit_code": result.returncode,
            "output": result.stdout + result.stderr,
            "truncated": False,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        return {
            "exit_code": -1,
            "output": output,
            "truncated": False,
            "timed_out": True,
        }


def _write_target(path, data, append):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab" if append else "wb") as handle:
        handle.write(data)
    return len(data)


class MockTaskWebSocket:
    """Evaluator stand-in implementing the taskbridge WebSocket protocol."""

    def __init__(self, task, app_dir, tmp_path):
        self.task = task
        self.app = Path(app_dir)
        self.tools_dir = tmp_path / "tools"
        self.work_dir = tmp_path / "work"
        self.snapshots_dir = tmp_path / "snapshots"
        self.queue: asyncio.Queue = asyncio.Queue()
        self.first = True
        self.closed = False
        self.frames = []
        self.done_frames = []
        self.error_frames = []
        self.usage_frames = []
        self.log_frames = []
        self.write_targets = []
        self.exec_commands = []
        self.http_requests = []

    def translate(self, text):
        value = str(text)
        for old, new in (
            ("/tmp/_ple_tools", self.tools_dir),
            ("/tmp/_ple_work", self.work_dir),
            ("/tmp/_ple_snapshots", self.snapshots_dir),
        ):
            value = value.replace(old, str(new))
        return re.sub(
            r"(?<![A-Za-z0-9_.-])/app(?=$|[^A-Za-z0-9_.-])",
            lambda _match: str(self.app),
            value,
        )

    async def recv(self):
        if self.first:
            self.first = False
            return json.dumps(self.task)
        await asyncio.Future()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed:
            raise StopAsyncIteration
        item = await self.queue.get()
        if item is None:
            self.closed = True
            raise StopAsyncIteration
        return json.dumps(item)

    def enqueue(self, frame):
        self.queue.put_nowait(frame)

    async def send(self, raw):
        frame = json.loads(raw)
        kind = frame.get("type")
        self.frames.append(frame)
        if kind == "exec":
            command = self.translate(frame.get("command", ""))
            self.exec_commands.append(command)
            result = await asyncio.to_thread(
                _run_shell,
                command,
                str(self.app),
                int(frame.get("timeout_sec", 120)),
            )
            self.enqueue(
                {"type": "result", "id": frame.get("id"), "ok": True, **result}
            )
        elif kind == "write_file":
            path = Path(self.translate(frame["path"]))
            data = base64.b64decode(frame.get("content_b64", ""))
            size = await asyncio.to_thread(
                _write_target, path, data, bool(frame.get("append"))
            )
            try:
                rel = path.relative_to(self.app).as_posix()
            except ValueError:
                rel = str(path)
            self.write_targets.append(rel)
            self.enqueue(
                {
                    "type": "result",
                    "id": frame.get("id"),
                    "ok": True,
                    "size": size,
                }
            )
        elif kind == "read_file":
            path = Path(self.translate(frame["path"]))
            if not path.is_file():
                self.enqueue(
                    {
                        "type": "result",
                        "id": frame.get("id"),
                        "ok": False,
                        "error": f"{frame['path']}: not found",
                    }
                )
                return
            data = path.read_bytes()
            self.enqueue(
                {
                    "type": "result",
                    "id": frame.get("id"),
                    "ok": True,
                    "content_b64": base64.b64encode(data).decode(),
                    "size": len(data),
                    "truncated": False,
                }
            )
        elif kind == "http":
            self.http_requests.append(frame)
            self.enqueue(
                {
                    "type": "result",
                    "id": frame.get("id"),
                    "ok": False,
                    "error": "the mock task has no MCP servers",
                }
            )
        elif kind == "usage":
            self.usage_frames.append(
                {
                    "model": frame.get("model"),
                    "input_tokens": frame.get("input_tokens"),
                    "output_tokens": frame.get("output_tokens"),
                    "cache_read_tokens": frame.get("cache_read_tokens"),
                }
            )
        elif kind == "log":
            self.log_frames.append(frame.get("text", ""))
        elif kind == "done":
            self.done_frames.append(frame)
            self.queue.put_nowait(None)
        elif kind == "error":
            self.error_frames.append(frame)
        else:
            self.enqueue(
                {
                    "type": "result",
                    "id": frame.get("id"),
                    "ok": False,
                    "error": f"unknown frame type {kind!r}",
                }
            )


def _clean_env(monkeypatch):
    prefixes = ("MODEL_", "OPENAI_", "ANTHROPIC_", "GOOGLE_", "GEMINI_")
    exact = {
        "ENABLE_DIGEST_REGISTER",
        "ENABLE_GATE_REPAIR",
        "EXPORT_PRE_GATE_FOR_ABLATION",
        "ABLATION_LOCAL_EXPORT_DIR",
        "TASK_PROFILE",
        "MEMO_REASONING_EFFORT",
        "DESIGN_REASONING_EFFORT",
        "SEND_REASONING_EFFORT",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    }
    for name in list(os.environ):
        if name.startswith(prefixes) or name in exact:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MODEL_NAME", UPSTREAM_MODEL)
    monkeypatch.setenv("MODEL_API_KEY", UPSTREAM_KEY)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _load_fixture(name):
    path = FIXTURES / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_steps(value, register):
    if isinstance(value, str):
        return register if value == "__REGISTER__" else value
    if isinstance(value, list):
        return [_resolve_steps(item, register) for item in value]
    if isinstance(value, dict):
        return {key: _resolve_steps(item, register) for key, item in value.items()}
    return value


def _resolve_placeholders(steps, scenario):
    return _resolve_steps(steps, scenario.get("register"))


def _process_alive(pid):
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


def _wait_gone(pids, timeout=5.0):
    remaining = set(pids)
    deadline = time.monotonic() + timeout
    while remaining and time.monotonic() < deadline:
        remaining = {pid for pid in remaining if _process_alive(pid)}
        if remaining:
            time.sleep(0.05)
    return remaining


async def _cancel_when_model_starts(ws, trace_path):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            data = json.loads(trace_path.read_text(encoding="utf-8"))
            if any(run.get("model_calls") for run in data.get("runs", [])):
                ws.enqueue({"type": "cancel", "reason": "integration cancellation"})
                return
        except (OSError, ValueError):
            pass
        await asyncio.sleep(0.01)
    raise AssertionError("the fixture never completed its model call")


def _run_session(ws, trace_path, *, cancel_on_model=False):
    async def scenario():
        main = asyncio.create_task(taskbridge._session(ws, serve.solve))
        watcher = None
        if cancel_on_model:
            watcher = asyncio.create_task(_cancel_when_model_starts(ws, trace_path))
        try:
            await asyncio.wait_for(main, timeout=90)
        finally:
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    asyncio.run(scenario())


def _assert_structured(actual, expected):
    for key, value in expected.items():
        if key == "repair" and isinstance(value, dict):
            for repair_key, repair_value in value.items():
                assert actual["repair"][repair_key] == repair_value, repair_key
        else:
            assert actual.get(key) == value, key


def _write_sanitized_trace(trace_path, name, ws, neon, pids, blocked):
    trace = {
        "scenario": name,
        "endpoint_allowlist": sorted(ALLOWED_PATHS),
        "upstream_calls": [
            {
                "path": call["path"],
                "model": call["payload"].get("model"),
                "top_level_fields": sorted(call["payload"]),
            }
            for call in neon.calls
        ],
        "unexpected_requests": list(neon.unexpected),
        "violations": list(neon.violations),
        "terminal_events": {
            "results": sum(
                run.get("terminal_events", {}).get("result", 0)
                for run in _read_trace(trace_path)["runs"]
            ),
            "done": len(ws.done_frames),
        },
        "usage_frames": list(ws.usage_frames),
        "processes": pids,
        "blocked_external": list(blocked),
    }
    text = json.dumps(trace, indent=2, sort_keys=True)
    assert UPSTREAM_KEY not in text
    assert "Authorization" not in text
    (Path(trace_path).parent / f"{name}.sanitized.json").write_text(
        text, encoding="utf-8"
    )


def _read_trace(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run_scenario(name, tmp_path, monkeypatch, scenario=None):
    scenario = scenario if scenario is not None else _load_fixture(name)
    _clean_env(monkeypatch)
    app = tmp_path / "app"
    app.mkdir()
    for rel, content in scenario.get("app_files", {}).items():
        target = app / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    tools = tmp_path / "tools"
    work = tmp_path / "work"
    snapshots = tmp_path / "snapshots"
    for directory in (tools, work, snapshots):
        directory.mkdir(exist_ok=True)
    wrapper = tmp_path / "hermes"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_HERMES}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    monkeypatch.setattr(serve, "HERMES", str(wrapper))
    monkeypatch.setattr(serve, "GUARD_SNAPSHOTS_DIR", str(snapshots))
    monkeypatch.setattr(harness, "TOOLS_DIR", str(tools))
    monkeypatch.setattr(harness, "WORK_DIR", str(work))
    monkeypatch.setattr(harness, "HELPER_PATH", str(tools / "ple_dataplane.py"))
    monkeypatch.setattr(harness, "DIGEST_SPILL_PATH", str(work / "digest.json"))
    monkeypatch.setattr(
        harness, "ABLATION_MESSAGE_FILE", str(work / "pre_gate_final_message.txt")
    )
    monkeypatch.setattr(harness, "ABLATION_SNAPSHOT_DIR", str(snapshots))

    blocked = []
    original_connect = socket.socket.connect

    def guarded_connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0] if isinstance(address, tuple) else ""
            if host not in {"127.0.0.1", "::1", "localhost"}:
                blocked.append(str(host))
                raise ConnectionRefusedError(f"blocked external connection to {host}")
        return original_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)

    runtime = _resolve_placeholders(scenario, scenario)
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(runtime), encoding="utf-8")
    trace_path = tmp_path / "trace.json"
    pids_path = tmp_path / "pids.txt"
    monkeypatch.setenv("FAKE_HERMES_SCENARIO", str(scenario_path))
    monkeypatch.setenv("FAKE_HERMES_TRACE", str(trace_path))
    monkeypatch.setenv("FAKE_HERMES_PIDS", str(pids_path))

    expect = scenario["expect"]
    effort = scenario.get("effort", "medium")
    with mock_neon(scenario["neon"], expected_effort=effort) as neon:
        monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{neon.server_port}/v1")
        for key, value in scenario.get("env", {}).items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        task = {
            "type": "task",
            "instruction": scenario["instruction"],
            "workdir": "/app",
            "limits": scenario.get("limits", {"agent_timeout_sec": 3600}),
            "mcp_servers": [],
        }
        ws = MockTaskWebSocket(task, app, tmp_path)
        _run_session(
            ws, trace_path, cancel_on_model=bool(scenario.get("cancel_on_model"))
        )

        trace = _read_trace(trace_path)
        pids = [
            int(line)
            for line in pids_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        remaining = _wait_gone(pids)
        assert not remaining, f"stray processes: {sorted(remaining)}"
        if "expect_pids" in expect:
            assert len(pids) == expect["expect_pids"]

        assert blocked == []
        assert neon.unexpected == []
        assert neon.violations == [], neon.violations
        assert neon.traffic == expect["neon_calls"]
        assert len(neon.calls) == expect["neon_calls"]
        assert all(call["path"] in ALLOWED_PATHS for call in neon.calls)
        assert ws.http_requests == []
        assert ws.error_frames == []
        assert len(ws.done_frames) == 1

        runs = trace["runs"]
        if "runs" in expect:
            assert [run["home"] for run in runs] == expect["runs"]
        if "model_calls_per_run" in expect:
            calls = {run["home"]: len(run["model_calls"]) for run in runs}
            assert calls == expect["model_calls_per_run"]
        if "model_calls" in expect:
            assert sum(len(run["model_calls"]) for run in runs) == expect["model_calls"]
        if "model_statuses" in expect:
            statuses = [call["status"] for run in runs for call in run["model_calls"]]
            assert statuses == expect["model_statuses"]
        if "result_events" in expect:
            total = sum(run.get("terminal_events", {}).get("result", 0) for run in runs)
            assert total == expect["result_events"]
        for run in runs:
            events = run.get("terminal_events", {})
            assert events.get("result", 0) in (0, 1)
            assert events.get("text", 0) == events.get("result", 0)

        if "usage" in expect:
            assert ws.usage_frames == expect["usage"]

        if "query_contains" in expect:
            needles = expect["query_contains"]
            if isinstance(needles, dict):
                by_run = {run["home"]: run["query"] for run in runs}
                for home, items in needles.items():
                    for needle in items:
                        assert needle in by_run[home], (home, needle)
            else:
                for run in runs:
                    for needle in needles:
                        assert needle in run["query"], needle
        if "query_prefix" in expect:
            for run in runs:
                assert run["query"].startswith(expect["query_prefix"])
        if "query_excludes" in expect:
            for run in runs:
                for needle in expect["query_excludes"]:
                    assert needle not in run["query"], needle

        for rel, content in expect.get("files", {}).items():
            assert (app / rel).read_text(encoding="utf-8") == content
        if "report.md" not in expect.get("files", {}):
            assert not (app / "report.md").exists()

        if expect.get("register_locked"):
            register = app / "register.json"
            assert register.is_file()
            assert register.stat().st_mode & 0o777 == 0o444
            backup = tools / "register.json"
            assert backup.is_file()
            assert backup.stat().st_mode & 0o777 == 0o444
            json.loads(backup.read_text(encoding="utf-8"))
        if "register_exit_codes" in expect:
            codes = [
                step.get("exit_code")
                for run in runs
                for step in run["steps"]
                if step.get("op") == "exec" and "lock-register" in step["command"]
            ]
            assert codes == expect["register_exit_codes"]
        if expect.get("digest_spilled"):
            spilled = work / "digest.json"
            assert spilled.is_file() and spilled.read_text(encoding="utf-8").strip()

        if "writes" in expect:
            counts = {}
            for target in ws.write_targets:
                counts[target] = counts.get(target, 0) + 1
            assert counts == expect["writes"]

        final_message = ws.done_frames[0].get("final_message", "")
        if "structured" in expect:
            payload = json.loads(final_message)
            _assert_structured(payload, expect["structured"])
        elif "final_message" in expect:
            assert final_message == expect["final_message"]

        if name == "interrupted_sse":
            call = runs[0]["model_calls"][0]
            assert call["status"] == 200 and call["finished"] is True
            assert call["content"] == "clean final answer"
            assert "PARTIAL" not in json.dumps(trace)
            assert [served["interrupted"] for served in neon.served] == [True, False]
            assert neon.calls[0]["payload"] == neon.calls[1]["payload"]

        _write_sanitized_trace(trace_path, name, ws, neon, pids, blocked)
        _assert_no_seeded_credentials(trace)


def _assert_no_seeded_credentials(trace):
    text = json.dumps(trace)
    assert UPSTREAM_KEY not in text
    assert "Authorization" not in text


@pytest.mark.parametrize(
    "name",
    [
        "a0",
        "a1",
        "register_failure",
        "a2_accepted",
        "a2_rollback",
        "interrupted_sse",
        "provider_400",
        "token_brake_exploration",
        "token_brake_hard",
        "cancellation",
    ],
)
def test_full_control_flow(name, tmp_path, monkeypatch):
    run_scenario(name, tmp_path, monkeypatch)


def test_corrupted_fixture_fails_the_regression_check(tmp_path, monkeypatch):
    scenario = _load_fixture("a0")
    scenario["expect"]["final_message"] = "corrupted fixture expectation"
    with pytest.raises(AssertionError, match="corrupted fixture expectation"):
        run_scenario("corrupted-a0", tmp_path, monkeypatch, scenario=scenario)
