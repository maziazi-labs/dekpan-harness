"""Contract tests for the loopback model relay and provider policy."""

import asyncio
import json
import threading
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

import serve

UPSTREAM_KEY = "upstream-secret"
ANTHROPIC_KEY = "anthropic-upstream-secret"
OPENAI_KEY = "openai-upstream-secret"
MODEL = "gemini-4-neon"
FORBIDDEN = (
    "thinkingBudget",
    "cache_control",
    "web_search_options",
    "google_search",
    "code_execution",
)


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(length))
        self.server.calls.append(
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "payload": payload,
            }
        )
        body = self.server.reply
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    server.calls = []
    server.reply = b'{"choices":[{"message":{"content":"ok"}}]}'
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


@pytest.fixture
def mock_upstream():
    with upstream() as server:
        yield server


def post(relay, path, payload, *, token=None, headers=None):
    parts = urlsplit(relay.url)
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    fields = {"Content-Type": "application/json"}
    if token is not None:
        fields["Authorization"] = f"Bearer {token}"
    fields.update(headers or {})
    with closing(HTTPConnection(parts.hostname, parts.port, timeout=5)) as client:
        client.request("POST", path, body, fields)
        with client.getresponse() as response:
            return response.status, response.read()


def all_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from all_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from all_keys(child)


def env_for_neon(monkeypatch, port, model=MODEL, **extra):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("MEMO_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("DESIGN_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("SEND_REASONING_EFFORT", raising=False)
    monkeypatch.setenv("MODEL_NAME", model)
    monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("MODEL_API_KEY", UPSTREAM_KEY)
    for name, value in extra.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    "profile,expected_effort",
    [("MEMO", "medium"), ("DESIGN", "high"), ("HYBRID", "high")],
)
def test_neon_captures_exact_payload_per_profile(
    monkeypatch, mock_upstream, profile, expected_effort
):
    env_for_neon(monkeypatch, mock_upstream.server_port)
    request = {
        "model": "some-other-model",
        "messages": [
            {"role": "system", "content": "You are Hermes."},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Solve it",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
        ],
        "reasoning_effort": "low",
        "thinkingBudget": 4096,
        "cache_control": {"type": "ephemeral"},
        "web_search_options": {"search_context_size": "high"},
        "google_search": {"enabled": True},
        "code_execution": {"enabled": True},
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Run a command",
                    "parameters": {"type": "object"},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "parameters": {},
                    "google_search": {"enabled": True},
                },
            },
            {"type": "web_search_preview"},
            {"type": "google_search"},
            {"type": "code_execution"},
        ],
        "max_tokens": 999_999,
    }
    expected = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": "You are Hermes."},
            {"role": "user", "content": [{"type": "text", "text": "Solve it"}]},
        ],
        "reasoning_effort": expected_effort,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Run a command",
                    "parameters": {"type": "object"},
                },
            },
            {
                "type": "function",
                "function": {"name": "lookup", "parameters": {}},
            },
        ],
        "max_tokens": 32_768,
    }
    with serve.ModelRelay(profile=profile) as relay:
        status, _ = post(relay, "/v1/chat/completions", request, token=relay.token)
    assert status == 200
    [(call,)] = [mock_upstream.calls]
    assert call["path"] == "/v1/chat/completions"
    assert call["headers"]["authorization"] == f"Bearer {UPSTREAM_KEY}"
    assert call["payload"] == expected
    assert not set(all_keys(call["payload"])) & set(FORBIDDEN)


def test_neon_model_alias_selects_neon_defaults(monkeypatch, mock_upstream):
    env_for_neon(
        monkeypatch,
        mock_upstream.server_port,
        model="google-cloud/gemini-4-neon",
    )
    with serve.ModelRelay(profile="MEMO") as relay:
        assert relay.kind == "neon"
        assert relay.context_length == 512_000
        assert relay.max_output_tokens == 32_768


def test_profile_effort_env_overrides(monkeypatch, mock_upstream):
    env_for_neon(
        monkeypatch,
        mock_upstream.server_port,
        MEMO_REASONING_EFFORT="low",
        DESIGN_REASONING_EFFORT="xhigh",
    )
    for profile, expected in [("MEMO", "low"), ("DESIGN", "xhigh")]:
        with serve.ModelRelay(profile=profile) as relay:
            post(
                relay,
                "/v1/chat/completions",
                {"model": MODEL, "messages": []},
                token=relay.token,
            )
        assert mock_upstream.calls[-1]["payload"]["reasoning_effort"] == expected


