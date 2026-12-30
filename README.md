# Dekpan Harness

This is the A0 scaffold for [PLE](https://github.com/google-research/ple). It launches a Hermes process for each task and declares `google-cloud/gemini-4-neon` in `submission.yaml`. The local task relay carries shell, file and MCP operations. A single loopback model relay carries main, compression and delegation model calls; Hermes receives only a per-session relay token while upstream endpoints and keys stay in the harness process.

The production target is **v2.1-final-locked**. The model relay, streaming policy, token brakes, digest, verification and focused repair are tracked in the [implementation issues](https://github.com/maziazi-labs/dekpan-harness/issues). The first measured dev score belongs in [#3](https://github.com/maziazi-labs/dekpan-harness/issues/3).

## Model relay and provider policy

One loopback model relay serves every model call. The main provider, Hermes's compression summary and delegated subagents all receive the relay URL and the same per-session token. The relay owns the upstream endpoints and keys, and sanitizes each request before forwarding it to `/v1/chat/completions`, or to Anthropic's `/v1/messages` route.

Provider policy is selected from `MODEL_NAME` and the environment:

| Provider | Selection | Behavior |
| --- | --- | --- |
| Neon | `gemini-4-neon` or `google-cloud/gemini-4-neon` without `ANTHROPIC_BASE_URL` | 512,000-token context, 32,768 output cap, sends the profile's `reasoning_effort`, strips Anthropic-only controls and drops non-function tools |
| Anthropic | `ANTHROPIC_BASE_URL` set or `claude` in `MODEL_NAME` | 1,000,000-token context, native `/v1/messages` route, drops `temperature`, `top_p`, `top_k` and `budget_tokens`, marks prompt caching, and points the installed thinking patch at the relay |
| Custom | any other model | `MODEL_BASE_URL` with optional `MODEL_CONTEXT_LENGTH` and `MODEL_MAX_TOKENS`; sends `reasoning_effort` only when `SEND_REASONING_EFFORT=1` |

`TASK_PROFILE` selects `MEMO` (default), `DESIGN` or `HYBRID`. `MEMO` uses `MEMO_REASONING_EFFORT` (default `medium`); `DESIGN` and `HYBRID` use `DESIGN_REASONING_EFFORT` (default `high`). The selected effort applies to the main, compression and delegation calls routed through the relay.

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

The validator calls the official kit's submission parser. Tests exercise the provider config and loopback model relay contract (Neon, custom and Anthropic policies, profile efforts, shared main/compression/delegation routing, payload sanitizing and blocked requests) against mock upstream fixtures, stream events, the local Neon proxy, a substitute Hermes process with the real loopback task relay, and paired evaluation reports. They need local sockets and no API keys. The live model contract, container build and grader require separate checks.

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

The initial scaffold has **no measured PLE score**. Offline CI checks software behavior. Use the PLE graders to assess deliverable quality. A proxy backed by a different model can exercise the pipeline, but its scores only describe that model.

### Freeze a baseline

1. Record the entry SHA, PLE SHA, dataset revision, exact task IDs, judge, actual provider model behind any proxy, budget, machine, concurrency and enabled features. Reserve a set of tasks for a final check before tuning.
2. Define one hypothesis, a score target, maximum token and time increases, and a spend ceiling before running the model. Keep credentials outside the entry.
3. Run A0 with the starter behavior. Once implemented, A1 adds the digest and register. A2 adds at most one focused repair. Compare adjacent versions with the same settings and alternate run order across at least three repetitions. Label an A1 replay reconstructed from A2 separately from independent A1 runs.

### Collect results

Follow the [pinned evaluation setup](https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/eval/README.md). It requires Docker, Harbor 0.20.0 with websockets, dataset access, a working model endpoint and a judge where applicable. Put proxy, judge and dataset settings in `../ple/local.env`. Use a separate judge endpoint when the development proxy serves only Neon. The following command can incur model and judge charges.

From the PLE directory, this example runs a subset without replacing submission artifacts. Use a new output directory for each run. Repeat on the candidate checkout with the same subset, changing the output path to `runs/candidate-01`.

```sh
cd ../ple
uv run python eval/run.py ../dekpan-harness --env-file local.env \
  --tasks fire-test-validation-memo,data-center-site-model,engineers-estimate-check \
  --trials 1 --no-export --out ../dekpan-harness/runs/a0-01
```

### Interpret a pair

From the entry directory run

```sh
uv run python tools/compare_runs.py runs/a0-01/results.json \
  runs/candidate-01/results.json --fail-on-drop
```

| Field | Interpretation |
| --- | --- |
| `mean_score` | Arithmetic mean of measured normalized PLE scores from 0 to 1, one vote per task |
| `delta` | Candidate mean minus baseline mean. For example, 0.02 is two percentage points. |
| `task_deltas` | Candidate minus baseline for each task ID. Investigate losses even when the mean rises. |
| `task_seconds` | Sum of measured task durations. Parallel runs can finish sooner than this sum. |
| `tokens` | Input plus output. Cached input is already included. A missing component makes the total unknown. |

The CLI returns 0 for a valid comparison, 1 for a lower mean when `--fail-on-drop` is set, and 2 for invalid or incompatible inputs. It checks task IDs, model, judge, reported endpoint override and dataset source. Local directory equality cannot detect changed files. Verify local dataset hashes and actual proxy targets independently. Missing times or token totals appear as `null` and cannot prove efficiency gains.

### Decide and repeat

- Keep every attempt in the reliability report. Calculate completion as measured tasks divided by attempted tasks. Count timeouts and distinguish evaluator failures from harness failures. Fix missing measurements before comparing paired quality.
- Report the number of matched tasks and repeats, mean paired change, variation across repetitions, worst per-task losses, token totals and p50/p95 duration. Inspect the changed deliverables and grader feedback. Avoid promoting a noisy result from one sample.
- Start with a non-decreasing mean and completion rate, no new critical failure, and the cost and time limits set before the run. Retain a change for repeated quality gains or equal quality at lower cost. Record inconclusive results and keep the prior baseline when evidence is insufficient.
- Turn a reproducible failure into a small fixture. Open a [follow-up issue](https://github.com/maziazi-labs/dekpan-harness/issues/new?template=work.md) with the run IDs, affected task, expected result and one proposed change. Re-run the same comparison after the fix.

For release, run the full public set without `--no-export` on a clean candidate, verify the generated artifacts and perform the [release checklist](https://github.com/maziazi-labs/dekpan-harness/issues/23). A subset score is only a local development signal.

## Source

Adapted from Google's [hermes-opus sample at 40357c9](https://github.com/google-research/ple/tree/40357c967e22240509792623c54ffd4a61e044d3/sample_submissions/hermes-opus) under the [Apache License 2.0](LICENSE). `taskbridge.py`, `task_env/` and `thinking_patch.py` are unchanged upstream copies excluded from Ruff. The entrypoint was reformatted. The manifest keeps the pinned Hermes v0.22.2 install and runs `thinking_patch.py` at install time so Hermes preserves signed Claude thinking blocks through the loopback relay.
