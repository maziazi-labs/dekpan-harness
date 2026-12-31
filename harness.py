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
import json
import math
import os
import pathlib
import re
import shlex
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
    if not digest_enabled():
        return build_query(instruction, profile, status="disabled")
    if not isinstance(digest_seconds, (int, float)) or digest_seconds <= 0:
        return build_query(instruction, profile, status="unavailable")
    deadline = time.monotonic() + float(digest_seconds)
    output, status = await _run_digest(session, deadline)
    return build_query(instruction, profile, digest=output, status=status)