@pytest.mark.parametrize(
    "profile,expected_effort", [("DESIGN", "high"), ("HYBRID", "high")]
)
def test_hermes_compression_and_delegation_share_loopback(
    monkeypatch, mock_upstream, profile, expected_effort
):
    env_for_neon(monkeypatch, mock_upstream.server_port)
    with serve.ModelRelay(profile=profile) as relay:
        provider, model, model_env = serve.model_provider(relay)
        route = serve.summary_route(relay)
        config = serve.hermes_config(
            SimpleNamespace(workdir="/app", mcp_servers=[]),
            None,
            model,
            relay,
        )
        assert config["providers"][provider]["base_url"] == relay.url + "/v1"
        assert route["base_url"] == relay.url + "/v1"
        assert route["provider"] == "custom"
        assert model_env[route["key_env"]] == relay.token
        assert model_env[serve.OPENAI_KEY_ENV] == relay.token
        assert UPSTREAM_KEY not in model_env.values()
        assert UPSTREAM_KEY not in json.dumps(config)
        assert serve.NATIVE_THINKING_ENV not in model_env
        assert config["model"]["context_length"] == 512_000
        assert config["providers"][provider]["context_length"] == 512_000
        assert route["context_length"] == 512_000
        assert config["agent"]["reasoning_effort"] == expected_effort
        # Delegated children inherit the loopback provider, never a direct URL.
        delegation = config["delegation"]
        assert "base_url" not in delegation and "api_key" not in delegation
        main_url = config["providers"][provider]["base_url"]
        status, _ = post(
            relay,
            "/v1/chat/completions",
            {"model": MODEL, "messages": [{"role": "user", "content": "main"}]},
            token=model_env[serve.OPENAI_KEY_ENV],
        )
        assert status == 200
        assert main_url == route["base_url"]
        route_key = model_env[route["key_env"]]
        status, _ = post(
            relay,
            "/v1/chat/completions",
            {"model": MODEL, "messages": [{"role": "user", "content": "compress"}]},
            token=route_key,
        )
        assert status == 200
    assert [c["payload"]["reasoning_effort"] for c in mock_upstream.calls] == [
        expected_effort,
        expected_effort,
    ]
    assert all(c["payload"]["model"] == MODEL for c in mock_upstream.calls)


@pytest.mark.parametrize("flag", ["0", None])
def test_custom_provider_strips_unsupported_and_default_effort(
    monkeypatch, mock_upstream, flag
):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "custom-model")
    monkeypatch.setenv(
        "MODEL_BASE_URL", f"http://127.0.0.1:{mock_upstream.server_port}/v1"
    )
    monkeypatch.setenv("MODEL_API_KEY", UPSTREAM_KEY)
    monkeypatch.setenv("MODEL_CONTEXT_LENGTH", "131072")
    monkeypatch.setenv("MODEL_MAX_TOKENS", "8192")
    if flag is None:
        monkeypatch.delenv("SEND_REASONING_EFFORT", raising=False)
    else:
        monkeypatch.setenv("SEND_REASONING_EFFORT", flag)
    monkeypatch.setenv("DESIGN_REASONING_EFFORT", "high")
    request = {
        "model": "custom-model",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "hello",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ],
        "reasoning_effort": "high",
        "thinkingBudget": 1024,
        "thinking": {"type": "enabled"},
        "reasoning": {"effort": "high"},
        "budget_tokens": 1024,
        "cache_control": {"type": "ephemeral"},
        "web_search_options": {},
        "google_search": {},
        "code_execution": {},
        "tools": [
            {
                "type": "function",
                "function": {"name": "bash", "parameters": {}},
            },
            {"type": "web_search_preview"},
        ],
        "max_tokens": 50_000,
    }
    with serve.ModelRelay(profile="DESIGN") as relay:
        provider, model, model_env = serve.model_provider(relay)
        route = serve.summary_route(relay)
        config = serve.hermes_config(
            SimpleNamespace(workdir="/app", mcp_servers=[]),
            None,
            model,
            relay,
        )
        assert config["model"]["context_length"] == 131_072
        assert config["providers"][provider]["context_length"] == 131_072
        assert route["context_length"] == 131_072
        assert model_env[serve.OPENAI_KEY_ENV] == relay.token
        assert UPSTREAM_KEY not in model_env.values()
        assert relay.max_output_tokens == 8192
        status, _ = post(relay, "/v1/chat/completions", request, token=relay.token)
    assert status == 200
    payload = mock_upstream.calls[0]["payload"]
    assert payload["model"] == "custom-model"
    assert payload["max_tokens"] == 8192
    assert payload["tools"] == [
        {"type": "function", "function": {"name": "bash", "parameters": {}}}
    ]
    assert "reasoning_effort" not in payload
    assert "thinking" not in payload and "reasoning" not in payload
    assert not set(all_keys(payload)) & set(FORBIDDEN)
    assert "budget_tokens" not in set(all_keys(payload))


def test_custom_send_reasoning_effort_enabled(monkeypatch, mock_upstream):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.setenv("MODEL_NAME", "custom-model")
    monkeypatch.setenv(
        "MODEL_BASE_URL", f"http://127.0.0.1:{mock_upstream.server_port}/v1"
    )
    monkeypatch.setenv("MODEL_API_KEY", UPSTREAM_KEY)
    monkeypatch.setenv("SEND_REASONING_EFFORT", "1")
    monkeypatch.delenv("MODEL_MAX_TOKENS", raising=False)
    monkeypatch.delenv("MODEL_CONTEXT_LENGTH", raising=False)
    with serve.ModelRelay(profile="DESIGN") as relay:
        post(
            relay,
            "/v1/chat/completions",
            {"model": "custom-model", "messages": []},
            token=relay.token,
        )
    payload = mock_upstream.calls[0]["payload"]
    assert payload["reasoning_effort"] == "high"
    assert "max_tokens" not in payload


