# Dekpan Harness

This is the A0 scaffold for [PLE](https://github.com/google-research/ple). It launches a Hermes process for each task and declares `google-cloud/gemini-4-neon` in `submission.yaml`. The local task relay carries shell, file and MCP operations. Model calls still use the configured endpoint directly.

The production target is **v2.1-final-locked**. The model relay, streaming policy, token brakes, digest, verification and focused repair are tracked in the [implementation issues](https://github.com/maziazi-labs/dekpan-harness/issues). The first measured dev score belongs in [#3](https://github.com/maziazi-labs/dekpan-harness/issues/3).

## Run the offline checks

Use Python 3.12 and uv. Keep the official kit beside this checkout. If `../ple` already exists, verify its revision with `git -C ../ple rev-parse HEAD`. CI uses the revision below.

```sh
# From dekpan-harness, only when ../ple is absent
git clone https://github.com/google-research/ple ../ple
git -C ../ple checkout --detach 40357c967e22240509792623c54ffd4a61e044d3
```

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run python tools/validate_ple_repo.py
uv run pytest -v
```

The validator calls the official kit's submission parser. Tests exercise the provider config, stream events, a substitute Hermes process with the real loopback task relay, and paired evaluation reports. They need local sockets and no API keys. The live model contract, container build and grader require separate checks.

## Work through the milestones

| Milestone | Issues | Exit evidence |
| --- | --- | --- |
| [M1 · Reproducible baseline](https://github.com/maziazi-labs/dekpan-harness/milestone/1) | #1–3 | Offline CI, authenticated local proxy and a recorded A0 benchmark |
| [M2 · Model relay and runtime safety](https://github.com/maziazi-labs/dekpan-harness/milestone/2) | #4–7 | Mock Neon contract, bounded retries, usage accounting and cancellation tests |
| [M3 · Task data and verification](https://github.com/maziazi-labs/dekpan-harness/milestone/3) | #8–14 | Bounded digest, search, register, file checks, coverage and rollback fixtures |
| [M4 · Orchestration and repair](https://github.com/maziazi-labs/dekpan-harness/milestone/4) | #15–18 | A1 enriched query, loop guards, one A2 repair and paired artifacts |
| [M5 · Evaluation and submission](https://github.com/maziazi-labs/dekpan-harness/milestone/5) | #19–23 | Integrated tests, repeated comparisons, full public dev artifacts and a checked release commit |

After [#1](https://github.com/maziazi-labs/dekpan-harness/issues/1), start the [development proxy](https://github.com/maziazi-labs/dekpan-harness/issues/2) and [measure A0](https://github.com/maziazi-labs/dekpan-harness/issues/3) before tuning. The [model relay](https://github.com/maziazi-labs/dekpan-harness/issues/4), [session limits](https://github.com/maziazi-labs/dekpan-harness/issues/7) and [digest](https://github.com/maziazi-labs/dekpan-harness/issues/8) can proceed from the same baseline. Follow each issue's dependencies and acceptance checklist. Request Orca review on each PR and leave merging to a human.

## Measure an improvement

The [evaluation guide](docs/evaluation.md) covers setup, repeated comparisons, cost and failure reporting. Compare two existing PLE runs from this checkout with

```sh
uv run python tools/compare_runs.py runs/a0-01/results.json runs/candidate-01/results.json --fail-on-drop
```

The report includes mean and per-task score changes, total task seconds and token usage. A positive delta favors the candidate. Keep the raw runs private and attach a sanitized summary to the experiment issue.

## Source

Adapted from Google's [hermes-opus sample at 40357c9](https://github.com/google-research/ple/tree/40357c967e22240509792623c54ffd4a61e044d3/sample_submissions/hermes-opus) under the [Apache License 2.0](LICENSE). `taskbridge.py`, `task_env/` and `thinking_patch.py` are unchanged upstream copies excluded from Ruff. The entrypoint was reformatted. The manifest keeps the pinned Hermes v0.22.2 install and skips the Anthropic patch for Neon.
