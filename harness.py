"""A1 orchestration: instruction profiles, digest deployment and query assembly.

The task profile is classified from the instruction text alone. Task names,
task IDs and session metadata are never read. An explicit ``TASK_PROFILE``
environment override is handled by ``serve.task_profile``; the classifier
itself only sees instruction text.

Classification rules and tie breaks:

* MEMO cues name a written deliverable: memo, letter, response, reply,
  summary/summarize, write-up, narrative, explain, describe, recommend,
  report, comment, justification, assessment, email or brief.
* DESIGN cues name an engineering artifact or computation: design, model,
  drawing, IFC, DXF, DWG, CAD, schedule, calculate/calculation, spreadsheet,
  workbook, worksheet, formula, script, solution.py, estimate, takeoff, bill
  of materials, sizing, layout, routing, analysis/analyze, verify,
  verification, code, Python, artifact, deliverable or a deliverable file
  extension.
* Both cue families present -> HYBRID. A tie between the two deliverables
  goes to HYBRID so neither requirement is dropped.
* Only DESIGN cues -> DESIGN. Only MEMO cues -> MEMO.
* Neither cue family, including empty text -> MEMO, the written-response
  fallback.
* Cue presence, not repetition or order, decides the class; word counts never
  change the result.

With ``ENABLE_DIGEST_REGISTER=1`` the standalone dataplane helper is deployed
to ``/tmp/_ple_tools`` through base64 and ``digest /app`` runs inside the
digest share of the task budget. Its bounded stdout is appended to the query
and spilled losslessly to ``/tmp/_ple_work/digest.json``. When the tool is
missing, fails or times out, the query degrades to the original instruction
plus profile and register guidance without digest evidence. Without the
environment flag the query is the instruction verbatim (A0 bypass).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import os
import pathlib
import re
import shlex
import sys
import time
from typing import Any

import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
DATAPLANE_SOURCE = HERE / "scripts" / "ple_dataplane.py"
TOOLS_DIR = "/tmp/_ple_tools"
WORK_DIR = "/tmp/_ple_work"
HELPER_PATH = f"{TOOLS_DIR}/ple_dataplane.py"
DIGEST_SPILL_PATH = f"{WORK_DIR}/digest.json"
DIGEST_ENV = "ENABLE_DIGEST_REGISTER"
ABLATION_EXPORT_ENV = "EXPORT_PRE_GATE_FOR_ABLATION"
ABLATION_LOCAL_DIR_ENV = "ABLATION_LOCAL_EXPORT_DIR"
ABLATION_DIRNAME = ".ple_ablation_pre_gate"
ABLATION_SNAPSHOT_DIR = "/tmp/_ple_snapshots"
ABLATION_MESSAGE_FILE = f"{WORK_DIR}/pre_gate_final_message.txt"
PROFILES = ("MEMO", "DESIGN", "HYBRID")

_MEMO_CUES = re.compile(
    r"\b(?:memo(?:randum)?s?|letters?|responses?|repl(?:y|ies|ied)|"
    r"summar(?:y|ies|ize|ise|ized|ised|izing|ising)|write[- ]?ups?|"
    r"narratives?|explain(?:s|ed|ing)?|describ(?:e|es|ed|ing)|"
    r"recommend(?:s|ed|ing|ation|ations)?|reports?|comment(?:s|ary)?|"
    r"justifications?|assessments?|emails?|briefs?)\b",
    re.IGNORECASE,
)
_DESIGN_CUES = re.compile(
    r"\b(?:design(?:s|ed|ing)?|model(?:s|ed|ing|led|lling)?|drawings?|"
    r"ifc|dxf|dwg|cad|schedules?|calculat(?:e|es|ed|ing|ion|ions)|"
    r"spreadsheets?|workbooks?|worksheets?|formulas?|scripts?|"
    r"solution\.py|estimates?|takeoffs?|bill of materials|sizing|"
    r"layouts?|routing|analy(?:sis|ses|ze|zes|zed|zing)|"
    r"verif(?:y|ies|ied|ying)|verification|code|python|artifacts?|"
    r"deliverables?)\b|\.(?:xlsx|xlsm|xls|csv|docx|ifc|dxf|dwg|py)\b",
    re.IGNORECASE,
)

PROFILE_GUIDANCE = {
    "MEMO": (
        "Focus on the written deliverable. Keep every figure traceable to the "
        "inputs or verified evidence, cite exact source locations and conflict "
        "IDs, and match the requested audience and format."
    ),
    "DESIGN": (
        "Focus on the engineering artifact and its calculations. Show governing "
        "values, units, formulas and checks, resolve authority conflicts by "
        "conflict ID, and verify every deliverable opens and calculates cleanly."
    ),
    "HYBRID": (
        "Deliver both the written response and the engineering artifact. Keep "
        "figures identical across them, resolve authority conflicts by conflict "
        "ID, and verify every deliverable before finishing."
    ),
}


def classify_instruction(instruction: str) -> str:
    """Classifies an instruction as MEMO, DESIGN or HYBRID from its text alone.

    Args:
      instruction: The task instruction text; no task name or ID is consulted.

    Returns:
      `MEMO`, `DESIGN` or `HYBRID` following the tie breaks in the module
      docstring: both cue families present -> `HYBRID`, design cues only ->
      `DESIGN`, otherwise `MEMO`.
    """
    text = instruction if isinstance(instruction, str) else ""
    memo = bool(_MEMO_CUES.search(text))
    design = bool(_DESIGN_CUES.search(text))
    if memo and design:
        return "HYBRID"
    if design:
        return "DESIGN"
    return "MEMO"


def digest_enabled() -> bool:
    """Returns whether A1 digest and register enrichment is enabled."""
    return os.environ.get(DIGEST_ENV) == "1"


def _parse_digest(raw: str | dict[str, Any] | None) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    for candidate in (text, text.rsplit("\n", 1)[-1]):
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _conflict_ids(evidence: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    conflicts = evidence.get("conflicts")
    if not isinstance(conflicts, list):
        return ids
    for item in conflicts:
        conflict_id = item.get("id") if isinstance(item, dict) else None
        if isinstance(conflict_id, str) and conflict_id and conflict_id not in seen:
            seen.add(conflict_id)
            ids.append(conflict_id)
    return ids


def build_query(
    instruction: str,
    profile: str,
    *,
    digest: str | dict[str, Any] | None = None,
    status: str = "ok",
) -> str:
    """Builds the initial Hermes query from the verbatim instruction.

    Args:
      instruction: Original user instruction, kept verbatim at the start.
      profile: `MEMO`, `DESIGN` or `HYBRID`.
      digest: Digest stdout JSON or parsed dict when `status` is `ok`.
      status: `ok`, `timeout`, `unavailable` or `disabled`.

    Returns:
      The instruction alone when enrichment is disabled, otherwise the
      instruction followed by profile guidance, digest evidence or its
      degraded notice, conflict IDs, register instructions and scratch rules.
    """
    if status == "disabled":
        return instruction
    if profile not in PROFILES:
        raise ValueError(f"Unknown profile: {profile!r}")
    evidence = _parse_digest(digest) if status == "ok" else None
    if status == "ok" and evidence is None:
        status = "unavailable"
    lines = [
        f"## Task profile: {profile}",
        PROFILE_GUIDANCE[profile],
        "",
        "## Evidence digest",
    ]
    if status == "ok":
        canonical = json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))
        conflict_ids = _conflict_ids(evidence)
        lines += [
            (
                "Bounded digest output from /app (lossless copy at "
                f"{DIGEST_SPILL_PATH}; helper and index in {TOOLS_DIR}/):"
            ),
            canonical,
            "",
            "## Conflict IDs",
            *([f"- {conflict_id}" for conflict_id in conflict_ids] or ["(none found)"]),
        ]
    else:
        reason = (
            "timed out within the digest budget"
            if status == "timeout"
            else "was unavailable"
        )
        lines += [
            (
                f"The evidence digest {reason}; continue with the original "
                "instruction and inspect the files under /app directly."
            ),
            "",
            "## Conflict IDs",
            "(digest unavailable)",
        ]
    lines += [
        "",
        "## Evidence register",
        "Write /app/register.json before generating deliverables with:",
        '- "expected_artifact": relative deliverable path or list of paths under /app;',
        '- "verify_tokens": exact strings from the instruction or controlling documents;',
        '- "verify_numbers": list of {"val": number, "unit": text, "rel_tol": number};',
        '- "conflict_ids": governing conflict IDs from the digest.',
        (
            f"Then lock it: python3 {HELPER_PATH} lock-register /app/register.json "
            f"--tools-dir {TOOLS_DIR} --app-root /app"
        ),
        (
            "Re-run lock-register after editing; a missing register is allowed, "
            "but an invalid or unlocked register is not."
        ),
        "",
        "## Scratch and lossless spilling",
        (
            f"Keep scratch work and long command output under {WORK_DIR}/, "
            "outside /app. Redirect complete output to a file there and print only "
            "the bounded excerpt you need, so nothing is lost and /app holds only "
            "inputs and deliverables."
        ),
    ]
    return instruction + "\n\n" + "\n".join(lines)


def _exec_failure(result: Any) -> str | None:
    if not isinstance(result, dict):
        return "unavailable"
    if result.get("ok") is False or result.get("error"):
        return "unavailable"
    if result.get("timed_out"):
        return "timeout"
    code = result.get("exit_code", 0)
    if code not in (0, None):
        return "unavailable"
    return None


async def _exec_bounded(session: Any, command: str, deadline: float) -> Any:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return await asyncio.wait_for(
        session.exec(command, timeout_sec=max(1, math.ceil(remaining))),
        timeout=remaining,
    )


async def _run_digest(session: Any, deadline: float) -> tuple[str | None, str]:
    try:
        source = pathlib.Path(DATAPLANE_SOURCE).read_bytes()
    except OSError:
        return None, "unavailable"
    if not callable(getattr(session, "exec", None)):
        return None, "unavailable"
    payload = base64.b64encode(source).decode("ascii")
    deploy = (
        f"mkdir -p {shlex.quote(TOOLS_DIR)} {shlex.quote(WORK_DIR)} && "
        f"printf %s {shlex.quote(payload)} | base64 -d > {shlex.quote(HELPER_PATH)}"
    )
    digest_command = (
        "set -o pipefail; "
        f"python3 {shlex.quote(HELPER_PATH)} digest /app "
        f"--tools-dir {shlex.quote(TOOLS_DIR)} | tee {shlex.quote(DIGEST_SPILL_PATH)}"
    )
    for command in (deploy, digest_command):
        try:
            result = await _exec_bounded(session, command, deadline)
        except (taskbridge.Cancelled, asyncio.CancelledError):
            raise
        except TimeoutError:
            return None, "timeout"
        except Exception:  # noqa: BLE001 - unavailable tools must degrade the prompt
            return None, "unavailable"
        failure = _exec_failure(result)
        if failure:
            return None, failure
        if command is digest_command:
            output = result.get("output", result.get("stdout", ""))
            if not isinstance(output, str) or _parse_digest(output) is None:
                return None, "unavailable"
            return output, "ok"
    return None, "unavailable"


def rank_regressed(before: Any, after: Any) -> bool:
    """Compares verification ranks lexicographically.

    Args:
      before: Rank list captured before repair.
      after: Rank list captured after repair.

    Returns:
      `True` when `after` is missing, malformed or lexicographically lower than
      `before`; equal or better ranks survive.
    """
    try:
        old = [int(value) for value in before]
        new = [int(value) for value in after]
    except (TypeError, ValueError):
        return True
    if not old or not new or len(new) != len(old):
        return True
    return new < old


def build_repair_query(query: str, coverage: dict[str, Any]) -> str:
    """Appends the confirmed coverage defects to an A1 query for one repair.

    Args:
      query: Initial A1 query text, kept verbatim at the start.
      coverage: `verify_coverage` view carrying the rank and confirmed defects.

    Returns:
      The repair query naming only the confirmed defects and its constraints.
    """
    defects = [
        {
            "bound": str(item.get("bound", "")),
            "code": str(item.get("code", "")),
            "target": str(item.get("target", "")),
            "message": str(item.get("message", "")),
        }
        for item in coverage.get("defects", [])
        if isinstance(item, dict) and item.get("status") == "CONFIRMED_DEFECT"
    ]
    payload = json.dumps(
        {"rank": coverage.get("rank"), "defects": defects},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return (
        f"{query}\n\n"
        "## Focused gate repair\n"
        "The deterministic gate confirmed the defects below. Repair only these "
        "defects while preserving every valid deliverable. Do not repeat any "
        "non-idempotent MCP action. Finish with a brief summary of the changes.\n"
        f"{payload}"
    )


async def prepare_query(
    session: Any,
    instruction: str,
    profile: str,
    *,
    digest_seconds: float,
) -> str:
    """Returns the initial query, deploying and digesting only when A1 is on.

    Deploy and digest share one deadline of `digest_seconds`, keeping the
    prompt usable within the remaining task deadline on failure or timeout.

    Args:
      session: Task session providing `exec` for container commands.
      instruction: Original user instruction; kept verbatim at the start.
      profile: Classified or explicitly selected task profile.
      digest_seconds: Seconds reserved by the budget for deploy plus digest.

    Returns:
      The assembled query text.
    """
    if ablation_export_enabled():
        _install_ablation_hook(session)
    if not digest_enabled():
        return build_query(instruction, profile, status="disabled")
    if not isinstance(digest_seconds, (int, float)) or digest_seconds <= 0:
        return build_query(instruction, profile, status="unavailable")
    deadline = time.monotonic() + float(digest_seconds)
    output, status = await _run_digest(session, deadline)
    return build_query(instruction, profile, digest=output, status=status)


_CAPTURE_SCRIPT = r"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path, PurePosixPath

SHA = re.compile(r"[0-9a-f]{64}")


def safe_rel(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("unsafe snapshot path")
    if "\\" in value or value.startswith("/") or value.endswith("/"):
        raise ValueError("unsafe snapshot path")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("unsafe snapshot path")
    return value


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--capture", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--message-file", required=True)
    args = parser.parse_args()
    snap = Path(args.snapshot)
    if snap.is_symlink() or not snap.is_dir():
        raise ValueError("missing pre-gate snapshot")
    manifest_path = snap / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("missing pre-gate snapshot manifest")
    snapshot = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        raise ValueError("corrupt pre-gate snapshot manifest")
    if snapshot.get("label") != "pre_gate":
        raise ValueError("unexpected pre-gate snapshot label")
    root = Path(args.root).resolve()
    recorded = snapshot.get("root")
    if not isinstance(recorded, str) or Path(recorded).resolve() != root:
        raise ValueError("pre-gate snapshot root mismatch")
    files = snapshot.get("files")
    stored = snapshot.get("stored")
    deleted = snapshot.get("deleted")
    if not isinstance(files, dict):
        raise ValueError("corrupt pre-gate snapshot files")
    if not isinstance(stored, dict) or not set(stored) <= set(files):
        raise ValueError("corrupt pre-gate snapshot stored files")
    for rel in files:
        safe_rel(rel)
    clean = {}
    for rel, sha in stored.items():
        safe_rel(rel)
        if not isinstance(sha, str) or SHA.fullmatch(sha) is None:
            raise ValueError("corrupt pre-gate snapshot hash")
        if files.get(rel) != sha:
            raise ValueError("corrupt pre-gate snapshot hash")
        clean[rel] = sha
    if not isinstance(deleted, list):
        raise ValueError("corrupt pre-gate snapshot deletions")
    removed = [safe_rel(rel) for rel in deleted]
    if len(set(removed)) != len(removed) or set(removed) & set(files):
        raise ValueError("corrupt pre-gate snapshot deletions")
    src_files = snap / "files"
    if src_files.is_symlink() or not src_files.is_dir():
        raise ValueError("missing pre-gate snapshot files")
    message_file = Path(args.message_file)
    if message_file.is_symlink() or not message_file.is_file():
        raise ValueError("missing pre-gate message")
    message = message_file.read_bytes()
    capture = Path(args.capture)
    if capture.is_symlink():
        raise ValueError("unsafe pre-gate capture path")
    capture.parent.mkdir(parents=True, exist_ok=True)
    temp = capture.parent / ("." + capture.name + ".tmp")
    if temp.is_symlink():
        temp.unlink()
    elif temp.exists():
        shutil.rmtree(temp)
    try:
        files_dir = temp / "files"
        files_dir.mkdir(parents=True)
        base = src_files.resolve()
        for rel, sha in sorted(clean.items()):
            source = src_files / rel
            if source.is_symlink() or not source.is_file():
                raise ValueError("missing snapshot file: " + rel)
            if not source.resolve().is_relative_to(base):
                raise ValueError("unsafe snapshot file: " + rel)
            if sha256(source) != sha:
                raise ValueError("corrupt snapshot file: " + rel)
            target = files_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            if sha256(target) != sha:
                raise ValueError("snapshot copy mismatch: " + rel)
        (temp / "deleted.txt").write_text(
            "".join(str(PurePosixPath(recorded) / rel) + "\n" for rel in sorted(removed)),
            encoding="utf-8",
        )
        (temp / "pre_gate_final_message.txt").write_bytes(message)
        manifest = {
            "version": 1,
            "label": "pre_gate",
            "root": recorded,
            "files": clean,
            "deleted": sorted(removed),
            "present": sorted(files),
            "final_message": {
                "sha256": hashlib.sha256(message).hexdigest(),
                "bytes": len(message),
            },
        }
        (temp / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        if capture.exists():
            shutil.rmtree(capture)
        os.replace(temp, capture)
    except Exception:
        if temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
        raise
    print(
        json.dumps(
            {
                "capture": str(capture),
                "files": len(clean),
                "deleted": len(removed),
                "message_bytes": len(message),
            },
            sort_keys=True,
        )
    )


try:
    run()
except Exception as exc:
    print(f"capture failed: {exc}", file=sys.stderr)
    sys.exit(1)
"""


