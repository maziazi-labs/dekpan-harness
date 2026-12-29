"""Validate the entry with the sibling PLE kit without starting Docker."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    kit_root = ROOT.parent / "ple"
    if not (kit_root / "kit/spec.py").is_file():
        raise SystemExit(
            "Missing ../ple/kit/spec.py. See the checkout instructions in README.md."
        )
    sys.path.insert(0, str(kit_root))
    from kit import spec

    entry = spec.load(ROOT)
    if (
        entry.name != "dekpan-harness"
        or entry.model.api != "google-cloud/gemini-4-neon"
    ):
        raise SystemExit("Unexpected submission name or model")
    if "{src}/serve.py" not in entry.serve.split():
        raise SystemExit("Expected the serve.py entrypoint")
    for name in (
        "serve.py",
        "taskbridge.py",
        "thinking_patch.py",
        "task_env/__init__.py",
        "task_env/plugin.yaml",
    ):
        data = (ROOT / name).read_bytes()
        if not data.strip():
            raise SystemExit(f"Empty file: {name}")
        if name.endswith(".py"):
            compile(data, name, "exec")
    print(f"Valid PLE scaffold: {entry.name} ({entry.model.api})")


if __name__ == "__main__":
    main()