def test_blocked_calls_never_reach_upstream(monkeypatch, mock_upstream):
    env_for_neon(monkeypatch, mock_upstream.server_port)
    with serve.ModelRelay(profile="MEMO") as relay:
        assert post(relay, "/v1/chat/completions", {})[0] == 401
        assert post(relay, "/v1/chat/completions", {}, token="wrong")[0] == 401
        assert post(relay, "/v1/chat/completions", b"{", token=relay.token)[0] == 400
        assert post(relay, "/v1/chat/completions", [], token=relay.token)[0] == 400
        assert post(relay, "/other", {"model": MODEL}, token=relay.token)[0] == 404
        assert (
            post(relay, "/v1/messages", {"model": MODEL}, token=relay.token)[0] == 404
        )
        assert (
            post(
                relay,
                "/v1/chat/completions",
                b'{"model": "x", "messages": [], "temperature": NaN}',
                token=relay.token,
            )[0]
            == 400
        )
    assert mock_upstream.calls == []


def test_missing_upstream_is_a_local_error(monkeypatch, mock_upstream):
    env_for_neon(monkeypatch, mock_upstream.server_port)
    monkeypatch.delenv("MODEL_BASE_URL")
    with serve.ModelRelay(profile="MEMO") as relay:
        status, _ = post(
            relay,
            "/v1/chat/completions",
            {"model": MODEL, "messages": []},
            token=relay.token,
        )
    assert status == 502
    assert mock_upstream.calls == []


def test_anthropic_fixture(monkeypatch, mock_upstream):
    port = mock_upstream.server_port
    monkeypatch.setenv("MODEL_NAME", "claude-opus-5-5")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_KEY)
    monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("MODEL_API_KEY", OPENAI_KEY)
    monkeypatch.delenv("DESIGN_REASONING_EFFORT", raising=False)
    with serve.ModelRelay(profile="DESIGN") as relay:
        provider, model, model_env = serve.model_provider(relay)
        route = serve.summary_route(relay)
        config = serve.hermes_config(
            SimpleNamespace(workdir="/app", mcp_servers=[]),
            None,
            model,
            relay,
        )
        assert provider == "anthropic"
        assert model["providers"]["anthropic"]["context_length"] == 1_000_000
        assert model_env[serve.NATIVE_THINKING_ENV] == relay.url
        assert model_env["ANTHROPIC_BASE_URL"] == relay.url
        assert model_env["ANTHROPIC_API_KEY"] == relay.token
        assert model_env[serve.OPENAI_KEY_ENV] == relay.token
        assert ANTHROPIC_KEY not in json.dumps(config)
        assert ANTHROPIC_KEY not in model_env.values()
        assert OPENAI_KEY not in model_env.values()
        assert route["base_url"] == relay.url + "/v1"

        messages = {
            "model": "claude-opus-5-5",
            "max_tokens": 4096,
            "system": "You are Hermes.",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 1,
            "top_p": 0.9,
            "top_k": 5,
            "budget_tokens": 8000,
            "thinking": {"type": "enabled", "budget_tokens": 8000},
            "tool_choice": {"type": "any"},
            "tools": [
                {
                    "name": "bash",
                    "description": "Run",
                    "input_schema": {"type": "object"},
                },
                {"type": "web_search_20250305", "name": "web_search"},
            ],
        }
        status, _ = post(
            relay,
            "/v1/messages",
            messages,
            headers={
                "x-api-key": relay.token,
                "anthropic-version": "2023-06-01",
            },
        )
        assert status == 200
        native = mock_upstream.calls[-1]
        assert native["path"] == "/v1/messages"
        assert native["headers"]["x-api-key"] == ANTHROPIC_KEY
        assert native["headers"]["anthropic-version"] == "2023-06-01"
        assert relay.token not in json.dumps(native["headers"])
        body = native["payload"]
        assert body["model"] == "claude-opus-5-5"
        assert body["tools"] == [
            {
                "name": "bash",
                "description": "Run",
                "input_schema": {"type": "object"},
            }
        ]
        for field in ("temperature", "top_p", "top_k", "budget_tokens"):
            assert field not in set(all_keys(body))
        assert "thinking" not in body and "tool_choice" not in body
        assert body["system"] == [
            {
                "type": "text",
                "text": "You are Hermes.",
                "cache_control": {"type": "ephemeral"},
            }
        ]
        assert body["messages"] == [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "hi",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ]

        compression = {
            "model": "claude-opus-5-5",
            "messages": [
                {"role": "system", "content": "Summarize."},
                {"role": "user", "content": "long conversation"},
            ],
            "temperature": 0.3,
            "top_p": 0.9,
            "top_k": 3,
            "budget_tokens": 100,
            "tool_choice": "required",
            "reasoning_effort": "low",
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "bash", "parameters": {}},
                },
                {"type": "web_search_preview"},
            ],
        }
        status, _ = post(relay, "/v1/chat/completions", compression, token=relay.token)
        assert status == 200
        route_call = mock_upstream.calls[-1]
        assert route_call["path"] == "/v1/chat/completions"
        assert route_call["headers"]["authorization"] == f"Bearer {OPENAI_KEY}"
        body = route_call["payload"]
        assert body["reasoning_effort"] == "high"
        assert body["tools"] == [
            {
                "type": "function",
                "function": {"name": "bash", "parameters": {}},
            }
        ]
        for field in ("temperature", "top_p", "top_k", "budget_tokens"):
            assert field not in set(all_keys(body))
        assert "tool_choice" not in body
        assert body["messages"] == [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "Summarize.",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "long conversation",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
        ]


