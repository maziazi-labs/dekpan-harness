# Evidence register

The register records the verification plan before generation. It is a JSON file
at `/app/register.json` that the agent writes and then locks with
`lock_register`. Locking validates the plan, keeps a read-only serve-side backup
at `/tmp/_ple_tools/register.json`, and makes the original file read-only.

## Schema

```json
{
  "expected_artifact": "out/report.xlsx",
  "verify_tokens": ["R-14", "door width 900 mm"],
  "verify_numbers": [
    {"val": 1000, "unit": "W", "rel_tol": 0.01}
  ],
  "conflict_ids": ["conflict-abc123def456"]
}
```

- `expected_artifact` is a relative path under `/app`, or a non-empty list of
  relative paths. Absolute paths, `..`, empty segments, backslashes, NUL bytes
  and symlink escapes are rejected.
- `verify_tokens` is a list of non-empty strings. Unknown or missing keys
  default to an empty list for the list fields.
- `verify_numbers` is a list of objects with:
  - `val`: a finite JSON number (booleans, `NaN` and infinities are rejected);
  - `unit`: a non-empty string;
  - `rel_tol`: a finite, nonnegative number (`0` is allowed).
- `conflict_ids` is a list of non-empty strings referencing conflict IDs from
  the digest index.

## Locking

```sh
python /tmp/_ple_tools/ple_dataplane.py lock-register /app/register.json \
  --tools-dir /tmp/_ple_tools --app-root /app
```

The same operation is available from Python as
`lock_register(source=None, tools_dir=TOOLS_DIR, app_root=APP_ROOT)`.
`source=None` uses `<app_root>/register.json`.

On valid input:

1. The register is validated against the rules above.
2. The validated JSON is written atomically to
   `/tmp/_ple_tools/register.json` with mode `0444`. This is the backup read by
   later verification helpers.
3. The source register is changed to mode `0444`.
4. A JSON summary with `locked`, `mode`, `source`, `backup`, `sha256`, the
   validated fields, item counts and `truncated` is printed. The summary is at
   most 16 KB (UTF-8 bytes); the backup always keeps the complete validated
   data.

Re-running `lock-register` on an already locked file is safe and produces the
same backup.

## Missing and invalid registers

- **Missing register** (`/app/register.json` does not exist): this is not an
  error. The command exits `0` and prints
  `{"locked": false, "missing": true, "source": ..., "backup": ...}`. No backup
  is created or overwritten. `load_register(tools_dir)` returns `None`, so file
  verification still runs without register guidance.
- **Invalid register** (malformed JSON, wrong types, non-finite number,
  negative tolerance or unsafe artifact path): the command exits `2` with a
  diagnostic on stderr. The source permissions are left unchanged and any
  existing good backup is left untouched.
- **Corrupt backup**: `load_register(tools_dir)` validates the backup again and
  raises `ValueError` when it is invalid.
