"""Small scripted Hermes stand-in for the offline integration suite.

It reads the generated ``config.yaml`` in ``$HERMES_HOME`` and a JSON scenario
from ``$FAKE_HERMES_SCENARIO``. Only loopback endpoints from that config and
``$TASK_RELAY_URL`` are contacted; real provider credentials are refused. The
sanitized trace written to ``$FAKE_HERMES_TRACE`` omits headers, keys and raw
request logs.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
FORBIDDEN_ENV = (
    "MODEL_API_KEY",
    "MODEL_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)


def _loopback(url: str, label: str) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in LOOPBACK:
        raise RuntimeError(f"{label} is not a loopback HTTP endpoint: {url}")
    return url.rstrip("/")


def _trace_path() -> Path:
    return Path(os.environ["FAKE_HERMES_TRACE"])


def _write_trace(run: dict) -> None:
    path = _trace_path()
    data = {"runs": []}
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and isinstance(existing.get("runs"), list):
                data = existing
        except ValueError:
            pass
    runs = data["runs"]
    for index, item in enumerate(runs):
        if item.get("home") == run.get("home") and run.get("home"):
            runs[index] = run
            break
    else:
        runs.append(run)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def _post(url: str, payload: dict, headers: dict[str, str], timeout: float):
    _loopback(url, "request")
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _parse_sse(body: bytes) -> tuple[str, dict | None, bool]:
    chunks: list[str] = []
    usage = None
    finished = False
    for raw in body.splitlines():
        line = raw.strip()
        if not line.startswith(b"data:"):
            continue
        data = line[5:].strip()
        if data == b"[DONE]":
            continue
        try:
            event = json.loads(data)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        for choice in event.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            text = delta.get("content") if isinstance(delta, dict) else None
            if isinstance(text, str):
                chunks.append(text)
            if choice.get("finish_reason") is not None:
                finished = True
    return "".join(chunks), usage, finished


def _model_payload(query: str, step: dict) -> dict:
    payload = {
        "model": "fake-hermes-model",
        "messages": [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "Follow the task instruction.",
                        "cache_control": {"type": "ephemeral"},
                        "thinking_budget": 5,
                    }
                ],
                "thinking": {"type": "enabled"},
            },
            {"role": "user", "content": query[:4000]},
        ],
        "stream": True,
        "max_tokens": 999_999,
        "reasoning_effort": "low",
        "thinkingBudget": 4096,
        "cache_control": {"type": "ephemeral"},
        "web_search_options": {"search_context_size": "low"},
        "google_search": {"enabled": True},
        "code_execution": {"enabled": True},
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "parameters": {"type": "object"},
                    "google_search": {"enabled": True},
                },
            },
            {
                "type": "function",
                "function": {"name": "read_file", "parameters": {"type": "object"}},
            },
            {"type": "web_search_preview"},
        ],
    }
    override = step.get("payload")
    if isinstance(override, dict):
        payload.update(override)
    return payload


def _relay_call(relay_url: str, route: str, fields: dict, timeout: float):
    url = _loopback(relay_url, "task relay") + "/" + route
    status, body = _post(url, fields, {}, timeout)
    try:
        result = json.loads(body)
    except ValueError:
        result = {"ok": False, "error": f"HTTP {status}"}
    return status, result if isinstance(result, dict) else {"ok": False}


def _steps_for(scenario: dict, home: str) -> list[dict]:
    runs = scenario.get("runs")
    if isinstance(runs, dict):
        selected = runs.get(home)
        if isinstance(selected, dict):
            return list(selected.get("steps") or [])
        if isinstance(selected, list):
            return list(selected)
    return list(scenario.get("steps") or [])


def _record_pid(path: str | None, pid: int) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{pid}\n")


def main() -> int:
    home = Path(os.environ["HERMES_HOME"])
    config = json.loads((home / "config.yaml").read_text(encoding="utf-8"))
    provider_name = sys.argv[sys.argv.index("--provider") + 1]
    provider = config["providers"][provider_name]
    key_env = provider["key_env"]
    token = os.environ.get(key_env)
    if not token:
        raise RuntimeError(f"missing relay token in {key_env}")
    for name in FORBIDDEN_ENV:
        if name in os.environ:
            raise RuntimeError(f"real provider environment leaked: {name}")
    base_url = _loopback(provider["base_url"], "model provider")
    relay_url = _loopback(os.environ["TASK_RELAY_URL"], "task relay")
    query = Path(sys.argv[sys.argv.index("--query-file") + 1]).read_text(
        encoding="utf-8"
    )
    scenario = json.loads(
        Path(os.environ["FAKE_HERMES_SCENARIO"]).read_text(encoding="utf-8")
    )
    _record_pid(os.environ.get("FAKE_HERMES_PIDS"), os.getpid())
    if scenario.get("spawn_child"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        _record_pid(os.environ.get("FAKE_HERMES_PIDS"), child.pid)
    run = {
        "home": home.name,
        "query": query,
        "model_calls": [],
        "steps": [],
        "relay_routes": [],
        "terminal_events": {"text": 0, "result": 0},
    }
    _write_trace(run)
    last_content = ""
    last_usage = None
    exit_code = int(scenario.get("exit_code", 0))
    for step in _steps_for(scenario, home.name):
        op = step.get("op")
        if op == "write_file":
            content = step.get("content", "")
            if isinstance(content, str):
                content = content.encode("utf-8")
            fields = {
                "path": step["path"],
                "content_b64": base64.b64encode(content).decode("ascii"),
                "append": bool(step.get("append", False)),
            }
            status, result = _relay_call(relay_url, "write_file", fields, 60)
            run["relay_routes"].append("write_file")
            run["steps"].append(
                {
                    "op": op,
                    "path": step["path"],
                    "status": status,
                    "ok": bool(result.get("ok")),
                    "size": result.get("size"),
                }
            )
            _write_trace(run)
        elif op == "exec":
            fields = {
                "command": step["command"],
                "timeout_sec": int(step.get("timeout_sec", 60)),
            }
            status, result = _relay_call(relay_url, "exec", fields, 180)
            run["relay_routes"].append("exec")
            run["steps"].append(
                {
                    "op": op,
                    "command": step["command"],
                    "status": status,
                    "ok": bool(result.get("ok")),
                    "exit_code": result.get("exit_code"),
                }
            )
            _write_trace(run)
            expect = step.get("expect_exit")
            if isinstance(expect, list) and result.get("exit_code") not in expect:
                exit_code = 2
                break
            if isinstance(expect, int) and result.get("exit_code") != expect:
                exit_code = 2
                break
        elif op == "model":
            payload = _model_payload(query, step)
            status, body = _post(
                base_url + "/chat/completions",
                payload,
                {"Authorization": f"Bearer {token}"},
                float(step.get("timeout_sec", 120)),
            )
            content, usage, finished = (
                _parse_sse(body) if status == 200 else ("", None, False)
            )
            run["model_calls"].append(
                {
                    "status": status,
                    "finished": finished,
                    "content": content,
                    "usage": usage,
                }
            )
            _write_trace(run)
            if status != 200:
                if step.get("ignore_error"):
                    continue
                exit_code = int(step.get("error_exit_code", 1))
                break
            last_content = content
            last_usage = usage
        elif op == "emit_result":
            text = step.get("text", last_content)
            tokens = step.get("tokens", {"input": 999, "output": 111, "cache_read": 7})
            print(json.dumps({"type": "text", "text": text}), flush=True)
            run["terminal_events"]["text"] += 1
            print(
                json.dumps({"type": "result", "text": text, "tokens": tokens}),
                flush=True,
            )
            run["terminal_events"]["result"] += 1
            _write_trace(run)
        elif op == "sleep":
            _write_trace(run)
            time.sleep(float(step.get("seconds", 30)))
        else:
            raise RuntimeError(f"unknown scenario op: {op!r}")
    run["exit_code"] = exit_code
    run["last_usage"] = last_usage
    _write_trace(run)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