@pytest.mark.parametrize("kind", ["neon", "custom"])
def test_local_tool_schema_and_history_are_not_mutated(
    monkeypatch, mock_upstream, kind
):
    if kind == "neon":
        env_for_neon(monkeypatch, mock_upstream.server_port)
        model = MODEL
    else:
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        monkeypatch.setenv("MODEL_NAME", "custom-model")
        monkeypatch.setenv(
            "MODEL_BASE_URL",
            f"http://127.0.0.1:{mock_upstream.server_port}/v1",
        )
        monkeypatch.setenv("MODEL_API_KEY", UPSTREAM_KEY)
        monkeypatch.delenv("SEND_REASONING_EFFORT", raising=False)
        monkeypatch.setenv("MODEL_MAX_TOKENS", "8192")
        model = "custom-model"
    schema = {
        "type": "object",
        "properties": {
            "reasoning": {"type": "string"},
            "thinking": {"type": "boolean"},
            "temperature": {"type": "number"},
            "top_k": {"type": "integer"},
            "q": {"type": "string"},
        },
        "required": ["reasoning", "thinking", "temperature", "top_k", "q"],
    }
    tool = {
        "type": "function",
        "function": {
            "name": "memo_tool",
            "description": "Keep schema",
            "parameters": schema,
        },
    }
    arguments = json.dumps({"reasoning": "keep", "temperature": 20, "top_k": 3})
    request = {
        "model": model,
        "messages": [
            {"role": "user", "content": "look"},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "memo_tool",
                            "arguments": arguments,
                        },
                    }
                ],
            },
        ],
        "tools": [tool, {"type": "web_search_preview"}],
        "thinkingBudget": 100,
        "web_search_options": {},
        "google_search": {},
        "code_execution": {},
        "cache_control": {"type": "ephemeral"},
        "reasoning": {"effort": "low"},
        "thinking": {"type": "enabled"},
    }
    with serve.ModelRelay(profile="MEMO") as relay:
        status, _ = post(relay, "/v1/chat/completions", request, token=relay.token)
    assert status == 200
    payload = mock_upstream.calls[-1]["payload"]
    assert payload["tools"] == [tool]
    assert payload["tools"][0]["function"]["parameters"] == schema
    assert payload["messages"][1]["tool_calls"][0]["function"]["arguments"] == arguments
    assert not set(payload) & set(FORBIDDEN)
    assert "thinking" not in payload and "reasoning" not in payload


def test_anthropic_tool_schema_and_tool_use_input_are_not_mutated(
    monkeypatch, mock_upstream
):
    port = mock_upstream.server_port
    monkeypatch.setenv("MODEL_NAME", "claude-opus-5-5")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_KEY)
    monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("MODEL_API_KEY", OPENAI_KEY)
    monkeypatch.delenv("DESIGN_REASONING_EFFORT", raising=False)
    schema = {
        "type": "object",
        "properties": {
            "temperature": {"type": "number"},
            "top_k": {"type": "integer"},
            "city": {"type": "string"},
        },
        "required": ["temperature"],
    }
    tool_use_input = {"temperature": 20, "top_k": 3}
    tool = {
        "name": "weather",
        "description": "Weather",
        "input_schema": schema,
    }
    request = {
        "model": "claude-opus-5-5",
        "max_tokens": 1024,
        "messages": [
            {"role": "user", "content": "weather?"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "weather",
                        "input": tool_use_input,
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "sunny",
                    }
                ],
            },
        ],
        "tools": [tool, {"type": "web_search_20250305", "name": "web_search"}],
        "temperature": 0.5,
        "top_p": 0.9,
        "top_k": 5,
        "budget_tokens": 100,
        "thinking": {"type": "enabled", "budget_tokens": 100},
        "tool_choice": {"type": "any"},
    }
    with serve.ModelRelay(profile="DESIGN") as relay:
        status, _ = post(
            relay,
            "/v1/messages",
            request,
            headers={
                "x-api-key": relay.token,
                "anthropic-version": "2023-06-01",
            },
        )
    assert status == 200
    body = mock_upstream.calls[-1]["payload"]
    assert body["tools"] == [tool]
    assert body["tools"][0]["input_schema"] == schema
    assert body["messages"][1]["content"][0]["input"] == tool_use_input
    for field in (
        "temperature",
        "top_p",
        "top_k",
        "budget_tokens",
        "thinking",
        "tool_choice",
    ):
        assert field not in body


def test_submission_installs_thinking_patch():
    manifest = Path(__file__).resolve().parents[1] / "submission.yaml"
    assert "thinking_patch.py /opt/harness/hermes" in manifest.read_text()


