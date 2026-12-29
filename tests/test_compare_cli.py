"""Exercise the evaluation CLI using synthetic PLE result files."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

CLI = Path(__file__).resolve().parents[1] / "tools" / "compare_runs.py"


def evaluation():
    return {
        "model": "gemini-4-neon",
        "judge_model": "test-judge",
        "tasks_repo": "example/tasks",
        "tasks_revision": "a" * 40,
        "complete": True,
        "unmeasured": [],
        "tasks": [
            {
                "id": task,
                "score": 0.5,
                "measured": True,
                "seconds": 3,
                "tokens": {"input": 20, "cache": 10, "output": 5},
            }
            for task in ("memo", "drawing")
        ],
    }


def invoke(tmp_path, candidate, *flags):
    baseline = tmp_path / "baseline" / "results.json"
    current = tmp_path / "candidate" / "results.json"
    baseline.parent.mkdir()
    current.parent.mkdir()
    baseline.write_text(json.dumps(evaluation()))
    current.write_text(candidate)
    return subprocess.run(
        [sys.executable, CLI, baseline, current, *flags],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "score,flags,expected",
    [
        (0.25, [], 0),
        (0.25, ["--fail-on-drop"], 1),
        (0.50, ["--fail-on-drop"], 0),
        (0.75, ["--fail-on-drop"], 0),
    ],
)
def test_exit_status_and_report(tmp_path, score, flags, expected):
    candidate = evaluation()
    candidate["tasks"][0]["score"] = score
    result = invoke(tmp_path, json.dumps(candidate), *flags)
    assert result.returncode == expected, result.stderr
    assert json.loads(result.stdout)["delta"] == (score - 0.5) / 2


def test_missing_telemetry_keeps_paired_scores(tmp_path):
    candidate = evaluation()
    candidate["tasks"].reverse()
    candidate["tasks"][0].update(score=0.75, seconds=None)
    candidate["tasks"][1].update(score=0.25, tokens={"input": 10})
    result = invoke(tmp_path, json.dumps(candidate), "--fail-on-drop")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["task_deltas"] == {"memo": -0.25, "drawing": 0.25}
    assert report["baseline"]["tokens"] == 50
    assert report["baseline"]["task_seconds"] == 6
    assert report["candidate"]["tokens"] is None
    assert report["candidate"]["task_seconds"] is None


@pytest.mark.parametrize(
    "candidate",
    [
        "{",
        json.dumps(evaluation() | {"complete": False}),
        json.dumps(evaluation() | {"unmeasured": ["memo"]}),
        json.dumps(evaluation() | {"tasks": evaluation()["tasks"][:1]}),
    ],
    ids=["malformed", "incomplete", "unmeasured", "different-task-set"],
)
def test_invalid_runs_exit_with_usage_error(tmp_path, candidate):
    result = invoke(tmp_path, candidate, "--fail-on-drop")
    assert result.returncode == 2
    assert "error:" in result.stderr
    assert "Traceback" not in result.stderr
    assert not result.stdout