def ablation_export_enabled() -> bool:
    """Returns whether pre-gate ablation capture is enabled."""
    return os.environ.get(ABLATION_EXPORT_ENV) == "1"


def _ablation_rel(value: Any) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError(f"unsafe snapshot path: {value!r}")
    if "\\" in value or value.startswith("/") or value.endswith("/"):
        raise ValueError(f"unsafe snapshot path: {value!r}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError(f"unsafe snapshot path: {value!r}")
    return value


def _ablation_root(session: Any, workdir: str | None = None) -> str:
    root = (workdir or getattr(session, "workdir", None) or "/app").rstrip("/")
    return root or "/"


def _ablation_dir(session: Any, workdir: str | None = None) -> str:
    root = _ablation_root(session, workdir)
    return f"/{ABLATION_DIRNAME}" if root == "/" else f"{root}/{ABLATION_DIRNAME}"


def _ablation_view(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict) or result.get("ok") is False:
        return None
    if result.get("timed_out"):
        return None
    if result.get("exit_code", 0) not in (0, None):
        return None
    output = result.get("output", result.get("stdout", ""))
    if not isinstance(output, str):
        return None
    for line in reversed(output.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


async def capture_pre_gate_ablation(
    session: Any,
    final_message: str,
    workdir: str | None = None,
    *,
    timeout_sec: int = 120,
) -> dict[str, Any] | None:
    """Copies the saved pre_gate delta, deletions and message under workdir.

    The capture is a self-contained snapshot for local A1/A2 reconstruction:
    ``/app/.ple_ablation_pre_gate/`` holds ``files/`` (pre-gate delta),
    ``deleted.txt``, ``pre_gate_final_message.txt`` and ``manifest.json``.
    Returns the capture summary, or `None` when disabled or unavailable.
    """
    if not ablation_export_enabled():
        return None
    root = _ablation_root(session, workdir)
    message = final_message if isinstance(final_message, str) else ""
    prep = await session.exec(f"mkdir -p {shlex.quote(WORK_DIR)}", timeout_sec=30)
    if not isinstance(prep, dict) or prep.get("ok") is False:
        return None
    if prep.get("timed_out") or prep.get("exit_code", 0) not in (0, None):
        return None
    await session.write_file(ABLATION_MESSAGE_FILE, message.encode("utf-8"))
    command = (
        f"python3 -I -c {shlex.quote(_CAPTURE_SCRIPT)} "
        f"--snapshot {shlex.quote(ABLATION_SNAPSHOT_DIR + '/pre_gate')} "
        f"--capture {shlex.quote(_ablation_dir(session, root))} "
        f"--root {shlex.quote(root)} "
        f"--message-file {shlex.quote(ABLATION_MESSAGE_FILE)}"
    )
    view = _ablation_view(await session.exec(command, timeout_sec=timeout_sec))
    if view is None:
        return None
    local = os.environ.get(ABLATION_LOCAL_DIR_ENV, "").strip()
    if local:
        retrieved = await retrieve_pre_gate_ablation(session, local, workdir=root)
        if retrieved is not None:
            view["local"] = retrieved
    return view


def _ablation_manifest(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("corrupt pre-gate manifest")
    if data.get("label") != "pre_gate":
        raise ValueError("unexpected pre-gate label")
    root = data.get("root")
    if not isinstance(root, str) or not root.startswith("/"):
        raise ValueError("unsafe pre-gate root")
    files = data.get("files")
    present = data.get("present")
    deleted = data.get("deleted")
    message = data.get("final_message")
    if not isinstance(files, dict) or not isinstance(present, list):
        raise TypeError("corrupt pre-gate manifest")
    if not isinstance(deleted, list) or not isinstance(message, dict):
        raise TypeError("corrupt pre-gate manifest")
    clean = {}
    for rel, sha in files.items():
        _ablation_rel(rel)
        if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{64}", sha) is None:
            raise ValueError("corrupt pre-gate hash")
        clean[rel] = sha
    present_clean = [_ablation_rel(rel) for rel in present]
    deleted_clean = [_ablation_rel(rel) for rel in deleted]
    if len(set(present_clean)) != len(present_clean):
        raise ValueError("corrupt pre-gate files")
    if len(set(deleted_clean)) != len(deleted_clean):
        raise ValueError("corrupt pre-gate deletions")
    if not set(clean) <= set(present_clean) or set(deleted_clean) & set(present_clean):
        raise ValueError("corrupt pre-gate manifest")
    if not isinstance(message.get("sha256"), str) or not isinstance(
        message.get("bytes"), int
    ):
        raise TypeError("corrupt pre-gate message")
    return {
        "root": root,
        "files": clean,
        "deleted": deleted_clean,
        "present": present_clean,
        "final_message": message,
    }


def _sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


async def retrieve_pre_gate_ablation(
    session: Any, local_dir: str | os.PathLike[str], workdir: str | None = None
) -> dict[str, Any] | None:
    """Reads the container capture into `local_dir` before teardown."""
    capture = _ablation_dir(session, workdir)
    try:
        manifest_bytes = await session.read_file(f"{capture}/manifest.json")
        manifest = _ablation_manifest(manifest_bytes)
        files: dict[str, bytes] = {}
        for rel, sha in manifest["files"].items():
            data = await session.read_file(f"{capture}/files/{rel}")
            if _sha256_bytes(data) != sha:
                raise ValueError(f"corrupt captured file: {rel}")
            files[rel] = data
        message = await session.read_file(f"{capture}/pre_gate_final_message.txt")
        expected = manifest["final_message"]
        if (
            _sha256_bytes(message) != expected["sha256"]
            or len(message) != expected["bytes"]
        ):
            raise ValueError("corrupt captured message")
    except Exception:  # noqa: BLE001 - unreadable captures degrade to no retrieval
        return None
    target = pathlib.Path(local_dir)
    try:
        if target.exists() and not target.is_dir():
            raise ValueError("local export target is not a directory")
        (target / "files").mkdir(parents=True, exist_ok=True)
        for rel, data in files.items():
            path = target / "files" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (target / "manifest.json").write_bytes(manifest_bytes)
        (target / "pre_gate_final_message.txt").write_bytes(message)
        (target / "deleted.txt").write_text(
            "".join(
                f"{manifest['root'].rstrip('/')}/{rel}\n"
                for rel in sorted(manifest["deleted"])
            ),
            encoding="utf-8",
        )
    except OSError:
        return None
    return {
        "path": str(target),
        "files": len(files),
        "deleted": len(manifest["deleted"]),
        "message_bytes": len(message),
    }


def _is_snapshot_command(command: Any, action: str) -> bool:
    if not isinstance(command, str):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    for index in range(len(tokens) - 2):
        if tokens[index : index + 3] == ["snapshot", action, "pre_gate"]:
            return True
    return False


def _watch_events_answer(session: Any) -> None:
    """Records serve.Events.answer on the session for pre-gate capture."""
    serve = sys.modules.get("serve")
    events = getattr(serve, "Events", None)
    prop = getattr(events, "answer", None)
    getter = getattr(prop, "fget", None)
    if getter is None or getattr(getter, "_ple_ablation_wrapped", False):
        return

    def answer(self: Any) -> str:
        text = getter(self)
        with contextlib.suppress(Exception):
            self.session._ple_ablation_message = text if isinstance(text, str) else ""
        return text

    answer._ple_ablation_wrapped = True  # type: ignore[attr-defined]
    events.answer = property(answer)


async def _capture_quiet(session: Any, message: str) -> None:
    try:
        await capture_pre_gate_ablation(session, message, timeout_sec=120)
    except (taskbridge.Cancelled, asyncio.CancelledError):
        raise
    except Exception:  # noqa: BLE001 - capture never fails the task
        return


def _install_ablation_hook(session: Any) -> None:
    """Wraps `session.exec` so a pre_gate snapshot is exported on success."""
    if getattr(session, "_ple_ablation_hook", False):
        return
    original_exec = getattr(session, "exec", None)
    if not callable(original_exec):
        return
    session._ple_ablation_hook = True
    _watch_events_answer(session)

    async def exec_(command: str, timeout_sec: int = 120) -> Any:
        result = await original_exec(command, timeout_sec=timeout_sec)
        action = next(
            (
                name
                for name in ("save", "restore")
                if _is_snapshot_command(command, name)
            ),
            None,
        )
        if (
            action is not None
            and isinstance(result, dict)
            and result.get("ok") is not False
            and not result.get("timed_out")
            and result.get("exit_code", 0) in (0, None)
        ):
            stored = getattr(session, "_ple_ablation_message", None)
            if action == "save":
                if not stored:
                    stored = getattr(session, "final_message", "") or ""
                if not isinstance(stored, str):
                    stored = ""
                session._ple_ablation_pre_gate_message = stored
            else:
                previous = getattr(session, "_ple_ablation_pre_gate_message", None)
                if isinstance(previous, str):
                    stored = previous
                elif not isinstance(stored, str):
                    stored = getattr(session, "final_message", "") or ""
            await _capture_quiet(session, stored)
        return result

    session.exec = exec_