class ScriptedUpstream(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(length))
        index = len(self.server.calls)
        self.server.calls.append({"path": self.path, "payload": payload})
        if self.server.gate is not None and index >= self.server.gated_from:
            self.server.arrived.set()
            self.server.gate.wait(timeout=5)
        step = self.server.script[min(index, len(self.server.script) - 1)]
        self.send_response(step.get("status", 200))
        if "chunks" in step:
            self.send_header(
                "Content-Type", step.get("content_type", "text/event-stream")
            )
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in step["chunks"]:
                self.wfile.write(chunk)
                self.wfile.flush()
        else:
            body = step.get("body", b"")
            if isinstance(body, str):
                body = body.encode()
            self.send_header(
                "Content-Type", step.get("content_type", "application/json")
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


@contextmanager
def scripted_upstream(script, gate=None, gated_from=0):
    server = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedUpstream)
    server.calls = []
    server.script = list(script)
    server.gate = gate
    server.gated_from = gated_from
    server.arrived = threading.Event()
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


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def openai_sse(*events, done=True):
    data = b"".join(
        b"data: " + json.dumps(event).encode() + b"\n\n" for event in events
    )
    return data + (b"data: [DONE]\n\n" if done else b"")


def sse_payloads(body):
    events = []
    for line in body.splitlines():
        if line.startswith(b"data:"):
            value = line[5:].strip()
            if value != b"[DONE]":
                events.append(json.loads(value))
    return events


def streamed_tool_calls(events):
    calls = {}
    for event in events:
        for choice in event.get("choices") or []:
            for call in (choice.get("delta") or {}).get("tool_calls") or []:
                entry = calls.setdefault(
                    call.get("index", 0),
                    {"id": "", "name": "", "arguments": ""},
                )
                if call.get("id"):
                    entry["id"] = call["id"]
                function = call.get("function") or {}
                entry["name"] += function.get("name") or ""
                entry["arguments"] += function.get("arguments") or ""
    return calls


@pytest.mark.parametrize(
    "tail_choices",
    [[], [{"index": 0, "delta": {}, "finish_reason": None}]],
)
def test_usage_only_tail_after_finish_reason_is_one_response(monkeypatch, tail_choices):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    events = [
        {
            "id": "c1",
            "choices": [
                {"index": 0, "delta": {"content": "hel"}, "finish_reason": None}
            ],
        },
        {
            "id": "c1",
            "choices": [
                {"index": 0, "delta": {"content": "lo"}, "finish_reason": "stop"}
            ],
        },
        {
            "id": "c1",
            "choices": tail_choices,
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        },
    ]
    complete = openai_sse(*events)
    with scripted_upstream([{"status": 200, "chunks": [complete]}]) as upstream_server:
        env_for_neon(monkeypatch, upstream_server.server_port)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, body = post(
                relay,
                "/v1/chat/completions",
                {"model": MODEL, "messages": [], "stream": True},
                token=relay.token,
            )
    assert status == 200
    assert body == complete
    assert len(upstream_server.calls) == 1
    assert clock.sleeps == []
    payload = upstream_server.calls[0]["payload"]
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}
    delivered = sse_payloads(body)
    assert len([e for e in delivered if e.get("usage")]) == 1
    finishes = [
        choice["finish_reason"]
        for event in delivered
        for choice in event.get("choices") or []
        if choice.get("finish_reason")
    ]
    assert finishes == ["stop"]


def test_truncated_stream_is_discarded_and_retried_for_one_tool_call(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    partial = openai_sse(
        {
            "id": "bad",
            "choices": [
                {"index": 0, "delta": {"content": "PARTIAL"}, "finish_reason": None}
            ],
        },
        {
            "id": "bad",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_bad",
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "arguments": '{"command":"p',
                                },
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        done=False,
    )
    complete = openai_sse(
        {
            "id": "good",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_ok",
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "arguments": '{"command":"ok"}',
                                },
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "good",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        },
        {
            "id": "good",
            "choices": [],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        },
    )
    with scripted_upstream(
        [
            {"status": 200, "chunks": [partial]},
            {"status": 200, "chunks": [complete]},
        ]
    ) as upstream_server:
        env_for_neon(monkeypatch, upstream_server.server_port)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, body = post(
                relay,
                "/v1/chat/completions",
                {"model": MODEL, "messages": [], "stream": True},
                token=relay.token,
            )
    assert status == 200
    assert body == complete
    assert b"PARTIAL" not in body and b"call_bad" not in body
    assert len(upstream_server.calls) == 2
    assert clock.sleeps == [2]
    assert all(
        call["payload"]["stream"] is True
        and call["payload"]["stream_options"] == {"include_usage": True}
        for call in upstream_server.calls
    )
    delivered = sse_payloads(body)
    calls = streamed_tool_calls(delivered)
    assert len(calls) == 1
    assert calls[0] == {
        "id": "call_ok",
        "name": "bash",
        "arguments": '{"command":"ok"}',
    }
    assert len([event for event in delivered if event.get("usage")]) == 1


