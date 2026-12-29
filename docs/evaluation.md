# How to evaluate a harness change

The initial scaffold has **no measured PLE score**. Offline CI checks software behavior. Use the PLE graders to assess deliverable quality. A proxy backed by a different model can exercise the pipeline, but its scores only describe that model.

## Freeze a baseline

1. Record the entry SHA, PLE SHA, dataset revision, exact task IDs, judge, actual provider model behind any proxy, budget, machine, concurrency and enabled features. Reserve a set of tasks for a final check before tuning.
2. Define one hypothesis, a score target, maximum token and time increases, and a spend ceiling before running the model. Keep credentials outside the entry.
3. Run A0 with the starter behavior. Once implemented, A1 adds the digest and register. A2 adds at most one focused repair. Compare adjacent versions with the same settings and alternate run order across at least three repetitions. Label an A1 replay reconstructed from A2 separately from independent A1 runs.

## Collect results

Follow the [pinned evaluation setup](https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/eval/README.md). It requires Docker, Harbor 0.20.0 with websockets, dataset access, a working model endpoint and a judge where applicable. Put proxy, judge and dataset settings in `../ple/local.env`. Use a separate judge endpoint when the development proxy serves only Neon. The following command can incur model and judge charges.

From the PLE directory, this example runs a subset without replacing submission artifacts. Use a new output directory for each run. Repeat on the candidate checkout with the same subset, changing the output path to `runs/candidate-01`.

```sh
cd ../ple
uv run python eval/run.py ../dekpan-harness --env-file local.env \
  --tasks fire-test-validation-memo,data-center-site-model,engineers-estimate-check \
  --trials 1 --no-export --out ../dekpan-harness/runs/a0-01
```

## Interpret a pair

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

## Decide and repeat

- Keep every attempt in the reliability report. Calculate completion as measured tasks divided by attempted tasks. Count timeouts and distinguish evaluator failures from harness failures. Fix missing measurements before comparing paired quality.
- Report the number of matched tasks and repeats, mean paired change, variation across repetitions, worst per-task losses, token totals and p50/p95 duration. Inspect the changed deliverables and grader feedback. Avoid promoting a noisy result from one sample.
- Start with a non-decreasing mean and completion rate, no new critical failure, and the cost and time limits set before the run. Retain a change for repeated quality gains or equal quality at lower cost. Record inconclusive results and keep the prior baseline when evidence is insufficient.
- Turn a reproducible failure into a small fixture. Open a [follow-up issue](https://github.com/maziazi-labs/dekpan-harness/issues/new?template=work.md) with the run IDs, affected task, expected result and one proposed change. Re-run the same comparison after the fix.

For release, run the full public set without `--no-export` on a clean candidate, verify the generated artifacts and perform the [release checklist](https://github.com/maziazi-labs/dekpan-harness/issues/23). A subset score is only a local development signal.
