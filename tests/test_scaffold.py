import asyncio
from types import SimpleNamespace

import pytest

import serve
from tools.compare_runs import compare


def test_neon_config(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("MEMO_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("DESIGN_REASONING_EFFORT", raising=False)
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    monkeypatch.setenv("MODEL_BASE_URL", "http://localhost:4000/v1")
    monkeypatch.setenv("MODEL_API_KEY", "fake-secret")
    with serve.ModelRelay(profile="MEMO") as relay:
        provider, model, env = serve.model_provider(relay)
        cfg = serve.hermes_config(
            SimpleNamespace(workdir="/app", mcp_servers=[]), None, model, relay
        )
        base_url = cfg["providers"][provider]["base_url"]
        assert base_url == cfg["auxiliary"]["compression"]["base_url"]
        assert base_url == relay.url + "/v1"
        assert base_url.startswith("http://127.0.0.1:")
        assert env[serve.OPENAI_KEY_ENV] == relay.token
        assert "fake-secret" not in str(cfg) and "fake-secret" not in str(env)
        assert cfg["model"]["context_length"] == 512_000
        assert cfg["providers"][provider]["context_length"] == 512_000
        assert cfg["auxiliary"]["compression"]["context_length"] == 512_000
        assert cfg["agent"]["reasoning_effort"] == "medium"
        assert serve.NATIVE_THINKING_ENV not in env
        assert "vision" in cfg["agent"]["disabled_toolsets"]


def test_event_stream():
    session = SimpleNamespace(final_message="")
    events = serve.Events(session)
    for line in [
        b"bad",
        b'{"type":"text","text":"old"}',
        b'{"type":"tool_result"}',
        b'{"type":"text","text":"partial"}',
        b'{"type":"result","text":"done"}',
    ]:
        asyncio.run(events.on_line(line))
    assert session.final_message == "partial"
    assert events.answer == "done"


def run():
    return {
        "model": "neon",
        "judge_model": "judge",
        "tasks_repo": "example/tasks",
        "tasks_revision": "abc",
        "complete": True,
        "tasks": [
            {
                "id": k,
                "score": v,
                "measured": True,
                "seconds": 2,
                "tokens": {"input": 10, "cache": 8, "output": 5},
            }
            for k, v in [("a", 0.25), ("b", 0.5)]
        ],
    }


def test_compare():
    candidate = run()
    candidate["tasks"].reverse()
    candidate["tasks"][0].update(score=1, tokens=None)
    report = compare(run(), candidate)
    assert report["delta"] == 0.25
    assert report["task_deltas"] == {"a": 0, "b": 0.5}
    assert report["baseline"] == {"mean_score": 0.375, "tokens": 30, "task_seconds": 4}
    assert report["candidate"]["tokens"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"model": "x"},
        {"model_base_url": "http://example.invalid"},
        {"judge_model": "x"},
        {"complete": False},
        {"tasks_revision": "x"},
    ],
)
def test_incompatible(change):
    with pytest.raises(ValueError):
        compare(run(), run() | change)


@pytest.mark.parametrize(
    "change",
    [
        {"id": "a"},
        {"id": "c"},
        {"score": float("nan")},
        {"score": 2},
        {"measured": False},
    ],
)
def test_bad_row(change):
    candidate = run()
    candidate["tasks"][1].update(change)
    with pytest.raises(ValueError):
        compare(run(), candidate)


def test_unidentified_dataset():
    missing = run() | {"tasks_revision": None}
    with pytest.raises(ValueError, match="Missing dataset"):
        compare(missing, missing)
    local = missing | {"tasks_dir": "/tmp/frozen-tasks"}
    assert compare(local, local)["delta"] == 0