def test_four_transient_failures_use_exact_retry_delays(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    script = [
        {"status": 429, "body": b'{"error":{"message":"rate limited"}}'},
        {"status": 503, "body": b'{"error":{"message":"unavailable"}}'},
        {"status": 500, "body": b'{"error":{"message":"server error"}}'},
        {"status": 502, "body": b'{"error":{"message":"bad gateway"}}'},
    ]
    with scripted_upstream(script) as upstream_server:
        env_for_neon(monkeypatch, upstream_server.server_port)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, body = post(
                relay,
                "/v1/chat/completions",
                {"model": MODEL, "messages": [], "stream": True},
                token=relay.token,
            )
    assert status == 502
    error = json.loads(body)
    assert error["error"]["message"]
    assert len(upstream_server.calls) == 4
    assert clock.sleeps == [2, 6, 18]
    assert upstream_server.calls[0]["payload"]["stream"] is True
    assert upstream_server.calls[0]["payload"]["stream_options"] == {
        "include_usage": True
    }


def test_bad_request_is_never_retried(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    rejected = b'{"error":{"message":"invalid request"}}'
    with scripted_upstream([{"status": 400, "body": rejected}]) as upstream_server:
        env_for_neon(monkeypatch, upstream_server.server_port)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, body = post(
                relay,
                "/v1/chat/completions",
                {"model": MODEL, "messages": [], "stream": True},
                token=relay.token,
            )
    assert status == 400
    assert body == rejected
    assert len(upstream_server.calls) == 1
    assert clock.sleeps == []


def test_exhausted_incomplete_streams_return_controlled_failure(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    partial = openai_sse(
        {
            "id": "cut",
            "choices": [
                {"index": 0, "delta": {"content": "cut off"}, "finish_reason": None}
            ],
        },
        done=False,
    )
    with scripted_upstream(
        [{"status": 200, "chunks": [partial]}] * 4
    ) as upstream_server:
        env_for_neon(monkeypatch, upstream_server.server_port)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, body = post(
                relay,
                "/v1/chat/completions",
                {"model": MODEL, "messages": [], "stream": True},
                token=relay.token,
            )
    assert status == 502
    assert b"cut off" not in body
    assert json.loads(body)["error"]["message"]
    assert len(upstream_server.calls) == 4
    assert clock.sleeps == [2, 6, 18]


def test_retries_stop_when_deadline_would_be_exceeded(monkeypatch):
    clock = FakeClock(start=0.0)
    monkeypatch.setattr(serve, "time", clock)
    monkeypatch.setattr(serve, "REQUEST_TIMEOUT_SEC", 10)
    with scripted_upstream(
        [{"status": 503, "body": b'{"error":{"message":"unavailable"}}'}] * 4
    ) as upstream_server:
        env_for_neon(monkeypatch, upstream_server.server_port)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, _ = post(
                relay,
                "/v1/chat/completions",
                {"model": MODEL, "messages": [], "stream": True},
                token=relay.token,
            )
    assert status == 502
    assert len(upstream_server.calls) == 3
    assert clock.sleeps == [2, 6]


@pytest.mark.parametrize("model", [MODEL, "custom-model"])
def test_streaming_request_forces_stream_and_include_usage(monkeypatch, model):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    complete = openai_sse(
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"total_tokens": 1}},
    )
    with scripted_upstream([{"status": 200, "chunks": [complete]}]) as srv:
        env_for_neon(monkeypatch, srv.server_port, model=model)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, _ = post(
                relay,
                "/v1/chat/completions",
                {
                    "model": model,
                    "messages": [],
                    "stream": True,
                    "stream_options": {"continuous_usage_stats": True},
                },
                token=relay.token,
            )
    assert status == 200
    payload = srv.calls[0]["payload"]
    assert payload["stream"] is True
    assert payload["stream_options"] == {
        "continuous_usage_stats": True,
        "include_usage": True,
    }


@pytest.mark.parametrize("stream", [False, None])
def test_non_streaming_request_keeps_json_contract(monkeypatch, stream):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    reply = b'{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'
    request = {"model": MODEL, "messages": []}
    if stream is not None:
        request["stream"] = stream
    with scripted_upstream([{"status": 200, "body": reply}]) as srv:
        env_for_neon(monkeypatch, srv.server_port)
        with serve.ModelRelay(profile="MEMO") as relay:
            status, body = post(
                relay,
                "/v1/chat/completions",
                request,
                token=relay.token,
            )
    assert status == 200
    assert body == reply
    assert srv.calls[0]["payload"].get("stream") is not True
    assert "stream_options" not in srv.calls[0]["payload"]


def env_for_anthropic(monkeypatch, port):
    monkeypatch.setenv("MODEL_NAME", "claude-opus-5-5")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANTHROPIC_KEY)
    monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("MODEL_API_KEY", OPENAI_KEY)
    monkeypatch.delenv("DESIGN_REASONING_EFFORT", raising=False)


def anthropic_sse(*events):
    return b"".join(
        b"event: "
        + event["type"].encode()
        + b"\ndata: "
        + json.dumps(event).encode()
        + b"\n\n"
        for event in events
    )


