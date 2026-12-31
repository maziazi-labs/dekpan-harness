"""Build experimental ``artifacts_a1`` and ``artifacts_a2`` trees from one export.

The A2 tree is the captured run with its temporary ``.ple_ablation_pre_gate``
payload stripped. The A1 tree is reconstructed from the pre-gate capture:
changed files are restored from the capture, pre-gate deletions are listed and
repair-only files are omitted. Both trees are built as copies; the source
artifacts and submission manifest are never modified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import tempfile
from pathlib import Path

CAPTURE_NAME = ".ple_ablation_pre_gate"
SHA256_RE = re.compile(r"[0-9a-f]{64}")


class AblationError(ValueError):
    """Raised when a snapshot or artifact tree cannot be reconstructed safely."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_rel(value: object) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise AblationError(f"unsafe snapshot path: {value!r}")
    if "\\" in value or value.startswith("/") or value.endswith("/"):
        raise AblationError(f"unsafe snapshot path: {value!r}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise AblationError(f"unsafe snapshot path: {value!r}")
    return value


def read_regular(path: Path, what: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise AblationError(f"missing {what}: {path}")
    return path.read_bytes()


def load_snapshot(snapshot: Path) -> dict:
    """Validates a captured pre-gate snapshot and returns its manifest."""
    if snapshot.is_symlink() or not snapshot.is_dir():
        raise AblationError(f"missing pre-gate snapshot: {snapshot}")
    manifest_path = snapshot / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise AblationError(f"missing pre-gate snapshot manifest: {manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AblationError(f"corrupt pre-gate snapshot manifest: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise AblationError("corrupt pre-gate snapshot manifest")
    if data.get("label") != "pre_gate":
        raise AblationError("unexpected pre-gate snapshot label")
    root = data.get("root")
    if not isinstance(root, str) or not root.startswith("/"):
        raise AblationError("unsafe pre-gate snapshot root")
    files = data.get("files")
    present = data.get("present")
    deleted = data.get("deleted")
    message_info = data.get("final_message")
    if not isinstance(files, dict) or not isinstance(present, list):
        raise AblationError("corrupt pre-gate snapshot manifest")
    if not isinstance(deleted, list) or not isinstance(message_info, dict):
        raise AblationError("corrupt pre-gate snapshot manifest")
    clean: dict[str, str] = {}
    for rel, sha in files.items():
        safe_rel(rel)
        if not isinstance(sha, str) or SHA256_RE.fullmatch(sha) is None:
            raise AblationError(f"corrupt pre-gate hash for {rel}")
        clean[rel] = sha
    present_clean = [safe_rel(rel) for rel in present]
    deleted_clean = [safe_rel(rel) for rel in deleted]
    if len(set(present_clean)) != len(present_clean):
        raise AblationError("corrupt pre-gate present list")
    if len(set(deleted_clean)) != len(deleted_clean):
        raise AblationError("corrupt pre-gate deletions")
    if not set(clean) <= set(present_clean) or set(deleted_clean) & set(present_clean):
        raise AblationError("corrupt pre-gate snapshot manifest")
    final_sha = message_info.get("sha256")
    final_bytes = message_info.get("bytes")
    if (
        not isinstance(final_sha, str)
        or SHA256_RE.fullmatch(final_sha) is None
        or isinstance(final_bytes, bool)
        or not isinstance(final_bytes, int)
        or final_bytes < 0
    ):
        raise AblationError("corrupt pre-gate message metadata")
    files_dir = snapshot / "files"
    if files_dir.is_symlink() or not files_dir.is_dir():
        raise AblationError("missing pre-gate snapshot files")
    base = files_dir.resolve()
    for rel, sha in clean.items():
        blob = files_dir / rel
        if blob.is_symlink() or not blob.is_file():
            raise AblationError(f"missing pre-gate snapshot file: {rel}")
        if not blob.resolve().is_relative_to(base):
            raise AblationError(f"unsafe pre-gate snapshot file: {rel}")
        if sha256_file(blob) != sha:
            raise AblationError(f"corrupt pre-gate snapshot file: {rel}")
    message = read_regular(
        snapshot / "pre_gate_final_message.txt", "pre-gate final message"
    )
    if sha256_bytes(message) != final_sha or len(message) != final_bytes:
        raise AblationError("corrupt pre-gate final message")
    expected_deleted = "".join(
        f"{posixpath.join(root, rel)}\n" for rel in sorted(deleted_clean)
    ).encode("utf-8")
    recorded_deleted = read_regular(snapshot / "deleted.txt", "pre-gate deletions")
    if recorded_deleted != expected_deleted:
        raise AblationError("corrupt pre-gate deleted.txt")
    return {
        "path": snapshot,
        "root": root,
        "files": clean,
        "present": set(present_clean),
        "deleted": deleted_clean,
        "message": message,
    }


def find_embedded_capture(
    files_dir: Path, source_files: dict[str, Path]
) -> Path | None:
    """Returns the single pre-gate capture directory embedded under files/."""
    found = []
    for rel in source_files:
        parts = rel.split("/")
        if CAPTURE_NAME in parts:
            index = parts.index(CAPTURE_NAME)
            if len(parts) == index + 2 and parts[-1] == "manifest.json":
                candidates = files_dir / "/".join(parts[: index + 1])
                if candidates.is_symlink():
                    raise AblationError("unsafe pre-gate capture directory")
                found.append(candidates)
    if not found:
        return None
    if len(found) > 1:
        raise AblationError("multiple pre-gate captures found in artifacts")
    return found[0]


def scan_source_task(source_task: Path) -> dict[str, Path]:
    files_dir = source_task / "files"
    if files_dir.is_symlink() or not files_dir.is_dir():
        raise AblationError(f"missing artifacts files directory: {files_dir}")
    entries: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(files_dir, followlinks=False):
        base = Path(dirpath)
        for name in sorted(dirnames + filenames):
            path = base / name
            if path.is_symlink():
                raise AblationError(f"unsafe symlink in artifacts: {path}")
        for name in sorted(filenames):
            path = base / name
            if not path.is_file():
                raise AblationError(f"unsafe non-regular artifact: {path}")
            entries[path.relative_to(files_dir).as_posix()] = path
    return entries


def read_deleted(path: Path) -> list[str]:
    if not path.exists():
        return []
    data = read_regular(path, "deleted.txt")
    lines = []
    for raw in data.decode("utf-8", "replace").split("\n"):
        line = raw.removesuffix("\r")
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def parse_task_name(task: str) -> str:
    if not task or "/" in task or "\\" in task or task in (".", ".."):
        raise AblationError(f"invalid task name: {task!r}")
    return task


def write_tree(
    root: Path, files: dict[str, bytes], deleted: list[str], message: bytes
) -> dict:
    task_dir = root
    files_dir = task_dir / "files"
    files_dir.mkdir(parents=True)
    hashes = {}
    for rel, data in sorted(files.items()):
        safe_rel(rel)
        target = files_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        hashes["/" + rel] = sha256_bytes(data)
    (task_dir / "final_message.md").write_bytes(message)
    if deleted:
        (task_dir / "deleted.txt").write_text(
            "".join(f"{item}\n" for item in deleted), encoding="utf-8"
        )
    return hashes


def build_pair(
    artifacts: Path,
    task: str,
    a1_root: Path,
    a2_root: Path,
    snapshot: Path | None = None,
) -> dict:
    """Builds experimental A1 and A2 artifact roots for one task."""
    task = parse_task_name(task)
    artifacts = artifacts.resolve()
    source_task = artifacts / task
    if source_task.is_symlink() or not source_task.is_dir():
        raise AblationError(f"missing task artifacts: {source_task}")
    a1_root = a1_root.resolve()
    a2_root = a2_root.resolve()
    if a1_root == a2_root:
        raise AblationError("artifacts_a1 and artifacts_a2 must differ")
    for out in (a1_root, a2_root):
        if out == artifacts or artifacts in out.parents:
            raise AblationError(f"output must not be inside source artifacts: {out}")
        if out.exists():
            raise AblationError(f"output already exists: {out}")
    source_files = scan_source_task(source_task)
    embedded = find_embedded_capture(source_task / "files", source_files)
    snapshot_dir = snapshot if snapshot is not None else embedded
    if snapshot_dir is None:
        raise AblationError("missing pre-gate snapshot")
    capture = load_snapshot(Path(snapshot_dir))
    root = capture["root"]
    root_rel = root.strip("/")
    a2_message = read_regular(source_task / "final_message.md", "final_message.md")
    a2_deleted = read_deleted(source_task / "deleted.txt")
    captured_rels = {rel for rel in source_files if CAPTURE_NAME in rel.split("/")}
    stripped = sorted("/" + rel for rel in captured_rels)
    a2_files: dict[str, bytes] = {}
    for rel, path in sorted(source_files.items()):
        if rel in captured_rels:
            continue
        a2_files[rel] = path.read_bytes()
    a2_deleted = [item for item in a2_deleted if CAPTURE_NAME not in item.split("/")]
    delta = capture["files"]
    deleted_pre = set(capture["deleted"])
    present = capture["present"]
    if len(delta) != len(capture["files"]):
        raise AblationError("corrupt pre-gate snapshot")
    a1_files: dict[str, bytes] = {}
    for rel, sha in sorted(delta.items()):
        data = (capture["path"] / "files" / rel).read_bytes()
        if sha256_bytes(data) != sha:
            raise AblationError(f"corrupt pre-gate snapshot file: {rel}")
        a1_files[posixpath.join(root_rel, rel)] = data
    a1_deleted = sorted(posixpath.join(root, rel) for rel in deleted_pre)
    omitted_repair_only = []
    restored_deletions = []
    for rel in sorted(a2_files):
        if root_rel and not rel.startswith(root_rel + "/"):
            raise AblationError(f"artifact outside pre-gate snapshot root: /{rel}")
        inner = rel[len(root_rel) + 1 :] if root_rel else rel
        if inner in delta:
            continue
        if inner in deleted_pre:
            restored_deletions.append("/" + rel)
            continue
        if inner in present:
            raise AblationError("missing pre-gate bytes for baseline file: /" + rel)
        omitted_repair_only.append("/" + rel)
    a1_parent = a1_root.parent
    a2_parent = a2_root.parent
    a1_parent.mkdir(parents=True, exist_ok=True)
    a2_parent.mkdir(parents=True, exist_ok=True)
    stage1 = Path(tempfile.mkdtemp(prefix=".artifacts_a1-", dir=a1_parent))
    stage2 = Path(tempfile.mkdtemp(prefix=".artifacts_a2-", dir=a2_parent))
    try:
        a1_hashes = write_tree(stage1 / task, a1_files, a1_deleted, capture["message"])
        a2_hashes = write_tree(stage2 / task, a2_files, a2_deleted, a2_message)
        trajectory = source_task / "trajectory.json"
        if trajectory.is_file() and not trajectory.is_symlink():
            shutil.copy2(trajectory, stage2 / task / "trajectory.json")
        os.replace(stage1, a1_root)
        try:
            os.replace(stage2, a2_root)
        except OSError:
            shutil.rmtree(a1_root, ignore_errors=True)
            raise
    finally:
        shutil.rmtree(stage1, ignore_errors=True)
        shutil.rmtree(stage2, ignore_errors=True)
    return {
        "task": task,
        "root": root,
        "a1": {
            "path": str(a1_root / task),
            "files": a1_hashes,
            "deleted": a1_deleted,
            "final_message_sha256": sha256_bytes(capture["message"]),
        },
        "a2": {
            "path": str(a2_root / task),
            "files": a2_hashes,
            "deleted": a2_deleted,
            "final_message_sha256": sha256_bytes(a2_message),
        },
        "restored": sorted("/" + posixpath.join(root_rel, rel) for rel in delta),
        "restored_deletions": restored_deletions,
        "omitted_repair_only": omitted_repair_only,
        "stripped": stripped,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifacts", type=Path, help="exported artifacts root")
    parser.add_argument("--task", required=True, help="task folder under artifacts")
    parser.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="locally retrieved pre-gate snapshot (default: embedded capture)",
    )
    parser.add_argument("--a1", type=Path, default=None, help="A1 output root")
    parser.add_argument("--a2", type=Path, default=None, help="A2 output root")
    args = parser.parse_args(argv)
    parent = args.artifacts.resolve().parent
    a1_root = args.a1 or parent / "artifacts_a1"
    a2_root = args.a2 or parent / "artifacts_a2"
    try:
        summary = build_pair(
            args.artifacts, args.task, a1_root, a2_root, snapshot=args.snapshot
        )
    except (AblationError, OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
