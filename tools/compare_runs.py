"""Compare two complete PLE results.json files, pairing tasks by ID."""

import argparse
import json
import math
from pathlib import Path
from statistics import mean


def number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def summarize(run):
    rows = run["tasks"]
    if not rows or run["complete"] is not True or run.get("unmeasured"):
        raise ValueError("Incomplete evaluation")
    scores = {}
    seconds, tokens = [], []
    for row in rows:
        key, score = row["id"], row["score"]
        if not isinstance(key, str) or not key.strip() or key in scores:
            raise ValueError("Invalid or duplicate task ID")
        if row["measured"] is not True or not number(score) or score > 1:
            raise ValueError(f"Invalid measurement for {key}")
        scores[key] = score
        if number(row.get("seconds")):
            seconds.append(row["seconds"])
        usage = row.get("tokens") or {}
        if all(
            type(usage.get(k)) is int and usage[k] >= 0 for k in ("input", "output")
        ):
            tokens.append(usage["input"] + usage["output"])
    return scores, {
        "mean_score": mean(scores.values()),
        "task_seconds": sum(seconds) if len(seconds) == len(rows) else None,
        "tokens": sum(tokens) if len(tokens) == len(rows) else None,
    }


def compare(base, candidate):
    for field in (
        "model",
        "judge_model",
        "model_base_url",
        "tasks_repo",
        "tasks_revision",
        "tasks_dir",
    ):
        if base.get(field) != candidate.get(field) or (
            field in ("model", "judge_model")
            and (not isinstance(base.get(field), str) or not base[field].strip())
        ):
            raise ValueError(f"Incompatible {field}")
    if not base.get("tasks_dir") and not (
        base.get("tasks_repo") and base.get("tasks_revision")
    ):
        raise ValueError("Missing dataset revision or local task directory")
    before, b = summarize(base)
    after, c = summarize(candidate)
    if before.keys() != after.keys():
        raise ValueError("Different task sets")
    return {
        "baseline": b,
        "candidate": c,
        "delta": c["mean_score"] - b["mean_score"],
        "task_deltas": {k: after[k] - before[k] for k in sorted(before)},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--fail-on-drop", action="store_true")
    args = parser.parse_args()
    try:
        result = compare(
            *(json.loads(p.read_text()) for p in (args.baseline, args.candidate))
        )
    except (
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        ValueError,
        OverflowError,
    ) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
    return int(args.fail_on_drop and result["delta"] < 0)


if __name__ == "__main__":
    raise SystemExit(main())