def anthropic_complete_stream():
    return anthropic_sse(
        {
            "type": "message_start",
            "message": {
                "id": "m1",
                "role": "assistant",
                "content": [],
                "usage": {"input_tokens": 3, "output_tokens": 0},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "hi"},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        },
        {"type": "message_stop"},
    )


def test_anthropic_stream_is_forwarded_intact(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    complete = anthropic_complete_stream()
    with scripted_upstream([{"status": 200, "chunks": [complete]}]) as srv:
        env_for_anthropic(monkeypatch, srv.server_port)
        with serve.ModelRelay(profile="DESIGN") as relay:
            status, body = post(
                relay,
                "/v1/messages",
                {
                    "model": "claude-opus-5-5",
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
                headers={
                    "x-api-key": relay.token,
                    "anthropic-version": "2023-06-01",
                },
            )
    assert status == 200
    assert body == complete
    assert len(srv.calls) == 1
    assert clock.sleeps == []


def test_anthropic_stream_error_is_retried(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(serve, "time", clock)
    partial = anthropic_sse(
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "PARTIAL"},
        },
        {
            "type": "error",
            "error": {"type": "overloaded_error", "message": "busy"},
        },
    )
    complete = anthropic_complete_stream()
    with scripted_upstream(
        [
            {"status": 200, "chunks": [partial]},
            {"status": 200, "chunks": [complete]},
        ]
    ) as srv:
        env_for_anthropic(monkeypatch, srv.server_port)
        with serve.ModelRelay(profile="DESIGN") as relay:
            status, body = post(
                relay,
                "/v1/messages",
                {
                    "model": "claude-opus-5-5",
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
                headers={
                    "x-api-key": relay.token,
                    "anthropic-version": "2023-06-01",
                },
            )
    assert status == 200
    assert body == complete
    assert b"PARTIAL" not in body
    assert len(srv.calls) == 2
    assert clock.sleeps == [2]


class UsageSession:
    """Session double recording the usage reported by the model relay."""

    def __init__(self):
        self.calls = []
        self.instruction = "solve it"
        self.workdir = "/app"
        self.mcp_servers = []
        self.final_message = ""

    def time_left(self):
        return 30

    async def usage(self, model, **fields):
        self.calls.append((model, fields))


def post_url(url, payload, key):
    parts = urlsplit(url)
    with closing(HTTPConnection(parts.hostname, parts.port, timeout=5)) as client:
        client.request(
            "POST",
            parts.path,
            json.dumps(payload).encode(),
            {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        with client.getresponse() as response:
            return response.status, response.read()


def usage_reply(prompt=0, completion=0, **extra):
    usage = {"prompt_tokens": prompt, "completion_tokens": completion, **extra}
    return json.dumps({"choices": [], "usage": usage}).encode()


@pytest.mark.parametrize("stream", [False, True])
def test_openai_usage_counts_prompt_with_cached_and_completion_with_reasoning(
    monkeypatch, stream
):
    usage = {
        "prompt_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 40},
        "completion_tokens": 20,
        "completion_tokens_details": {"reasoning_tokens": 5},
        "total_tokens": 120,
    }
    if stream:
        body = openai_sse(
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        )
        step = {"status": 200, "chunks": [body]}
    else:
        body = json.dumps({"choices": [], "usage": usage}).encode()
        step = {"status": 200, "body": body}
    with scripted_upstream([step]) as srv:
        env_for_neon(monkeypatch, srv.server_port)

        async def scenario():
            session = UsageSession()
            with serve.ModelRelay(session, profile="MEMO") as relay:
                status, _ = await asyncio.to_thread(
                    post,
                    relay,
                    "/v1/chat/completions",
                    {"model": MODEL, "messages": [], "stream": stream},
                    token=relay.token,
                )
                return status, relay.ledger.total, session.calls

        status, total, calls = asyncio.run(scenario())
    assert status == 200
    assert total == 120
    assert calls == [
        (
            MODEL,
            {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 40},
        )
    ]


@pytest.mark.parametrize("stream", [False, True])
def test_anthropic_usage_adds_input_cache_read_cache_creation_and_output(
    monkeypatch, stream
):
    usage = {
        "input_tokens": 100,
        "cache_read_input_tokens": 40,
        "cache_creation_input_tokens": 10,
        "output_tokens": 20,
    }
    if stream:
        body = anthropic_sse(
            {
                "type": "message_start",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "content": [],
                    "usage": {**usage, "output_tokens": 1},
                },
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hi"},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 20},
            },
            {"type": "message_stop"},
        )
        step = {"status": 200, "chunks": [body]}
    else:
        body = json.dumps({"content": [], "usage": usage}).encode()
        step = {"status": 200, "body": body}
    with scripted_upstream([step]) as srv:
        env_for_anthropic(monkeypatch, srv.server_port)

        async def scenario():
            session = UsageSession()
            with serve.ModelRelay(session, profile="DESIGN") as relay:
                status, _ = await asyncio.to_thread(
                    post,
                    relay,
                    "/v1/messages",
                    {
                        "model": "claude-opus-5-5",
                        "max_tokens": 1024,
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": stream,
                    },
                    headers={
                        "x-api-key": relay.token,
                        "anthropic-version": "2023-06-01",
                    },
                )
                return status, relay.ledger.total, session.calls

        status, total, calls = asyncio.run(scenario())
    assert status == 200
    assert total == 170
    assert calls == [
        (
            "claude-opus-5-5",
            {"input_tokens": 150, "output_tokens": 20, "cache_read_tokens": 40},
        )
    ]


def test_simultaneous_requests_near_the_cap_prevent_oversubscription(monkeypatch):
    gate = threading.Event()
    script = [
        {"status": 200, "body": usage_reply(54_999_999)},
        {"status": 200, "body": usage_reply(10)},
        {"status": 200, "body": usage_reply(10)},
    ]
    with scripted_upstream(script, gate=gate, gated_from=1) as srv:
        env_for_neon(monkeypatch, srv.server_port)

        async def scenario():
            session = UsageSession()
            with serve.ModelRelay(session, profile="MEMO") as relay:
                request = {"model": MODEL, "messages": []}
                status, _ = await asyncio.to_thread(
                    post, relay, "/v1/chat/completions", request, token=relay.token
                )
                assert status == 200
                assert relay.ledger.total == 54_999_999
                first = asyncio.create_task(
                    asyncio.to_thread(
                        post, relay, "/v1/chat/completions", request, token=relay.token
                    )
                )
                assert await asyncio.to_thread(srv.arrived.wait, 5)
                second_status, _ = await asyncio.to_thread(
                    post, relay, "/v1/chat/completions", request, token=relay.token
                )
                gate.set()
                first_status, _ = await first
                return second_status, first_status, relay.ledger.total, session.calls

        second_status, first_status, total, calls = asyncio.run(scenario())
    assert second_status == 403
    assert first_status == 200
    assert len(srv.calls) == 2
    assert total == 55_000_009
    assert len(calls) == 2


def test_exploration_brake_preserves_repair_path_and_hard_brake_blocks_all(monkeypatch):
    script = [
        {"status": 200, "body": usage_reply(54_999_999)},
        {"status": 200, "body": usage_reply(1)},
        {"status": 200, "body": usage_reply(32_999_999)},
        {"status": 200, "body": usage_reply(1)},
    ]
    with scripted_upstream(script) as srv:
        env_for_neon(monkeypatch, srv.server_port)

        async def scenario():
            session = UsageSession()
            with serve.ModelRelay(session, profile="MEMO") as relay:
                request = {"model": MODEL, "messages": []}

                async def call():
                    return await asyncio.to_thread(
                        post, relay, "/v1/chat/completions", request, token=relay.token
                    )

                assert (await call())[0] == 200
                assert relay.ledger.total == 54_999_999
                assert (await call())[0] == 200
                assert relay.ledger.total == 55_000_000
                assert (await call())[0] == 403
                assert len(srv.calls) == 2
                relay.ledger.exploration = False
                assert (await call())[0] == 200
                assert relay.ledger.total == 87_999_999
                assert (await call())[0] == 200
                assert relay.ledger.total == 88_000_000
                assert (await call())[0] == 403
                assert len(srv.calls) == 4
                return session.calls

        calls = asyncio.run(scenario())
    assert len(calls) == 4


def test_missing_usage_charges_a_conservative_reservation(monkeypatch):
    reply = b'{"choices":[{"message":{"content":"ok"}}]}'
    with scripted_upstream([{"status": 200, "body": reply}]) as srv:
        env_for_neon(monkeypatch, srv.server_port)

        async def scenario():
            session = UsageSession()
            with serve.ModelRelay(session, profile="MEMO") as relay:
                status, _ = await asyncio.to_thread(
                    post,
                    relay,
                    "/v1/chat/completions",
                    {"model": MODEL, "messages": []},
                    token=relay.token,
                )
                return status, relay.ledger.total, relay.ledger.reserved, session.calls

        status, total, reserved, calls = asyncio.run(scenario())
    assert status == 200
    assert reserved == 0
    assert total >= serve.NEON_MAX_OUTPUT
    assert calls == []


def test_solve_does_not_charge_reported_usage_from_the_result_event(monkeypatch):
    reply = usage_reply(100, 20)
    with scripted_upstream([{"status": 200, "body": reply}]) as srv:
        env_for_neon(monkeypatch, srv.server_port)

        async def fake_run_process(argv, session, *, env, cwd, on_line, **kwargs):
            config = json.loads((Path(cwd) / "config.yaml").read_text())
            base = config["providers"][serve.OPENAI_PROVIDER]["base_url"]
            status, _ = await asyncio.to_thread(
                post_url,
                base + "/chat/completions",
                {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
                env[serve.OPENAI_KEY_ENV],
            )
            assert status == 200
            await on_line(
                json.dumps(
                    {
                        "type": "result",
                        "text": "done",
                        "tokens": {"input": 500, "output": 500},
                    }
                ).encode()
            )
            return SimpleNamespace(code=0)

        monkeypatch.setattr(serve.taskbridge, "run_process", fake_run_process)
        session = UsageSession()
        assert asyncio.run(serve.solve(session)) == "done"
    assert session.calls == [
        (MODEL, {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 0})
    ]
