"""Exercise the local proxy with HTTP on ephemeral loopback ports only."""

import json
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from tools.local_neon_proxy import create_server

PROXY_KEY = "fake-local-bearer"
DEV_KEY = "fake-upstream-bearer"
MODEL = "gemini-4-neon"
PATH = "/v1/chat/completions"
MESSAGES = [{"role": "user", "content": "Reply OK"}]
FIRST_EVENT = b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
LAST_EVENTS = b'data: {"choices":[],"usage":{"total_tokens":7}}\n\ndata: [DONE]\n\n'


class Upstream(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers, payload))
        self.send_response(self.server.status)
        stream = payload.get("stream")
        self.send_header(
            "Content-Type", "text/event-stream" if stream else "application/json"
        )
        self.end_headers()
        if self.server.status != 200:
            # Deliberately echo a sensitive value to test error sanitization.
            error = {
                "error": {"message": f"unsupported max_completion_tokens {DEV_KEY}"}
            }
            self.wfile.write(json.dumps(error).encode())
        elif stream:
            self.wfile.write(FIRST_EVENT)
            self.wfile.flush()
            if self.server.release.wait(10):
                self.wfile.write(LAST_EVENTS)
        else:
            self.wfile.write(b'{"choices":[{"message":{"content":"OK"}}]}')


@contextmanager
def serving(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def upstream(tmp_path, capfd):
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Upstream)) as mock:
        mock.calls = []
        mock.status = 200
        mock.release = Event()
        env = tmp_path / "local.env"
        env.write_text(
            f"MODEL_PROXY_KEY={PROXY_KEY}\nDEV_API_KEY={DEV_KEY}\n"
            f"DEV_BASE_URL=http://127.0.0.1:{mock.server_port}/v1\nDEV_MODEL=dev-chat\n"
        )
        with serving(create_server(env, port=0)) as proxy:
            mock.proxy_address = proxy.server_address
            try:
                yield mock
            finally:
                mock.release.set()
    out, err = capfd.readouterr()
    for key in (PROXY_KEY, DEV_KEY, "invalid-bearer"):
        assert key not in out + err


@contextmanager
def request(upstream, model=MODEL, auth=f"Bearer {PROXY_KEY}", **options):
    headers = {"Content-Type": "application/json", "X-Api-Key": PROXY_KEY}
    if auth:
        headers["Authorization"] = auth
    body = json.dumps({"model": model, "messages": MESSAGES, **options})
    with closing(HTTPConnection(*upstream.proxy_address, timeout=5)) as client:
        client.request("POST", PATH, body, headers)
        with client.getresponse() as response:
            yield response


@pytest.mark.parametrize("alias", [MODEL, "google-cloud/" + MODEL])
def test_model_mapping_and_credentials(upstream, alias):
    with request(
        upstream,
        model=alias,
        reasoning_effort="high",
        reasoning={"effort": "high"},
        thinking={"type": "enabled"},
        thinkingBudget=256,
        max_tokens=512,
    ) as response:
        assert response.status == 200
        assert json.load(response)["choices"][0]["message"]["content"] == "OK"
    [(path, headers, payload)] = upstream.calls
    assert path == PATH
    assert headers.get_all("Authorization") == [f"Bearer {DEV_KEY}"]
    assert PROXY_KEY not in str(headers)
    assert payload == {"model": "dev-chat", "messages": MESSAGES, "max_tokens": 512}


@pytest.mark.parametrize(
    "auth,model,status",
    [
        (None, MODEL, 401),
        ("Bearer invalid-bearer", MODEL, 401),
        (f"Basic {PROXY_KEY}", MODEL, 401),
        (f"Bearer {PROXY_KEY}", "dev-chat", 403),
    ],
)
def test_rejected_locally(upstream, auth, model, status):
    with request(upstream, model=model, auth=auth) as response:
        assert response.status == status
    assert upstream.calls == []


def test_incremental_sse(upstream):
    with request(
        upstream, stream=True, stream_options={"include_usage": True}
    ) as response:
        assert response.status == 200
        assert response.headers.get_content_type() == "text/event-stream"
        # The upstream cannot finish until the first event reaches the client.
        assert response.read(len(FIRST_EVENT)) == FIRST_EVENT
        upstream.release.set()
        assert response.read() == LAST_EVENTS
    assert upstream.calls[0][2]["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("status", [400, 429, 503])
def test_provider_errors(upstream, status):
    upstream.status = status
    with request(upstream, max_completion_tokens=512) as response:
        assert response.status == status
        body = response.read().decode()
        assert DEV_KEY not in body and PROXY_KEY not in body
        if status == 400:
            assert "max_completion_tokens" in body
    assert len(upstream.calls) == 1


def test_invalid_requests_never_reach_provider(upstream):
    headers = {
        "Authorization": f"Bearer {PROXY_KEY}",
        "Content-Type": "application/json",
    }
    for target, body, status in [
        (PATH, b"{", 400),
        (PATH, b"[]", 400),
        (PATH, b"{}", 403),
        (PATH + "?debug=" + PROXY_KEY, b"{}", 404),
    ]:
        with closing(HTTPConnection(*upstream.proxy_address, timeout=5)) as client:
            client.request("POST", target, body, headers)
            with client.getresponse() as response:
                assert response.status == status
                assert PROXY_KEY.encode() not in response.read()
    assert upstream.calls == []


@pytest.mark.parametrize(
    "setting",
    [
        "DEV_BASE_URL=http://remote.example/v1",
        "DEV_BASE_URL=https://example.org/v1?token=private-token",
        "DEV_BASE_URL=https://user:private-token@example.org/v1",
        "DEV_BASE_URL=https://example.org:private-token/v1",
        "DEV_BASE_URL=https://example.org/v1/chat/completions",
        "MODEL_PROXY_KEY=",
        f"MODEL_PROXY_KEY={DEV_KEY}",
        "DEV_API_KEY=",
        "DEV_MODEL=",
        "SEND_REASONING_EFFORT=yes",
    ],
)
def test_invalid_settings_fail_before_bind(tmp_path, setting):
    env = tmp_path / "local.env"
    values = {
        "MODEL_PROXY_KEY": PROXY_KEY,
        "DEV_API_KEY": DEV_KEY,
        "DEV_BASE_URL": "https://example.org/v1",
        "DEV_MODEL": "mock",
    }
    name, value = setting.split("=", 1)
    values[name] = value
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    with pytest.raises(ValueError) as error:
        create_server(env, port=0)
    for secret in (PROXY_KEY, DEV_KEY, "private-token"):
        assert secret not in str(error.value)


def test_opt_in_effort_and_literal_settings(tmp_path, upstream):
    env = tmp_path / "effort.env"
    env.write_text(
        f"# Literal values\nMODEL_PROXY_KEY='{PROXY_KEY}'\nDEV_API_KEY={DEV_KEY}\n"
        f'DEV_BASE_URL="http://127.0.0.1:{upstream.server_port}"\n'
        "DEV_MODEL=chat\nSEND_REASONING_EFFORT=1\n"
    )
    with serving(create_server(env, port=0)) as proxy:
        assert proxy.server_address[0] == "127.0.0.1"
        assert PROXY_KEY not in repr(proxy.settings)
        assert DEV_KEY not in repr(proxy.settings)
        upstream.proxy_address = proxy.server_address
        with request(upstream, reasoning_effort="medium", thinkingBudget=5) as response:
            assert response.status == 200
    [(path, _, payload)] = upstream.calls
    assert path == PATH
    assert payload == {
        "model": "chat",
        "messages": MESSAGES,
        "reasoning_effort": "medium",
    }
