# Pre-gate ablation evaluation

`artifacts_a1/` and `artifacts_a2/` are experiment-only trees. Real submission
runs keep `EXPORT_PRE_GATE_FOR_ABLATION` unset so the export path stays disabled.

## What one run captures

With `EXPORT_PRE_GATE_FOR_ABLATION=1` and `ENABLE_GATE_REPAIR=1`, the harness
copies the saved pre-gate snapshot into `/app/.ple_ablation_pre_gate/` right
before the gate runs and again after a rollback restore. The folder contains:

- `files/` — files changed since the task baseline at the pre-gate state;
- `deleted.txt` — baseline files absent at the pre-gate state;
- `pre_gate_final_message.txt` — the exploration final message;
- `manifest.json` — root, delta hashes, pre-gate presence list, deletions and
  message hash.

When `ABLATION_LOCAL_EXPORT_DIR` is set, the harness also reads the capture
through `session.read_file` into that local directory before task teardown.
This is the retrieval path used when the task deliverables do not cover
`/app` itself.

## Reconstructing the pair

```bash
uv run --locked python tools/build_pre_gate_artifacts.py artifacts \
  --task <task-id> [--snapshot <retrieved-dir>]
```

The tool works only on copies and never edits `artifacts/manifest.json`:

- `artifacts_a2/<task-id>/` is the exported repaired tree with every
  `.ple_ablation_pre_gate` payload stripped;
- `artifacts_a1/<task-id>/` restores the pre-gate delta bytes, writes the
  pre-gate `deleted.txt` and `final_message.md`, and omits repair-only files.

Missing, unsafe or corrupt snapshots are refused before any output is written:
path traversal, symlinks, hash mismatches, a tampered message, missing
snapshots and repair changes to a baseline file whose pre-gate bytes were not
captured all stop reconstruction.

## What this is and is not

The A1 tree is a replay of the recorded pre-gate state from the same run, not
an independent A1 evaluation. Hash comparisons, the deletion list and both
messages are printed by the tool so the replay can be checked explicitly.

PLE exports only task deliverables. A hidden `/app/.ple_ablation_pre_gate/`
folder survives export only when a deliverable covers `/app`; otherwise use the
tested local retrieval path above. When neither is available, compare against
separate real A1 runs instead of replaying a snapshot.
