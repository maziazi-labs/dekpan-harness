"""Offline integration of the baseline entrypoint and taskbridge."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import serve


def test_solve_with_local_task_relay(tmp_path, monkeypatch):
    # Real subprocess and task relay, no model endpoint or task container.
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
query = Path(sys.argv[sys.argv.index("--query-file")+1]).read_text()
url = os.environ["TASK_RELAY_URL"] + "/exec"
assert url.startswith("http://127.0.0.1:")
body = json.dumps({"command": query}).encode()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(url, data=body, timeout=5) as response:
    text = json.load(response)["stdout"]
print(json.dumps({"type": "result", "text": text,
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
