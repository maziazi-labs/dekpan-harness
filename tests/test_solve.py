"""Offline integration of the baseline entrypoint and taskbridge."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock

import serve


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        self.server.calls.append(
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "payload": json.loads(self.rfile.read(length)),
            }
        )
        body = b'{"choices":[{"message":{"content":"model-ok"}}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_solve_with_local_task_relay(tmp_path, monkeypatch):
    # Real subprocess, task relay and model relay; no owner endpoint or container.
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream.calls = []
    thread = threading.Thread(
        target=upstream.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    hermes = tmp_path / "hermes"
    hermes.write_text("""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import urllib.request

home = Path(os.environ["HERMES_HOME"])
assert home.samefile(Path.cwd())
assert (home / "plugins/task_env/plugin.yaml").is_file()
config = json.loads((home / "config.yaml").read_text())
assert config["terminal"]["cwd"] == "/app"
assert sys.argv[sys.argv.index("--model")+1] == "gemini-4-neon"
assert sys.argv[sys.argv.index("--provider")+1] == "task-model"
assert sys.argv[sys.argv.index("--format")+1] == "stream-json"
assert int(sys.argv[sys.argv.index("--run-budget")+1]) > 0
assert "MODEL_API_KEY" not in os.environ
assert "OPENAI_API_KEY" not in os.environ
assert os.environ["TASK_MODEL_API_KEY"] == "fake-key"
provider = config["providers"]["task-model"]
assert provider["base_url"].startswith("http://127.0.0.1:")
assert (
    provider["base_url"]
    == config["auxiliary"]["compression"]["base_url"]
)
for name in ("MODEL_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_BASE_URL",
             "ANTHROPIC_API_KEY"):
    assert name not in os.environ
assert "fake-key" not in os.environ.values()
assert "unused-key" not in os.environ.values()
relay_key = os.environ["TASK_MODEL_API_KEY"]
assert relay_key and relay_key != "fake-key"
assert config["auxiliary"]["compression"]["key_env"] == "TASK_MODEL_API_KEY"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
request = urllib.request.Request(
    provider["base_url"] + "/chat/completions",
    data=json.dumps({
        "model": "gemini-4-neon",
        "messages": [{"role": "user", "content": "ping"}],
        "thinkingBudget": 512,
        "reasoning_effort": "low",
        "tools": [
            {"type": "function", "function": {"name": "bash", "parameters": {}}},
            {"type": "web_search_preview"},
        ],
    }).encode(),
    headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + relay_key,
    },
)
with opener.open(request, timeout=5) as response:
    model = json.load(response)["choices"][0]["message"]["content"]
query = Path(sys.argv[sys.argv.index("--query-file")+1]).read_text()
url = os.environ["TASK_RELAY_URL"] + "/exec"
assert url.startswith("http://127.0.0.1:")
body = json.dumps({"command": query}).encode()
with opener.open(url, data=body, timeout=5) as response:
    text = json.load(response)["stdout"]
print(json.dumps({"type": "result", "text": text.strip() + " " + model,
    "tokens": {"input": 12, "output": 4, "cache_read": 3, "cache_write": 2}}))
""")
    hermes.chmod(0o700)
    monkeypatch.setattr(serve, "HERMES", str(hermes))
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-key")
    monkeypatch.setenv("OPENAI_API_KEY", "unused-key")
    session = SimpleNamespace(
        instruction="echo ok",
        workdir="/app",
        mcp_servers=[],
        limits={"agent_timeout_sec": 30},
        final_message="",
        log=AsyncMock(),
        exec=AsyncMock(return_value={"ok": True, "stdout": "ok\n"}),
        usage=AsyncMock(),
    )
    assert asyncio.run(serve.solve(session)) == "ok"
    session.exec.assert_awaited_once_with("echo ok", 120)
    session.usage.assert_awaited_once_with(
        "gemini-4-neon", input_tokens=17, cache_read_tokens=3, output_tokens=4
    )
    try:
        monkeypatch.setattr(serve, "HERMES", str(hermes))
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
        monkeypatch.setenv(
            "MODEL_BASE_URL", f"http://127.0.0.1:{upstream.server_port}/v1"
        )
        monkeypatch.setenv("MODEL_API_KEY", "fake-key")
        monkeypatch.setenv("OPENAI_API_KEY", "unused-key")
        monkeypatch.setenv("TASK_PROFILE", "MEMO")
        monkeypatch.delenv("MEMO_REASONING_EFFORT", raising=False)
        session = SimpleNamespace(
            instruction="echo ok",
            workdir="/app",
            mcp_servers=[],
            time_left=lambda: 30,
            final_message="",
            log=AsyncMock(),
            exec=AsyncMock(return_value={"ok": True, "stdout": "ok\n"}),
            usage=AsyncMock(),
        )
        assert asyncio.run(serve.solve(session)) == "ok model-ok"
        session.exec.assert_awaited_once_with("echo ok", 120)
        session.usage.assert_awaited_once_with(
            "gemini-4-neon", input_tokens=17, cache_read_tokens=3, output_tokens=4
        )
        [(call,)] = [upstream.calls]
        assert call["path"] == "/v1/chat/completions"
        assert call["headers"]["authorization"] == "Bearer fake-key"
        assert call["payload"] == {
            "model": "gemini-4-neon",
            "messages": [{"role": "user", "content": "ping"}],
            "reasoning_effort": "medium",
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "bash", "parameters": {}},
                }
            ],
            "max_tokens": 32_768,
        }
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)
