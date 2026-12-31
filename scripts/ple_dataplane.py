"""Standalone task dataplane helper deployed with base64.

The helper only reads task inputs and writes its artifacts below
``/tmp/_ple_tools`` by default. Every text section is bounded so the digest can
be passed to a model without a token budget surprise.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOOLS_DIR = Path("/tmp/_ple_tools")
SNAPSHOTS_DIR = Path("/tmp/_ple_snapshots")
APP_ROOT = Path("/app")
SNAPSHOT_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REGISTER_NAME = "register.json"
SHA256_RE = re.compile(r"[0-9a-f]{64}")
PARSE_TIMEOUT_SEC = 10.0

MAX_STDOUT_BYTES = 60 * 1024
MAX_INVENTORY_BYTES = 10 * 1024
MAX_RULES_BYTES = 20 * 1024
MAX_TABLES_BYTES = 20 * 1024
MAX_CAD_BYTES = 10 * 1024
MAX_CONFLICTS_BYTES = 20 * 1024
MAX_LOOKUP_BYTES = 12 * 1024
MAX_REGISTER_BYTES = 16 * 1024
MAX_REGISTER_INPUT_BYTES = 512 * 1024
MAX_FILE_GATE_BYTES = 32 * 1024
MAX_COVERAGE_BYTES = 32 * 1024
CONFIRMED_DEFECT = "CONFIRMED_DEFECT"
COVERAGE_BOUNDS = ("FILE_GATE", "HARD", "CONFLICT", "DELIVERABLE")
CONFLICT_ID_RE = re.compile(r"\bconflict-[0-9a-f]{12}\b")
QUANTITY_RE = re.compile(
    r"(?<![A-Za-z0-9_.,-])([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?:[eE][-+]?\d+)?)\s*([A-Za-zµμ°%][A-Za-zµμ°%/^0-9-]*)?"
)
MAX_INSTRUCTION_BYTES = 512 * 1024
MAX_GATE_DEFECTS = 200
MAX_FORMULA_ISSUES = 20
RECALC_TIMEOUT_SEC = 60.0
ERROR_TOKENS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?")
MCP_RE = re.compile(r"\bmcp\b|model context protocol", re.IGNORECASE)
ARTIFACT_SUFFIX_RE = (
    r"(?:xlsx|xlsm|xls|csv|tsv|docx|doc|pdf|pptx|ppt|md|txt|json|yaml|yml|"
    r"xml|html|htm|dxf|ifc|py|sh|sql|zip|png|jpg|jpeg|svg|rtf|odt|ods|"
    r"tex|log|ini|toml)"
)
FILE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./~$-])((?:\./|/app/)?[A-Za-z0-9_.-]+"
    r"(?:/[A-Za-z0-9_.-]+)*\."
    + ARTIFACT_SUFFIX_RE
    + r")(?![A-Za-z0-9_/-])(?!\.[A-Za-z0-9])",
    re.IGNORECASE,
)
APP_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./~$-])(/app/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
    r"(?![A-Za-z0-9_/-])(?!\.[A-Za-z0-9])"
)
ACTION_VERB_RE = re.compile(
    r"\b(?:create|write|save|produce|generate|output|deliver|submit|export|"
    r"build|update|modify|edit|complete|fill|record|prepare|store|place|put|"
    r"publish)\b",
    re.IGNORECASE,
)
MAX_TABLE_ROWS = 50
MAX_TABLE_COLS = 20
MAX_CONFLICT_ENTRIES = 150
MAX_INDEX_ENTRIES = 5000
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_TOP_K = 50
MAX_QUERY_CHARS = 200
MAX_QUERY_TOKENS = 16

MAX_CELL_CHARS = 200
MAX_RULE_CHARS = 300
MAX_RULES_PER_FILE = 200
MAX_TABLES_PER_FILE = 20
MAX_CAD_TEXTS = 40
MAX_CAD_NAMES = 30
MAX_CAD_KEYS = 100
MAX_WARNINGS = 50
MAX_WARNING_CHARS = 300
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_XML_BYTES = 32 * 1024 * 1024
MAX_SCAN_BYTES = 16 * 1024 * 1024

MAX_IMAGE_EDGE = 2048
MAX_IMAGE_BYTES = 1_500_000
RENDERER_NAME = "pymupdf"

NEEDS_VISUAL_INSPECTION = "NEEDS_VISUAL_INSPECTION"

TEXT_SUFFIXES = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".rst",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".xml",
        ".html",
        ".htm",
        ".py",
        ".log",
        ".ini",
        ".cfg",
        ".conf",
        ".toml",
        ".sql",
        ".sh",
        ".tex",
    }
)
TEXT_NAMES = frozenset({"readme", "license", "makefile", "dockerfile"})
KIND_BY_SUFFIX = {
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pdf": "pdf",
    ".dxf": "dxf",
    ".ifc": "ifc",
}


CONFLICT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("superseded", re.compile(r"\bsupersed(?:e|ed|es|ing)\b", re.IGNORECASE)),
    ("rev", re.compile(r"\brev\b", re.IGNORECASE)),
    ("revision", re.compile(r"\brevisions?\b", re.IGNORECASE)),
    ("rfi", re.compile(r"\brfi\b", re.IGNORECASE)),
    ("addendum", re.compile(r"\baddend(?:um|a)\b", re.IGNORECASE)),
    ("accepted", re.compile(r"\baccepted\b", re.IGNORECASE)),
    ("record set", re.compile(r"\brecord\s+set\b", re.IGNORECASE)),
    ("differ", re.compile(r"\bdiffer(?:s|ed|ing)?\b", re.IGNORECASE)),
    ("void", re.compile(r"\bvoid(?:s|ed|ing)?\b", re.IGNORECASE)),
    ("as-built", re.compile(r"\bas[- ]built\b", re.IGNORECASE)),
    ("replaced by", re.compile(r"\breplaced\s+by\b", re.IGNORECASE)),
    ("override", re.compile(r"\boverrid(?:e|es|den|ing)\b", re.IGNORECASE)),
)


@dataclass
class Parsed:
    status: str = "ok"
    rules: list[dict[str, str]] = field(default_factory=list)
    tables: list[dict[str, Any]] = field(default_factory=list)
    cad: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    conflicts_truncated: bool = False
    flags: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class _BoundedList:
    """A list whose compact JSON serialization never exceeds a byte limit."""

    def __init__(self, limit: int, max_items: int | None = None):
        self.limit = limit
        self.max_items = max_items
        self.items: list[Any] = []
        self.size = 2
        self.dropped = 0

    def add(self, item: Any) -> bool:
        if self.max_items is not None and len(self.items) >= self.max_items:
            self.dropped += 1
            return False
        size = len(_dumps(item).encode("utf-8")) + (1 if self.items else 0)
        if self.size + size > self.limit:
            self.dropped += 1
            return False
        self.items.append(item)
        self.size += size
        return True


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _clip_text(text: str, limit: int) -> str:
    return text[:limit] if len(text) > limit else text


def _short(exc: BaseException) -> str:
    message = _clip_text(" ".join(str(exc).split()), 180)
    return message or type(exc).__name__


def _warn(warnings: list[str], message: str) -> None:
    if len(warnings) >= MAX_WARNINGS:
        return
    text = _clip_text(" ".join(str(message).split()), MAX_WARNING_CHARS)
    if text:
        warnings.append(text)


def _add_rule(parsed: Parsed, rel: str, text: str) -> None:
    text = " ".join(text.split())
    if not text or len(parsed.rules) >= MAX_RULES_PER_FILE:
        return
    parsed.rules.append({"source": rel, "text": _clip_text(text, MAX_RULE_CHARS)})


def _add_flag(parsed: Parsed, flag: str) -> None:
    if flag not in parsed.flags:
        parsed.flags.append(flag)


def _conflict_kind(text: str) -> str | None:
    for kind, pattern in CONFLICT_PATTERNS:
        if pattern.search(text):
            return kind
    return None


def _scan_conflict(parsed: Parsed, rel: str, line: int, text: str) -> None:
    kind = _conflict_kind(text)
    if kind is None:
        return
    if len(parsed.conflicts) >= MAX_INDEX_ENTRIES:
        parsed.conflicts_truncated = True
        return
    token = hashlib.sha256(f"{rel}\n{line}\n{text}".encode()).hexdigest()[:12]
    parsed.conflicts.append(
        {
            "id": f"conflict-{token}",
            "source": rel,
            "line": line,
            "anchor": f"{rel}:{line}",
            "kind": kind,
            "text": text,
        }
    )


def _read_capped(path: Path, limit: int) -> tuple[bytes, bool]:
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    return data[:limit], len(data) > limit


def _zip_entry(archive: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_XML_BYTES:
        raise ValueError(f"{name} exceeds the XML size limit")
    return archive.read(info)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _text_of(element: ET.Element) -> str:
    return "".join(
        node.text or "" for node in element.iter() if _local(node.tag) == "t"
    )


def _docx_table(table: ET.Element) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in _children(table, "tr"):
        if len(rows) >= MAX_TABLE_ROWS:
            break
        cells = [
            _clip_text(" ".join(_text_of(cell).split()), MAX_CELL_CHARS)
            for cell in _children(row, "tc")[:MAX_TABLE_COLS]
        ]
        if cells:
            rows.append(cells)
    return rows


def _parse_docx(path: Path, rel: str) -> Parsed:
    parsed = Parsed()
    with zipfile.ZipFile(path) as archive:
        data = _zip_entry(archive, "word/document.xml")
    if data is None:
        raise ValueError("missing word/document.xml")
    root = ET.fromstring(data)
    body = next((child for child in root if _local(child.tag) == "body"), root)
    line_no = 0

    def walk(node: ET.Element) -> None:
        nonlocal line_no
        for child in node:
            tag = _local(child.tag)
            if tag == "tbl":
                rows = _docx_table(child)
                if rows and len(parsed.tables) < MAX_TABLES_PER_FILE:
                    name = f"table_{len(parsed.tables) + 1}"
                    parsed.tables.append({"source": rel, "name": name, "rows": rows})
            elif tag == "p":
                line_no += 1
                text = _text_of(child)
                _add_rule(parsed, rel, text)
                _scan_conflict(parsed, rel, line_no, text)
            else:
                walk(child)

    walk(body)
    return parsed


def _xlsx_shared_strings(archive: zipfile.ZipFile) -> list[str]:
    data = _zip_entry(archive, "xl/sharedStrings.xml")
    if data is None:
        return []
    root = ET.fromstring(data)
    return [_text_of(item) for item in root if _local(item.tag) == "si"]


def _xlsx_sheets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    rels: dict[str, str] = {}
    rel_data = _zip_entry(archive, "xl/_rels/workbook.xml.rels")
    if rel_data is not None:
        for rel in ET.fromstring(rel_data):
            if _local(rel.tag) != "Relationship":
                continue
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if not rid or not target:
                continue
            target = target.lstrip("/")
            rels[rid] = target if target.startswith("xl/") else f"xl/{target}"
    sheets: list[tuple[str, str]] = []
    workbook = _zip_entry(archive, "xl/workbook.xml")
    if workbook is not None:
        for element in ET.fromstring(workbook).iter():
            if _local(element.tag) != "sheet":
                continue
            name = element.attrib.get("name") or f"sheet{len(sheets) + 1}"
            rel_id = next(
                (
                    value
                    for key, value in element.attrib.items()
                    if key == "r:id" or key.endswith("}id")
                ),
                None,
            )
            target = rels.get(rel_id) if rel_id else None
            if target is None:
                target = f"xl/worksheets/sheet{len(sheets) + 1}.xml"
            sheets.append((name, target))
    if not sheets:
        for name in sorted(archive.namelist()):
            if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name):
                sheets.append((Path(name).stem, name))
    return sheets


def _col_index(ref: str) -> int:
    letters = ""
    for char in ref:
        if not char.isalpha():
            break
        letters += char.upper()
    if not letters:
        return -1
    value = 0
    for char in letters:
        value = value * 26 + (ord(char) - 64)
    return value - 1


def _xlsx_cell(cell: ET.Element, shared: list[str]) -> str:
    cell_type = cell.attrib.get("t", "n")
    if cell_type == "inlineStr":
        return _clip_text(_text_of(cell), MAX_CELL_CHARS)
    value = next((node.text or "" for node in cell if _local(node.tag) == "v"), "")
    if cell_type == "s":
        if not value:
            return ""
        try:
            text = shared[int(value)]
        except (ValueError, IndexError) as exc:
            raise ValueError(f"bad shared string index {value!r}") from exc
    elif cell_type == "b":
        text = "TRUE" if value.strip() == "1" else "FALSE"
    else:
        text = value
    return _clip_text(text, MAX_CELL_CHARS)


def _xlsx_rows(root: ET.Element, shared: list[str]) -> list[list[str]]:
    sheet_data = next(
        (node for node in root.iter() if _local(node.tag) == "sheetData"), None
    )
    if sheet_data is None:
        return []
    rows: list[list[str]] = []
    for row in sheet_data:
        if _local(row.tag) != "row":
            continue
        if len(rows) >= MAX_TABLE_ROWS:
            break
        values: dict[int, str] = {}
        auto_col = 0
        for cell in _children(row, "c"):
            col = _col_index(cell.attrib.get("r", ""))
            if col < 0:
                col = auto_col
            auto_col = col + 1
            if col >= MAX_TABLE_COLS:
                break
            values[col] = _xlsx_cell(cell, shared)
        if values:
            width = min(max(values) + 1, MAX_TABLE_COLS)
            rows.append([values.get(index, "") for index in range(width)])
    return rows


def _parse_xlsx_zip(path: Path, rel: str) -> Parsed:
    parsed = Parsed()
    with zipfile.ZipFile(path) as archive:
        shared = _xlsx_shared_strings(archive)
        sheets = _xlsx_sheets(archive)
        for name, target in sheets:
            if len(parsed.tables) >= MAX_TABLES_PER_FILE:
                break
            data = _zip_entry(archive, target)
            if data is None:
                parsed.warnings.append(f"{rel}: missing worksheet {target}")
                continue
            rows = _xlsx_rows(ET.fromstring(data), shared)
            if rows:
                parsed.tables.append({"source": rel, "name": name, "rows": rows})
    return parsed


def _xlsx_optional_openpyxl(path: Path, rel: str) -> Parsed | None:
    try:
        import openpyxl
    except ImportError:
        return None
    parsed = Parsed()
    book = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        for sheet in book.worksheets[:MAX_TABLES_PER_FILE]:
            rows: list[list[str]] = []
            for raw_row in sheet.iter_rows(
                max_row=MAX_TABLE_ROWS,
                max_col=MAX_TABLE_COLS,
                values_only=True,
            ):
                row = [
                    _clip_text("" if value is None else str(value), MAX_CELL_CHARS)
                    for value in raw_row
                ]
                if any(row):
                    rows.append(row)
            if rows:
                parsed.tables.append({"source": rel, "name": sheet.title, "rows": rows})
    finally:
        book.close()
    return parsed


def _parse_xlsx(path: Path, rel: str) -> Parsed:
    try:
        return _parse_xlsx_zip(path, rel)
    except Exception as exc:  # optional openpyxl fallback for zip parsing quirks
        fallback = _xlsx_optional_openpyxl(path, rel)
        if fallback is None:
            raise
        fallback.warnings.append(
            f"{rel}: zip/XML parse failed, used optional openpyxl: {_short(exc)}"
        )
        return fallback


def _pdf_pages(path: Path) -> list[str] | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        PdfReader = None
    if PdfReader is not None:
        reader = PdfReader(str(path))
        return [page.extract_text() or "" for page in reader.pages]
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf
        except ImportError:
            return None
    document = pymupdf.open(str(path))
    try:
        return [page.get_text("text") or "" for page in document]
    finally:
        document.close()


def _parse_pdf(path: Path, rel: str) -> Parsed:
    parsed = Parsed()
    pages: list[str] | None = None
    try:
        pages = _pdf_pages(path)
    except Exception as exc:  # noqa: BLE001 - optional parsers raise library-specific errors
        parsed.warnings.append(f"{rel}: optional PDF parser failed: {_short(exc)}")
    if pages is None:
        data, truncated = _read_capped(path, MAX_SCAN_BYTES)
        if not data.lstrip().startswith(b"%PDF-"):
            raise ValueError("missing %PDF header")
        if truncated:
            parsed.warnings.append(f"{rel}: PDF byte scan truncated")
        if re.search(rb"/Subtype\s*/Image\b", data):
            _add_flag(parsed, NEEDS_VISUAL_INSPECTION)
        parsed.warnings.append(
            f"{rel}: optional PDF parser unavailable; used byte scan"
        )
        return parsed
    line_no = 0
    for text in pages:
        if not text.strip():
            _add_flag(parsed, NEEDS_VISUAL_INSPECTION)
            continue
        for line in text.splitlines():
            line_no += 1
            _add_rule(parsed, rel, line)
            _scan_conflict(parsed, rel, line_no, line)
    return parsed


def _parse_dxf(path: Path, rel: str) -> Parsed:
    parsed = Parsed()
    data, _ = _read_capped(path, MAX_TEXT_BYTES)
    lines = data.decode("utf-8", errors="replace").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines or len(lines) % 2:
        raise ValueError("truncated DXF group codes")
    pairs: list[tuple[int, str]] = []
    for index in range(0, len(lines), 2):
        try:
            code = int(lines[index].strip())
        except ValueError as exc:
            raise ValueError(f"bad DXF group code on line {index + 1}") from exc
        pairs.append((code, lines[index + 1].strip()))
    layers: set[str] = set()
    entities: Counter[str] = Counter()
    texts: list[str] = []
    section = ""
    table_entity = ""
    current_entity = ""
    expect_section_name = False
    saw_section = False
    saw_eof = False
    for code, value in pairs:
        if code == 0 and value == "SECTION":
            saw_section = True
            expect_section_name = True
            current_entity = ""
            continue
        if expect_section_name and code == 2:
            section = value
            expect_section_name = False
            continue
        if code == 0 and value == "ENDSEC":
            section = ""
            current_entity = ""
            continue
        if code == 0 and value == "EOF":
            saw_eof = True
            break
        if section == "TABLES":
            if code == 0:
                table_entity = value
            elif code == 2 and table_entity == "LAYER" and value:
                layers.add(value)
        elif section == "ENTITIES":
            if code == 0:
                current_entity = value
                entities[value] += 1
            elif code == 8 and value:
                layers.add(value)
            elif (
                code == 1
                and value
                and current_entity in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
                and len(texts) < MAX_CAD_TEXTS
            ):
                texts.append(_clip_text(" ".join(value.split()), MAX_CELL_CHARS))
    if not saw_section or not saw_eof:
        raise ValueError("incomplete DXF structure")
    entry: dict[str, Any] = {
        "source": rel,
        "format": "dxf",
        "layers": sorted(layers)[:MAX_CAD_KEYS],
        "entities": dict(sorted(entities.items())[:MAX_CAD_KEYS]),
    }
    if texts:
        entry["texts"] = texts
    parsed.cad.append(entry)
    return parsed


def _step_statements(text: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    in_quotes = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == "'":
            current.append(char)
            if in_quotes and index + 1 < len(text) and text[index + 1] == "'":
                current.append("'")
                index += 2
                continue
            in_quotes = not in_quotes
        elif char == ";" and not in_quotes:
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []
        else:
            current.append(char)
        index += 1
    if in_quotes:
        raise ValueError("unterminated IFC string")
    tail = "".join(current).strip()
    if tail:
        raise ValueError("unterminated IFC statement")
    return statements


def _is_guid(value: str) -> bool:
    return len(value) == 22 and all(char.isalnum() or char in "_$" for char in value)


def _parse_ifc(path: Path, rel: str) -> Parsed:
    parsed = Parsed()
    data, _ = _read_capped(path, MAX_TEXT_BYTES)
    text = data.decode("utf-8", errors="replace")
    if not text.lstrip().startswith("ISO-10303-21;"):
        raise ValueError("missing ISO-10303-21 header")
    schema_match = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)
    schema = schema_match.group(1) if schema_match else ""
    data_match = re.search(r"\bDATA\s*;(.*?)\bENDSEC\s*;", text, re.DOTALL)
    if data_match is None:
        raise ValueError("missing DATA section")
    body = re.sub(r"/\*.*?\*/", "", data_match.group(1), flags=re.DOTALL)
    entities: Counter[str] = Counter()
    names: list[str] = []
    for statement in _step_statements(body):
        match = re.match(
            r"^#\d+\s*=\s*([A-Za-z0-9_]+)\s*\((.*)\)\s*$", statement, re.DOTALL
        )
        if match is None:
            raise ValueError(f"malformed IFC entity: {statement[:40]}")
        entities[match.group(1).upper()] += 1
        for raw in re.findall(r"'((?:[^']|'')*)'", match.group(2)):
            value = raw.replace("''", "'")
            if not _is_guid(value) and len(names) < MAX_CAD_NAMES:
                names.append(_clip_text(value, MAX_CELL_CHARS))
    if not entities:
        raise ValueError("no IFC entities")
    parsed.cad.append(
        {
            "source": rel,
            "format": "ifc",
            "schema": schema,
            "entities": dict(sorted(entities.items())[:MAX_CAD_KEYS]),
            "names": names,
        }
    )
    return parsed


def _parse_text(path: Path, rel: str) -> Parsed:
    parsed = Parsed()
    data, truncated = _read_capped(path, MAX_TEXT_BYTES)
    if truncated:
        parsed.warnings.append(f"{rel}: text truncated at {MAX_TEXT_BYTES} bytes")
    for line_no, line in enumerate(
        data.decode("utf-8", errors="replace").splitlines(), 1
    ):
        _add_rule(parsed, rel, line)
        _scan_conflict(parsed, rel, line_no, line)
    return parsed


def _parse_file(path: Path, rel: str, kind: str) -> Parsed:
    if kind == "docx":
        return _parse_docx(path, rel)
    if kind == "xlsx":
        return _parse_xlsx(path, rel)
    if kind == "pdf":
        return _parse_pdf(path, rel)
    if kind == "dxf":
        return _parse_dxf(path, rel)
    if kind == "ifc":
        return _parse_ifc(path, rel)
    return _parse_text(path, rel)


def _parse_with_timeout(path: Path, rel: str, kind: str, timeout: float) -> Parsed:
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["parsed"] = _parse_file(path, rel, kind)
        except Exception as exc:  # noqa: BLE001 - never let one file abort the digest
            box["error"] = exc

    worker = threading.Thread(target=target, name=f"ple-parse-{rel}", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return Parsed(
            status="timeout",
            warnings=[f"{rel}: parse timeout after {timeout:g}s"],
        )
    error = box.get("error")
    if error is not None:
        return Parsed(
            status="error",
            warnings=[f"{rel}: corrupt {kind}: {_short(error)}"],
        )
    return box.get("parsed", Parsed(status="error", warnings=[f"{rel}: no result"]))


def _kind_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in KIND_BY_SUFFIX:
        return KIND_BY_SUFFIX[suffix]
    if suffix in TEXT_SUFFIXES or path.name.lower() in TEXT_NAMES:
        return "text"
    return "other"


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.write_bytes((_dumps(value) + "\n").encode("utf-8"))


def _fit_stdout(full: dict[str, Any]) -> dict[str, Any]:
    view = {
        key: list(value) if isinstance(value, list) else value
        for key, value in full.items()
    }
    limit = MAX_STDOUT_BYTES - 1
    sections = ("conflicts", "cad", "tables", "rules", "inventory")
    while len(_dumps(view).encode("utf-8")) > limit:
        candidates = [name for name in sections if view.get(name)]
        if candidates:
            target = max(
                candidates,
                key=lambda name: len(_dumps(view[name]).encode("utf-8")),
            )
            view[target].pop()
            continue
        if view.get("warnings"):
            view["warnings"].pop()
            continue
        break
    return view


def _build_index(path: Path, conflicts: list[dict[str, Any]]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        connection = sqlite3.connect(tmp)
        try:
            connection.execute(
                "CREATE VIRTUAL TABLE conflicts USING fts5("
                "id UNINDEXED, source UNINDEXED, line UNINDEXED, "
                "anchor UNINDEXED, kind UNINDEXED, text)"
            )
            connection.executemany(
                "INSERT INTO conflicts (id, source, line, anchor, kind, text) "
                "VALUES (:id, :source, :line, :anchor, :kind, :text)",
                conflicts,
            )
            connection.commit()
        finally:
            connection.close()
        os.replace(tmp, path)
    except (OSError, sqlite3.Error):
        tmp.unlink(missing_ok=True)
        raise


def _fit_lookup(view: dict[str, Any]) -> None:
    while len((_dumps(view) + "\n").encode("utf-8")) > MAX_LOOKUP_BYTES:
        matches = view.get("matches")
        if matches:
            matches.pop()
            view["count"] = len(matches)
            continue
        examples = view.get("examples")
        if examples:
            examples.pop()
            continue
        break


def lookup(
    query: str | None,
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    top_k: int = 10,
    examples: bool = False,
) -> dict[str, Any]:
    top_k = max(1, min(top_k, MAX_TOP_K))
    view: dict[str, Any] = {
        "query": _clip_text("" if query is None else query, MAX_QUERY_CHARS),
        "top_k": top_k,
        "count": 0,
        "matches": [],
    }
    tokens = re.findall(r"\w+", query or "", re.UNICODE)[:MAX_QUERY_TOKENS]
    if query is not None and not tokens:
        view["error"] = "query has no searchable terms"
        return view
    if not tokens and not examples:
        view["error"] = "query is empty"
        return view
    path = Path(tools_dir) / "index.db"
    if not path.is_file():
        view["error"] = f"index not found: {path}"
        return view
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        view["error"] = f"index unavailable: {_short(exc)}"
        return view
    try:
        if tokens:
            match_query = " ".join(f'"{token}"' for token in tokens)
            rows = connection.execute(
                "SELECT id, source, line, anchor, kind, text, "
                "bm25(conflicts) AS score FROM conflicts "
                "WHERE conflicts MATCH ? "
                "ORDER BY score, source, line LIMIT ?",
                (match_query, top_k),
            ).fetchall()
            view["matches"] = [
                {
                    "id": row[0],
                    "source": row[1],
                    "line": row[2],
                    "anchor": row[3],
                    "kind": row[4],
                    "text": row[5],
                    "score": round(float(row[6]), 4),
                }
                for row in rows
            ]
            view["count"] = len(view["matches"])
        if examples:
            rows = connection.execute(
                "SELECT id, anchor, text FROM conflicts ORDER BY source, line LIMIT ?",
                (top_k,),
            ).fetchall()
            view["examples"] = [
                {"id": row[0], "anchor": row[1], "text": row[2]} for row in rows
            ]
    except sqlite3.Error as exc:
        view["matches"] = []
        view["count"] = 0
        view["error"] = f"query failed: {_short(exc)}"
    finally:
        connection.close()
    _fit_lookup(view)
    return view


def digest(
    source: str | os.PathLike[str],
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    timeout: float = PARSE_TIMEOUT_SEC,
) -> dict[str, Any]:
    root = Path(source)
    if not root.is_dir():
        raise ValueError(f"source is not a directory: {root}")
    tools = Path(tools_dir)
    tools_resolved = tools.resolve()
    inventory = _BoundedList(MAX_INVENTORY_BYTES)
    rules = _BoundedList(MAX_RULES_BYTES)
    tables = _BoundedList(MAX_TABLES_BYTES)
    cad = _BoundedList(MAX_CAD_BYTES)
    conflicts = _BoundedList(MAX_CONFLICTS_BYTES, MAX_CONFLICT_ENTRIES)
    indexed = _BoundedList(MAX_INDEX_BYTES, MAX_INDEX_ENTRIES)
    warnings: list[str] = []
    hashes: dict[str, str] = {}

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            name for name in dirnames if not (Path(dirpath) / name).is_symlink()
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.is_symlink() or not path.is_file():
                continue
            if path.resolve().is_relative_to(tools_resolved):
                continue
            files.append(path)
    files.sort(key=lambda path: path.relative_to(root).as_posix())

    for path in files:
        rel = path.relative_to(root).as_posix()
        kind = _kind_for(path)
        try:
            size = path.stat().st_size
            sha256 = _sha256_file(path)
        except OSError as exc:
            _warn(warnings, f"{rel}: unreadable: {_short(exc)}")
            inventory.add(
                {
                    "path": rel,
                    "kind": kind,
                    "status": "error",
                }
            )
            continue
        hashes[rel] = sha256
        entry: dict[str, Any] = {
            "path": rel,
            "size": size,
            "sha256": sha256,
            "kind": kind,
            "status": "ok",
        }
        if kind == "other":
            entry["status"] = "unsupported"
            inventory.add(entry)
            continue
        parsed = _parse_with_timeout(path, rel, kind, timeout)
        for message in parsed.warnings:
            _warn(warnings, message)
        if parsed.conflicts_truncated:
            _warn(warnings, f"{rel}: index truncated at {MAX_INDEX_ENTRIES} entries")
        entry["status"] = parsed.status
        if parsed.flags:
            entry["flags"] = parsed.flags
        inventory.add(entry)
        for rule in parsed.rules:
            rules.add(rule)
        for conflict in parsed.conflicts:
            conflicts.add(conflict)
            indexed.add(conflict)
        for table in parsed.tables:
            tables.add(table)
        for item in parsed.cad:
            cad.add(item)

    sections = (
        ("inventory", inventory),
        ("rules", rules),
        ("tables", tables),
        ("cad", cad),
        ("conflicts", conflicts),
        ("index", indexed),
    )
    for name, section in sections:
        if section.dropped:
            if (
                section.max_items is not None
                and len(section.items) >= section.max_items
            ):
                _warn(warnings, f"{name} truncated at {section.max_items} entries")
            else:
                _warn(warnings, f"{name} truncated at {section.limit} bytes")

    tools.mkdir(parents=True, exist_ok=True)
    try:
        _build_index(tools / "index.db", indexed.items)
    except (OSError, sqlite3.Error) as exc:
        _warn(warnings, f"index.db: {_short(exc)}")
    full = {
        "root": str(root),
        "inventory": inventory.items,
        "rules": rules.items,
        "tables": tables.items,
        "cad": cad.items,
        "conflicts": conflicts.items,
        "warnings": warnings,
    }
    _write_json(tools / "initial_hashes.json", hashes)
    _write_json(tools / "digest_full.json", full)
    return _fit_stdout(full)


def _renderer_name(name: str | None) -> str:
    requested = (name or RENDERER_NAME).strip().lower()
    if requested != RENDERER_NAME:
        raise ValueError(
            f"unsupported renderer: {requested} (supported: {RENDERER_NAME})"
        )
    return requested


def _renderer() -> Any:
    try:
        import pymupdf

        return pymupdf
    except ImportError:
        pass
    try:
        import fitz as pymupdf

        return pymupdf
    except ImportError:
        raise ValueError(
            f"renderer unavailable: optional {RENDERER_NAME} is not installed"
        ) from None


def _render_png(module: Any, page: Any) -> tuple[bytes, int, int]:
    rect = page.rect
    longest = max(float(rect.width), float(rect.height))
    if longest <= 0:
        raise ValueError("invalid page: empty page area")
    scale = MAX_IMAGE_EDGE / longest
    for _ in range(32):
        pixmap = page.get_pixmap(matrix=module.Matrix(scale, scale), alpha=False)
        width, height = int(pixmap.width), int(pixmap.height)
        data = pixmap.tobytes("png")
        if max(width, height) > MAX_IMAGE_EDGE:
            scale *= MAX_IMAGE_EDGE / max(width, height)
            continue
        if len(data) >= MAX_IMAGE_BYTES:
            ratio = (MAX_IMAGE_BYTES / len(data)) ** 0.5 * 0.95
            scale *= min(0.9, ratio)
            continue
        if width < 1 or height < 1:
            break
        return data, width, height
    raise ValueError(
        f"cannot render page within {MAX_IMAGE_EDGE} px and {MAX_IMAGE_BYTES} bytes"
    )


def render_crop(
    pdf: str | os.PathLike[str],
    page: int,
    out: str | os.PathLike[str],
    renderer: str | None = None,
) -> dict[str, Any]:
    """Renders one PDF page as a PNG within the vision size limits."""
    _renderer_name(renderer)
    source = Path(pdf)
    if not source.is_file():
        raise ValueError(f"PDF not found: {source}")
    if page < 1:
        raise ValueError(f"invalid page: {page} (pages start at 1)")
    module = _renderer()
    try:
        document = module.open(str(source))
    except Exception as exc:
        raise ValueError(f"cannot open PDF {source}: {_short(exc)}") from exc
    try:
        count = int(document.page_count)
        if page > count:
            raise ValueError(f"invalid page {page}: PDF has {count} page(s)")
        data, width, height = _render_png(module, document[page - 1])
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"cannot render page {page}: {_short(exc)}") from exc
    finally:
        document.close()
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {
        "pdf": str(source),
        "page": page,
        "out": str(target),
        "renderer": RENDERER_NAME,
        "width": width,
        "height": height,
        "bytes": len(data),
    }


def _validate_label(label: Any) -> str:
    if not isinstance(label, str) or SNAPSHOT_LABEL_RE.fullmatch(label) is None:
        raise ValueError(f"invalid snapshot label: {label!r}")
    return label


def _safe_rel(rel: Any) -> str:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel:
        raise ValueError(f"unsafe path: {rel!r}")
    if rel.startswith("/") or rel.endswith("/"):
        raise ValueError(f"unsafe path: {rel!r}")
    if any(part in ("", ".", "..") for part in rel.split("/")):
        raise ValueError(f"unsafe path: {rel!r}")
    return rel


def _validate_sha(value: Any) -> str:
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"invalid sha256: {value!r}")
    return value


def _safe_path(base: Path, rel: str) -> Path:
    rel = _safe_rel(rel)
    if base.is_symlink():
        raise ValueError(f"symlink directory: {base.name}")
    base_resolved = base.resolve()
    current = base
    for part in rel.split("/"):
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlink in path: {rel}")
    if not current.resolve().is_relative_to(base_resolved):
        raise ValueError(f"path escapes directory: {rel}")
    return current


def _load_baseline(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing baseline hashes: {path}")
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"corrupt baseline hashes: {_short(exc)}") from exc
    if not isinstance(data, dict):
        raise TypeError("corrupt baseline hashes: expected object")
    return {_safe_rel(rel): _validate_sha(sha) for rel, sha in data.items()}


def _load_manifest(snap_dir: Path, label: str) -> dict[str, Any]:
    if snap_dir.is_symlink():
        raise ValueError(f"corrupt snapshot: {label} directory is a symlink")
    path = snap_dir / "manifest.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing snapshot manifest: {label}")
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"corrupt manifest for {label}: {_short(exc)}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"corrupt manifest for {label}: unsupported version")
    if data.get("label") != label:
        raise ValueError(f"corrupt manifest for {label}: label mismatch")
    root = data.get("root")
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise ValueError(f"corrupt manifest for {label}: invalid root")
    files_raw = data.get("files")
    stored_raw = data.get("stored")
    deleted_raw = data.get("deleted")
    if (
        not isinstance(files_raw, dict)
        or not isinstance(stored_raw, dict)
        or not isinstance(deleted_raw, list)
    ):
        raise TypeError(f"corrupt manifest for {label}: invalid sections")
    files = {_safe_rel(rel): _validate_sha(sha) for rel, sha in files_raw.items()}
    stored = {_safe_rel(rel): _validate_sha(sha) for rel, sha in stored_raw.items()}
    deleted = [_safe_rel(rel) for rel in deleted_raw]
    if len(set(deleted)) != len(deleted):
        raise ValueError(f"corrupt manifest for {label}: duplicate deleted entries")
    for rel, sha in stored.items():
        if files.get(rel) != sha:
            raise ValueError(f"corrupt manifest for {label}: stored hash mismatch")
    for rel in deleted:
        if rel in files:
            raise ValueError(f"corrupt manifest for {label}: deleted file present")
    return {"root": root, "files": files, "stored": stored, "deleted": deleted}


def _scan_tree(root: Path, excluded: tuple[Path, ...] = ()) -> dict[str, Path]:
    root = root.resolve()
    excluded_resolved = []
    for path in excluded:
        resolved = path.resolve()
        if resolved != root and resolved.is_relative_to(root):
            excluded_resolved.append(resolved)
    files: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            path = base / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                if not path.resolve().is_relative_to(root):
                    raise ValueError(f"symlink escapes root: {rel}")
                continue
            if any(path.resolve().is_relative_to(ex) for ex in excluded_resolved):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            path = base / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                if not path.resolve().is_relative_to(root):
                    raise ValueError(f"symlink escapes root: {rel}")
                continue
            if not path.is_file():
                continue
            if any(path.resolve().is_relative_to(ex) for ex in excluded_resolved):
                continue
            files[_safe_rel(rel)] = path
    return files


def _store_baseline_blob(tools: Path, sha: str, source: Path) -> None:
    blob = _safe_path(tools / "baseline", sha)
    if blob.is_file() and _sha256_file(blob) == sha:
        return
    blob.parent.mkdir(parents=True, exist_ok=True)
    temp = blob.with_name(f".{sha}.tmp")
    if temp.is_symlink() or temp.exists():
        temp.unlink()
    shutil.copyfile(source, temp)
    if _sha256_file(temp) != sha:
        temp.unlink(missing_ok=True)
        raise ValueError(f"baseline copy verification failed: {sha}")
    os.replace(temp, blob)


def _copy_verified(source: Path, dest: Path, expected_sha: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    if _sha256_file(dest) != expected_sha:
        raise ValueError(f"backup verification failed: {dest.name}")


def _check_restore_ancestors(root: Path, rel: str, removable: set[str]) -> None:
    current = root
    current_rel = ""
    for part in rel.split("/")[:-1]:
        current_rel = f"{current_rel}/{part}" if current_rel else part
        current = current / part
        if current.is_symlink():
            raise ValueError(f"symlink in path: {rel}")
        if not current.exists() or current.is_dir():
            continue
        if current_rel not in removable:
            raise ValueError(f"cannot replace non-directory path: {current_rel}")


def snapshot_save(
    label: str,
    source: str | os.PathLike[str] = APP_ROOT,
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    snapshots_dir: str | os.PathLike[str] = SNAPSHOTS_DIR,
) -> dict[str, Any]:
    """Save manifest.json plus changed files only, relative to baseline."""
    label = _validate_label(label)
    root = Path(source).resolve()
    if not root.is_dir():
        raise ValueError(f"source is not a directory: {root}")
    tools = Path(tools_dir)
    snapshots = Path(snapshots_dir)
    baseline = _load_baseline(tools / "initial_hashes.json")
    current = _scan_tree(root, excluded=(tools, snapshots))
    hashes = {rel: _sha256_file(path) for rel, path in current.items()}
    # Keep unchanged baseline originals recoverable without copying them into snapshots.
    for rel in sorted(hashes):
        sha = hashes[rel]
        if baseline.get(rel) == sha:
            _store_baseline_blob(tools, sha, current[rel])
    snapshots.mkdir(parents=True, exist_ok=True)
    temp = snapshots / f".{label}.tmp"
    if temp.is_symlink() or temp.exists():
        if temp.is_symlink():
            temp.unlink()
        else:
            shutil.rmtree(temp)
    try:
        files_dir = temp / "files"
        files_dir.mkdir(parents=True)
        stored: dict[str, str] = {}
        for rel in sorted(hashes):
            sha = hashes[rel]
            if baseline.get(rel) == sha:
                continue
            dest = files_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(current[rel], dest)
            if _sha256_file(dest) != sha:
                raise ValueError(f"snapshot copy verification failed: {rel}")
            stored[rel] = sha
        manifest = {
            "version": 1,
            "label": label,
            "root": str(root),
            "files": hashes,
            "stored": stored,
            "deleted": sorted(rel for rel in baseline if rel not in hashes),
        }
        _write_json(temp / "manifest.json", manifest)
        final = snapshots / label
        if final.is_symlink() or final.exists():
            if final.is_symlink():
                final.unlink()
            else:
                shutil.rmtree(final)
        os.replace(temp, final)
    except Exception:
        if temp.is_symlink():
            temp.unlink()
        elif temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
        raise
    return {
        "label": label,
        "root": str(root),
        "files": len(hashes),
        "stored": sorted(stored),
        "deleted": manifest["deleted"],
        "manifest": str(final / "manifest.json"),
    }


def snapshot_restore(
    label: str,
    source: str | os.PathLike[str] | None = None,
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    snapshots_dir: str | os.PathLike[str] = SNAPSHOTS_DIR,
) -> dict[str, Any]:
    """Restore a snapshot after validating manifest, paths and hashes."""
    label = _validate_label(label)
    tools = Path(tools_dir)
    snapshots = Path(snapshots_dir)
    snap_dir = snapshots / label
    manifest = _load_manifest(snap_dir, label)
    baseline = _load_baseline(tools / "initial_hashes.json")
    files = manifest["files"]
    stored = manifest["stored"]
    deleted = manifest["deleted"]
    if set(deleted) != set(baseline) - set(files):
        raise ValueError("corrupt manifest: deleted list does not match baseline")
    for rel, sha in files.items():
        if rel not in stored and baseline.get(rel) != sha:
            raise ValueError(f"corrupt manifest: {rel} has no saved copy")
    snap_files = snap_dir / "files"
    blobs: dict[str, Path] = {}
    for rel, sha in stored.items():
        blob = _safe_path(snap_files, rel)
        if not blob.is_file():
            raise ValueError(f"corrupt snapshot: missing file {rel}")
        if _sha256_file(blob) != sha:
            raise ValueError(f"corrupt snapshot: hash mismatch for {rel}")
        blobs[rel] = blob
    manifest_root = Path(manifest["root"])
    if source is not None:
        root = Path(source).resolve()
        if root != manifest_root.resolve():
            raise ValueError("source does not match snapshot root")
    else:
        root = manifest_root.resolve()
    if root == Path("/") or not root.is_dir():
        raise ValueError(f"snapshot root is not usable: {root}")
    current_paths = _scan_tree(root, excluded=(tools, snapshots))
    current_hashes = {rel: _sha256_file(path) for rel, path in current_paths.items()}
    restore_plans: list[tuple[str, Path, Path]] = []
    for rel in sorted(files):
        expected = files[rel]
        if current_hashes.get(rel) == expected:
            continue
        if rel in stored:
            src = blobs[rel]
        else:
            src = _safe_path(tools / "baseline", expected)
            if not src.is_file() or _sha256_file(src) != expected:
                raise ValueError(f"missing baseline copy for {rel}")
        target = _safe_path(root, rel)
        if target.exists() and (target.is_symlink() or not target.is_file()):
            raise ValueError(f"cannot replace non-regular file: {rel}")
        restore_plans.append((rel, src, target))
    remove_plans: list[tuple[str, Path]] = []
    for rel in sorted(current_hashes):
        if rel in baseline or rel in files:
            continue
        target = _safe_path(root, rel)
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"cannot remove non-regular file: {rel}")
        remove_plans.append((rel, target))
    removable = {rel for rel, _target in remove_plans}
    for rel, _src, _target in restore_plans:
        _check_restore_ancestors(root, rel, removable)
    # Preserve recoverable copies of affected originals before any mutation.
    backup_rels: list[str] = []
    for rel, _src, target in restore_plans:
        if not target.exists():
            continue
        backup = _safe_path(snapshots, f"_originals/{label}/{rel}")
        _copy_verified(target, backup, current_hashes[rel])
        backup_rels.append(rel)
    for rel, target in remove_plans:
        backup = _safe_path(snapshots, f"_originals/{label}/{rel}")
        _copy_verified(target, backup, current_hashes[rel])
        backup_rels.append(rel)
    for _rel, target in remove_plans:
        target.unlink()
    for _rel, target in remove_plans:
        parent = target.parent
        while parent != root and parent.is_dir():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    for rel, src, target in restore_plans:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
                shutil.copyfileobj(inp, out)
            if _sha256_file(temp_path) != files[rel]:
                raise ValueError(f"restore copy verification failed: {rel}")
            os.replace(temp_path, target)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
    after_paths = _scan_tree(root, excluded=(tools, snapshots))
    after_hashes = {rel: _sha256_file(path) for rel, path in after_paths.items()}
    for rel, expected in files.items():
        if after_hashes.get(rel) != expected:
            raise ValueError(f"restore verification failed for {rel}")
    leftovers = sorted(
        rel for rel in after_hashes if rel not in baseline and rel not in files
    )
    if leftovers:
        raise ValueError(f"restore left orphan files: {', '.join(leftovers[:3])}")
    return {
        "label": label,
        "root": str(root),
        "restored": [rel for rel, _src, _target in restore_plans],
        "removed": [rel for rel, _target in remove_plans],
        "backed_up": sorted(backup_rels),
        "backup": str(snapshots / "_originals" / label) if backup_rels else None,
        "verified": True,
    }


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite number: {token}")


def _register_text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"register {label} must be a string")
    if not value.strip():
        raise ValueError(f"register {label} must be a non-empty string")
    return value


def _register_number(value: Any, label: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"register {label} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"register {label} must be finite")
    return value


def _register_artifact(value: Any, app_root: Path, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"register {label} must be a path string")
    rel = _safe_rel(value)
    _safe_path(app_root, rel)
    return rel


def _validate_register(data: Any, app_root: Path) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise TypeError("register must be a JSON object")
    if "expected_artifact" not in data:
        raise ValueError("register expected_artifact is required")
    raw_artifact = data["expected_artifact"]
    expected_artifact: str | list[str]
    if isinstance(raw_artifact, str):
        expected_artifact = _register_artifact(
            raw_artifact, app_root, "expected_artifact"
        )
    elif isinstance(raw_artifact, list):
        if not raw_artifact:
            raise ValueError("register expected_artifact must not be empty")
        expected_artifact = [
            _register_artifact(item, app_root, f"expected_artifact[{index}]")
            for index, item in enumerate(raw_artifact)
        ]
    else:
        raise TypeError(
            "register expected_artifact must be a path string or non-empty list"
        )
    raw_tokens = data.get("verify_tokens", [])
    if not isinstance(raw_tokens, list):
        raise TypeError("register verify_tokens must be a list")
    verify_tokens = [
        _register_text(item, f"verify_tokens[{index}]")
        for index, item in enumerate(raw_tokens)
    ]
    raw_numbers = data.get("verify_numbers", [])
    if not isinstance(raw_numbers, list):
        raise TypeError("register verify_numbers must be a list")
    verify_numbers: list[dict[str, Any]] = []
    for index, item in enumerate(raw_numbers):
        if not isinstance(item, dict):
            raise TypeError(f"register verify_numbers[{index}] must be an object")
        if any(key not in item for key in ("val", "unit", "rel_tol")):
            raise ValueError(
                f"register verify_numbers[{index}] requires val, unit and rel_tol"
            )
        val = _register_number(item["val"], f"verify_numbers[{index}].val")
        unit = _register_text(item["unit"], f"verify_numbers[{index}].unit")
        rel_tol = _register_number(item["rel_tol"], f"verify_numbers[{index}].rel_tol")
        if rel_tol < 0:
            raise ValueError(
                f"register verify_numbers[{index}].rel_tol must be nonnegative"
            )
        verify_numbers.append({"val": val, "unit": unit, "rel_tol": rel_tol})
    raw_conflicts = data.get("conflict_ids", [])
    if not isinstance(raw_conflicts, list):
        raise TypeError("register conflict_ids must be a list")
    conflict_ids = [
        _register_text(item, f"conflict_ids[{index}]")
        for index, item in enumerate(raw_conflicts)
    ]
    return {
        "expected_artifact": expected_artifact,
        "verify_tokens": verify_tokens,
        "verify_numbers": verify_numbers,
        "conflict_ids": conflict_ids,
    }


def _read_register(path: Path, app_root: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"register is a symlink: {path}")
    if not path.is_file():
        raise ValueError(f"register is not a regular file: {path}")
    try:
        if path.stat().st_size > MAX_REGISTER_INPUT_BYTES:
            raise ValueError(f"register exceeds {MAX_REGISTER_INPUT_BYTES} bytes")
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"register unreadable: {_short(exc)}") from exc
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"malformed register JSON: {_short(exc)}") from exc
    return _validate_register(data, app_root)


def _fit_register_summary(summary: dict[str, Any]) -> dict[str, Any]:
    limit = MAX_REGISTER_BYTES - 1
    list_keys = (
        "expected_artifact",
        "verify_tokens",
        "verify_numbers",
        "conflict_ids",
    )
    while len(_dumps(summary).encode("utf-8")) > limit:
        candidates = [
            key
            for key in list_keys
            if isinstance(summary.get(key), list) and summary[key]
        ]
        if candidates:
            target = max(
                candidates,
                key=lambda key: len(_dumps(summary[key]).encode("utf-8")),
            )
            summary[target].pop()
            summary["truncated"] = True
            continue
        strings = [
            key
            for key in ("source", "backup", "expected_artifact")
            if isinstance(summary.get(key), str) and len(summary[key]) > 32
        ]
        if strings:
            target = max(strings, key=lambda key: len(summary[key]))
            summary[target] = summary[target][: len(summary[target]) // 2]
            summary["truncated"] = True
            continue
        break
    return summary


def lock_register(
    source: str | os.PathLike[str] | None = None,
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    app_root: str | os.PathLike[str] = APP_ROOT,
) -> dict[str, Any]:
    """Validate register.json, lock it read-only and keep a tools-side backup."""
    app = Path(app_root)
    tools = Path(tools_dir)
    src = Path(source) if source is not None else app / REGISTER_NAME
    backup = tools / REGISTER_NAME
    if src.is_symlink():
        raise ValueError(f"register is a symlink: {src}")
    if not src.exists():
        return {
            "locked": False,
            "missing": True,
            "source": _clip_text(str(src), 512),
            "backup": _clip_text(str(backup), 512),
        }
    register = _read_register(src, app)
    payload = (_dumps(register) + "\n").encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    tools.mkdir(parents=True, exist_ok=True)
    temp = tools / f".{REGISTER_NAME}.tmp"
    if temp.is_symlink() or temp.exists():
        temp.unlink()
    try:
        temp.write_bytes(payload)
        os.chmod(temp, 0o444)
        os.replace(temp, backup)
        os.chmod(src, 0o444)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
    summary: dict[str, Any] = {
        "locked": True,
        "missing": False,
        "mode": "0444",
        "source": str(src),
        "backup": str(backup),
        "sha256": digest,
        "expected_artifact": register["expected_artifact"],
        "verify_tokens": list(register["verify_tokens"]),
        "verify_numbers": [dict(item) for item in register["verify_numbers"]],
        "conflict_ids": list(register["conflict_ids"]),
        "counts": {
            "verify_tokens": len(register["verify_tokens"]),
            "verify_numbers": len(register["verify_numbers"]),
            "conflict_ids": len(register["conflict_ids"]),
        },
        "truncated": False,
    }
    return _fit_register_summary(summary)


def load_register(
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    app_root: str | os.PathLike[str] = APP_ROOT,
) -> dict[str, Any] | None:
    """Return the validated tools-side register, or None when it is missing."""
    path = Path(tools_dir) / REGISTER_NAME
    if path.is_symlink():
        raise ValueError(f"register backup is a symlink: {path}")
    if not path.exists():
        return None
    return _read_register(path, Path(app_root))


def _instruction_targets(text: str) -> list[str]:
    matches: list[tuple[int, str]] = []
    for pattern in (FILE_TOKEN_RE, APP_TOKEN_RE):
        for match in pattern.finditer(text):
            matches.append((match.start(), match.group(1)))
    matches.sort()
    order: list[str] = []
    action_flags: dict[str, bool] = {}
    for start, token in matches:
        rel = token.strip("`'\"()[]<>.,;:")
        if rel.startswith("/app/"):
            rel = rel[5:]
        elif rel.startswith("./"):
            rel = rel[2:]
        if not rel:
            continue
        try:
            _safe_rel(rel)
        except ValueError:
            continue
        prefix = text[max(0, start - 100) : start]
        segment = re.split(r"[\n;]|(?<=[.!?])\s+", prefix)[-1]
        is_action = bool(ACTION_VERB_RE.search(segment))
        if rel not in action_flags:
            action_flags[rel] = is_action
            order.append(rel)
        else:
            action_flags[rel] = action_flags[rel] or is_action
    chosen = [rel for rel in order if action_flags[rel]] or order
    return chosen


def _is_noise(rel: str) -> bool:
    suffixes = (".tmp", ".temp", ".swp", ".swo", ".bak", ".lock")
    for part in rel.split("/"):
        if not part:
            continue
        if part.startswith((".", "~$")):
            return True
        if part.startswith("#") and part.endswith("#"):
            return True
        if part.endswith("~") or part.lower().endswith(suffixes):
            return True
    return False


def _add_defect(
    defects: list[dict[str, str]], target: str, code: str, message: str
) -> None:
    if len(defects) >= MAX_GATE_DEFECTS:
        return
    defects.append(
        {
            "target": target,
            "code": code,
            "message": _clip_text(" ".join(str(message).split()), MAX_WARNING_CHARS),
        }
    )


def _mark_defect(
    defects: list[dict[str, str]],
    entry: dict[str, Any],
    target: str,
    code: str,
    message: str,
) -> None:
    _add_defect(defects, target, code, message)
    if entry["status"] == "ok":
        entry["status"] = code


def _inspect_xlsx(
    path: Path,
) -> tuple[dict[str, Any] | None, str | None]:
    errors: list[str] = []
    unknown: list[str] = []
    has_formulas = False
    nonempty = False
    try:
        with zipfile.ZipFile(path) as archive:
            shared = _xlsx_shared_strings(archive)
            sheets = _xlsx_sheets(archive)
            if not sheets:
                return None, "no worksheets"
            for name, target in sheets:
                data = _zip_entry(archive, target)
                if data is None:
                    raise ValueError(f"missing worksheet {target}")
                root = ET.fromstring(data)
                sheet_data = next(
                    (node for node in root.iter() if _local(node.tag) == "sheetData"),
                    None,
                )
                if sheet_data is None:
                    continue
                for row in sheet_data:
                    if _local(row.tag) != "row":
                        continue
                    for cell in _children(row, "c"):
                        ref = cell.attrib.get("r", "?")
                        cell_type = cell.attrib.get("t", "n")
                        formula = next(
                            (node for node in cell if _local(node.tag) == "f"), None
                        )
                        raw_v = next(
                            (
                                node.text or ""
                                for node in cell
                                if _local(node.tag) == "v"
                            ),
                            "",
                        )
                        if cell_type == "inlineStr":
                            value = _text_of(cell)
                        elif cell_type == "s":
                            if raw_v:
                                index = int(raw_v)
                                if index < 0 or index >= len(shared):
                                    raise ValueError(
                                        f"bad shared string index {raw_v!r}"
                                    )
                                value = shared[index]
                            else:
                                value = ""
                        elif cell_type == "b":
                            value = "TRUE" if raw_v.strip() == "1" else "FALSE"
                        else:
                            value = raw_v
                        token = value.strip()
                        if token in ERROR_TOKENS and len(errors) < MAX_FORMULA_ISSUES:
                            errors.append(f"{name}!{ref} {token}")
                        if formula is not None:
                            has_formulas = True
                            if (
                                not raw_v.strip()
                                and cell_type != "inlineStr"
                                and len(unknown) < MAX_FORMULA_ISSUES
                            ):
                                unknown.append(f"{name}!{ref}")
                        if token or formula is not None:
                            nonempty = True
    except (OSError, ValueError, zipfile.BadZipFile, ET.ParseError, KeyError) as exc:
        return None, _short(exc)
    return {
        "errors": errors,
        "unknown": unknown,
        "has_formulas": has_formulas,
        "nonempty": nonempty,
    }, None


def _openpyxl_validate(path: Path) -> tuple[list[str], bool]:
    import openpyxl

    book = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    errors: list[str] = []
    nonempty = False
    try:
        for sheet in book.worksheets:
            for row in sheet.iter_rows(values_only=True):
                for value in row:
                    if value is None:
                        continue
                    text = str(value).strip()
                    if not text:
                        continue
                    if text in ERROR_TOKENS:
                        if len(errors) < MAX_FORMULA_ISSUES:
                            errors.append(f"{sheet.title} {text}")
                    else:
                        nonempty = True
    finally:
        book.close()
    return errors, nonempty


def _find_soffice(explicit: str | os.PathLike[str] | None = None) -> str | None:
    if explicit:
        return str(explicit)
    env = os.environ.get("PLE_SOFFICE")
    if env:
        return env
    return shutil.which("soffice") or shutil.which("libreoffice")


def _recalculate_xlsx(
    path: Path,
    rel: str,
    soffice: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    binary = _find_soffice(soffice)
    if binary is None:
        return {
            "status": "unavailable",
            "warnings": [f"{rel}: soffice unavailable; skipped recalculation"],
            "errors": [],
        }
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return {
            "status": "unavailable",
            "warnings": [f"{rel}: openpyxl unavailable; skipped recalculation"],
            "errors": [],
        }
    try:
        with tempfile.TemporaryDirectory(prefix="ple_gate_") as temp:
            base = Path(temp)
            work = base / "input"
            work.mkdir()
            outdir = base / "out"
            outdir.mkdir()
            profile = base / "profile"
            source = work / path.name
            shutil.copyfile(path, source)
            command = [
                binary,
                "--headless",
                "--norestore",
                "--convert-to",
                "xlsx",
                "--outdir",
                str(outdir),
                f"-env:UserInstallation={profile.resolve().as_uri()}",
                str(source),
            ]
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=RECALC_TIMEOUT_SEC,
                check=False,
            )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout).decode(
                    "utf-8", errors="replace"
                )
                detail = _clip_text(" ".join(detail.split()), 120) or "no diagnostic"
                return {
                    "status": "failed",
                    "warnings": [
                        (
                            f"{rel}: recalculation failed (exit "
                            f"{completed.returncode}): {detail}"
                        )
                    ],
                    "errors": [],
                }
            output = outdir / path.name
            if not output.is_file():
                candidates = sorted(item for item in outdir.iterdir() if item.is_file())
                if len(candidates) != 1:
                    return {
                        "status": "failed",
                        "warnings": [f"{rel}: recalculation produced no output"],
                        "errors": [],
                    }
                output = candidates[0]
            if output.stat().st_size == 0:
                return {
                    "status": "failed",
                    "warnings": [f"{rel}: recalculation produced an empty file"],
                    "errors": [],
                }
            try:
                errors, nonempty = _openpyxl_validate(output)
            except Exception as exc:  # noqa: BLE001 - optional validator/library errors
                return {
                    "status": "failed",
                    "warnings": [
                        f"{rel}: recalculation validation failed: {_short(exc)}"
                    ],
                    "errors": [],
                }
            if errors:
                return {"status": "errors", "warnings": [], "errors": errors}
            if not nonempty:
                return {
                    "status": "failed",
                    "warnings": [f"{rel}: recalculated workbook is empty"],
                    "errors": [],
                }
            data = output.read_bytes()
            mode = path.stat().st_mode & 0o777
            temp_target = path.with_name(f".{path.name}.recalc.tmp")
            if temp_target.is_symlink() or temp_target.exists():
                temp_target.unlink()
            try:
                temp_target.write_bytes(data)
                os.chmod(temp_target, mode)
                os.replace(temp_target, path)
            except Exception:
                temp_target.unlink(missing_ok=True)
                raise
            return {
                "status": "replaced",
                "sha256": _sha256_file(path),
                "warnings": [],
                "errors": [],
            }
    except Exception as exc:  # noqa: BLE001 - failed recalc leaves original intact
        return {
            "status": "failed",
            "warnings": [f"{rel}: recalculation failed: {_short(exc)}"],
            "errors": [],
        }


def _mcp_evidence_count(path: Path) -> int:
    try:
        data, _truncated = _read_capped(path, MAX_INSTRUCTION_BYTES)
    except OSError:
        return 0
    text = data.decode("utf-8", errors="replace").strip()
    if not text:
        return 0
    try:
        value = json.loads(text)
    except ValueError:
        return len([line for line in text.splitlines() if line.strip()])
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        actions = value.get("actions")
        if isinstance(actions, list):
            return len(actions)
        count = value.get("count")
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            return count
        if value.get("ok") is True or value.get("action"):
            return 1
        return 0
    return 1 if value else 0


def _fit_file_gate(view: dict[str, Any]) -> dict[str, Any]:
    limit = MAX_FILE_GATE_BYTES - 1
    view.setdefault("truncated", False)

    def size() -> int:
        return len((_dumps(view) + "\n").encode("utf-8"))

    while size() > limit:
        trimmed = False
        for key in ("warnings", "targets", "defects"):
            if len(view.get(key, [])) > 1:
                view[key].pop()
                view["truncated"] = True
                trimmed = True
                break
        if trimmed:
            continue
        if view.get("warnings"):
            view["warnings"].pop()
            view["truncated"] = True
            continue
        clipped = False
        for section in ("targets", "defects"):
            for item in view.get(section, []):
                if not isinstance(item, dict):
                    continue
                for field_name in ("message", "path", "sources"):
                    value = item.get(field_name)
                    if isinstance(value, str) and len(value) > 40:
                        item[field_name] = value[:40]
                        clipped = True
                        break
                if clipped:
                    break
            if clipped:
                break
        if not clipped:
            break
        view["truncated"] = True
    return view


def file_gate(
    instruction_file: str | os.PathLike[str],
    source: str | os.PathLike[str] = APP_ROOT,
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    mcp_evidence: str | os.PathLike[str] | None = None,
    soffice: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Check that an explicit, changed and valid deliverable exists."""
    instruction_path = Path(instruction_file)
    if not instruction_path.is_file():
        raise ValueError(f"instruction file not found: {instruction_path}")
    try:
        raw, truncated = _read_capped(instruction_path, MAX_INSTRUCTION_BYTES)
    except OSError as exc:
        raise ValueError(f"instruction unreadable: {_short(exc)}") from exc
    instruction = raw.decode("utf-8", errors="replace")
    app = Path(source)
    if not app.is_dir():
        raise ValueError(f"source is not a directory: {app}")
    tools = Path(tools_dir)
    warnings: list[str] = []
    defects: list[dict[str, str]] = []
    targets: list[dict[str, Any]] = []
    if truncated:
        _warn(warnings, "instruction truncated")

    target_map: dict[str, list[str]] = {}

    def add_target(rel: str, origin: str) -> None:
        rel = _safe_rel(rel)
        if _is_noise(rel):
            return
        origins = target_map.setdefault(rel, [])
        if origin not in origins:
            origins.append(origin)

    for rel in _instruction_targets(instruction):
        try:
            add_target(rel, "instruction")
        except ValueError:
            continue
    try:
        register = load_register(tools, app)
    except (OSError, TypeError, ValueError) as exc:
        register = None
        _warn(warnings, f"register unavailable: {_short(exc)}")
    if register is not None:
        raw_artifact = register["expected_artifact"]
        artifacts = [raw_artifact] if isinstance(raw_artifact, str) else raw_artifact
        for rel in artifacts:
            add_target(rel, "expected_artifact")

    explicit = bool(target_map)
    if not explicit and MCP_RE.search(instruction):
        actions = 0
        if mcp_evidence is not None:
            evidence = Path(mcp_evidence)
            if evidence.is_file():
                actions = _mcp_evidence_count(evidence)
            else:
                _warn(warnings, f"mcp evidence unavailable: {evidence}")
        if actions > 0:
            targets.append(
                {
                    "kind": "mcp",
                    "sources": ["mcp"],
                    "status": "ok",
                    "actions": actions,
                }
            )
        else:
            _add_defect(
                defects,
                "mcp",
                "mcp_evidence",
                "pure MCP task requires evidence of action",
            )
        return _fit_file_gate(
            {
                "pass": not defects,
                "targets": targets,
                "warnings": warnings,
                "defects": defects,
                "truncated": False,
            }
        )

    baseline: dict[str, str] | None = None
    baseline_problem: str | None = None
    try:
        baseline = _load_baseline(tools / "initial_hashes.json")
    except (OSError, TypeError, ValueError) as exc:
        baseline_problem = _short(exc)
    if not explicit:
        if baseline is None:
            _add_defect(
                defects,
                "baseline",
                "baseline",
                f"baseline hashes unavailable: {baseline_problem}",
            )
            _add_defect(
                defects,
                "",
                "no_target",
                "no explicit target and no changed deliverable",
            )
            return _fit_file_gate(
                {
                    "pass": False,
                    "targets": targets,
                    "warnings": warnings,
                    "defects": defects,
                    "truncated": False,
                }
            )
        try:
            current = _scan_tree(app, excluded=(tools,))
        except (OSError, ValueError) as exc:
            _warn(warnings, f"app scan failed: {_short(exc)}")
            current = {}
        changed: list[str] = []
        for rel, path in sorted(current.items()):
            if _is_noise(rel):
                continue
            try:
                sha = _sha256_file(path)
            except OSError as exc:
                _warn(warnings, f"{rel}: unreadable: {_short(exc)}")
                continue
            if baseline.get(rel) != sha:
                changed.append(rel)
        if not changed:
            _add_defect(
                defects,
                "",
                "no_target",
                "no explicit target and no changed deliverable",
            )
            return _fit_file_gate(
                {
                    "pass": False,
                    "targets": targets,
                    "warnings": warnings,
                    "defects": defects,
                    "truncated": False,
                }
            )
        for rel in changed:
            add_target(rel, "diff")
    elif baseline is None:
        _add_defect(
            defects,
            "baseline",
            "baseline",
            f"baseline hashes unavailable: {baseline_problem}",
        )

    for rel, origins in target_map.items():
        entry: dict[str, Any] = {
            "path": rel,
            "sources": list(origins),
            "status": "ok",
        }
        targets.append(entry)

        try:
            path = _safe_path(app, rel)
        except (OSError, ValueError) as exc:
            _mark_defect(defects, entry, rel, "unsafe", f"{rel}: {exc}")
            continue
        if not path.exists():
            _mark_defect(defects, entry, rel, "missing", f"{rel}: missing target")
            continue
        if not path.is_file():
            _mark_defect(
                defects, entry, rel, "not_file", f"{rel}: target is not a regular file"
            )
            continue
        try:
            size = path.stat().st_size
            sha = _sha256_file(path)
        except OSError as exc:
            _mark_defect(
                defects,
                entry,
                rel,
                "unreadable",
                f"{rel}: unreadable: {_short(exc)}",
            )
            continue
        entry["sha256"] = sha
        if baseline is not None:
            entry["changed"] = baseline.get(rel) != sha
            if not entry["changed"]:
                _mark_defect(
                    defects, entry, rel, "unchanged", f"{rel}: unchanged starter"
                )
        if size == 0:
            _mark_defect(defects, entry, rel, "empty", f"{rel}: empty content")
            continue
        kind = _kind_for(path)
        xlsx_info: dict[str, Any] | None = None
        if kind == "xlsx":
            xlsx_info, problem = _inspect_xlsx(path)
            if problem is not None:
                _mark_defect(
                    defects,
                    entry,
                    rel,
                    "unparseable",
                    f"{rel}: unparseable xlsx: {problem}",
                )
            elif not xlsx_info["nonempty"]:
                _mark_defect(defects, entry, rel, "empty", f"{rel}: empty content")
        elif kind == "docx":
            try:
                parsed = _parse_docx(path, rel)
            except Exception as exc:  # noqa: BLE001 - parser/library errors
                _mark_defect(
                    defects,
                    entry,
                    rel,
                    "unparseable",
                    f"{rel}: unparseable docx: {_short(exc)}",
                )
            else:
                if not (parsed.rules or parsed.tables):
                    _mark_defect(defects, entry, rel, "empty", f"{rel}: empty content")
        elif kind == "text":
            try:
                data, text_truncated = _read_capped(path, MAX_TEXT_BYTES)
                content = data.decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                _mark_defect(
                    defects,
                    entry,
                    rel,
                    "unparseable",
                    f"{rel}: unparseable text: {_short(exc)}",
                )
            else:
                if text_truncated:
                    _warn(
                        warnings,
                        f"{rel}: text truncated at {MAX_TEXT_BYTES} bytes",
                    )
                if not content.strip():
                    _mark_defect(defects, entry, rel, "empty", f"{rel}: empty content")
                elif path.suffix.lower() == ".json":
                    try:
                        json.loads(content, parse_constant=_reject_json_constant)
                    except ValueError as exc:
                        _mark_defect(
                            defects,
                            entry,
                            rel,
                            "unparseable",
                            f"{rel}: unparseable json: {_short(exc)}",
                        )
        elif kind in ("pdf", "dxf", "ifc"):
            try:
                _parse_file(path, rel, kind)
            except Exception as exc:  # noqa: BLE001 - parser/library errors
                _mark_defect(
                    defects,
                    entry,
                    rel,
                    "unparseable",
                    f"{rel}: unparseable {kind}: {_short(exc)}",
                )
        if kind == "xlsx" and xlsx_info and entry["status"] == "ok":
            if xlsx_info["has_formulas"]:
                recalculated = _recalculate_xlsx(path, rel, soffice)
                for message in recalculated["warnings"]:
                    _warn(warnings, message)
                if recalculated["status"] == "replaced":
                    entry["sha256"] = recalculated["sha256"]
                    entry["changed"] = True
                    xlsx_info["errors"] = []
                    xlsx_info["unknown"] = []
                elif recalculated["status"] == "errors":
                    for problem in recalculated["errors"][:MAX_FORMULA_ISSUES]:
                        _mark_defect(
                            defects,
                            entry,
                            rel,
                            "formula_error",
                            f"{rel}: formula error {problem}",
                        )
                    xlsx_info["errors"] = []
                    xlsx_info["unknown"] = []
            if entry["status"] == "ok":
                for problem in xlsx_info["errors"][:MAX_FORMULA_ISSUES]:
                    _mark_defect(
                        defects,
                        entry,
                        rel,
                        "formula_error",
                        f"{rel}: formula error {problem}",
                    )
            for cell in xlsx_info["unknown"][:MAX_FORMULA_ISSUES]:
                _warn(warnings, f"{rel}: unknown cached value at {cell}")

    return _fit_file_gate(
        {
            "pass": not defects and bool(targets),
            "targets": targets,
            "warnings": warnings,
            "defects": defects,
            "truncated": False,
        }
    )


SI_PREFIX_FACTORS = {
    "G": 1e9,
    "M": 1e6,
    "k": 1e3,
    "c": 1e-2,
    "m": 1e-3,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
}
BASE_UNITS: dict[str, str] = {
    "W": "power",
    "s": "time",
    "m": "length",
    "g": "mass",
    "J": "energy",
    "N": "force",
    "Pa": "pressure",
    "Hz": "frequency",
    "V": "voltage",
    "A": "current",
    "L": "volume",
    "K": "temperature",
}
UNIT_ALIASES: dict[str, tuple[str, float]] = {
    "min": ("time", 60.0),
    "h": ("time", 3600.0),
    "second": ("time", 1.0),
    "seconds": ("time", 1.0),
    "watt": ("power", 1.0),
    "watts": ("power", 1.0),
    "meter": ("length", 1.0),
    "meters": ("length", 1.0),
    "metre": ("length", 1.0),
    "metres": ("length", 1.0),
    "gram": ("mass", 1.0),
    "grams": ("mass", 1.0),
}


def _unit_info(unit: str) -> tuple[str, float]:
    alias = UNIT_ALIASES.get(unit)
    if alias is not None:
        return alias
    base = BASE_UNITS.get(unit)
    if base is not None:
        return base, 1.0
    if len(unit) >= 2:
        factor = SI_PREFIX_FACTORS.get(unit[0])
        base = BASE_UNITS.get(unit[1:])
        if factor is not None and base is not None:
            return base, factor
    return f"unit:{unit}", 1.0


def _quantity_index(text: str) -> dict[str, list[float]]:
    index: dict[str, list[float]] = {}
    for match in QUANTITY_RE.finditer(text):
        unit = match.group(2)
        if not unit:
            continue
        try:
            value = float(match.group(1).replace(",", ""))
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        dimension, factor = _unit_info(unit)
        index.setdefault(dimension, []).append(value * factor)
    return index


def _normalize_space(text: str) -> str:
    return " ".join(text.split())


def _conflict_index_ids(tools: Path) -> tuple[set[str] | None, str | None]:
    path = tools / "index.db"
    if not path.is_file():
        return None, f"conflict index not found: {path}"
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return None, f"conflict index unavailable: {_short(exc)}"
    try:
        rows = connection.execute("SELECT id FROM conflicts").fetchall()
    except sqlite3.Error as exc:
        return None, f"conflict index unreadable: {_short(exc)}"
    finally:
        connection.close()
    return {row[0] for row in rows}, None


def _deliverable_texts(
    app: Path, targets: list[dict[str, Any]], warnings: list[str]
) -> list[str]:
    texts: list[str] = []
    seen: set[str] = set()
    for entry in targets:
        rel = entry.get("path")
        if not isinstance(rel, str) or rel in seen:
            continue
        seen.add(rel)
        try:
            path = _safe_path(app, rel)
        except (OSError, ValueError):
            continue
        if not path.is_file():
            continue
        kind = _kind_for(path)
        if kind == "other":
            continue
        if kind == "text":
            try:
                data, truncated = _read_capped(path, MAX_TEXT_BYTES)
            except OSError as exc:
                _warn(warnings, f"{rel}: deliverable unreadable: {_short(exc)}")
                continue
            if truncated:
                _warn(
                    warnings,
                    f"{rel}: deliverable text truncated at {MAX_TEXT_BYTES} bytes",
                )
            texts.append(data.decode("utf-8", errors="replace"))
            continue
        parsed = _parse_with_timeout(path, rel, kind, PARSE_TIMEOUT_SEC)
        for message in parsed.warnings:
            _warn(warnings, message)
        if parsed.status != "ok":
            continue
        parts = [rule["text"] for rule in parsed.rules]
        for table in parsed.tables:
            for row in table["rows"]:
                parts.append(" ".join(cell for cell in row if cell))
        for item in parsed.cad:
            parts.extend(item.get("texts", []))
            parts.extend(item.get("names", []))
        texts.append("\n".join(parts))
    return texts


def _add_confirmed_defect(
    defects: list[dict[str, str]],
    bound: str,
    code: str,
    target: str,
    message: str,
) -> None:
    if len(defects) >= MAX_GATE_DEFECTS:
        return
    defects.append(
        {
            "status": CONFIRMED_DEFECT,
            "bound": bound,
            "code": code,
            "target": _clip_text(target, MAX_WARNING_CHARS),
            "message": _clip_text(" ".join(message.split()), MAX_WARNING_CHARS),
        }
    )


def _fit_coverage(view: dict[str, Any]) -> dict[str, Any]:
    limit = MAX_COVERAGE_BYTES - 1
    view.setdefault("truncated", False)

    def size() -> int:
        return len((_dumps(view) + "\n").encode("utf-8"))

    while size() > limit:
        trimmed = False
        gate = view.get("file_gate")
        if isinstance(gate, dict):
            for key in ("warnings", "targets", "defects"):
                items = gate.get(key)
                if isinstance(items, list) and items:
                    items.pop()
                    gate["truncated"] = True
                    view["truncated"] = True
                    trimmed = True
                    break
        if trimmed:
            continue
        for key in ("warnings", "defects"):
            items = view.get(key)
            if isinstance(items, list) and items:
                items.pop()
                view["truncated"] = True
                trimmed = True
                break
        if trimmed:
            continue
        clipped = False
        for item in view.get("defects", []):
            if not isinstance(item, dict):
                continue
            for field_name in ("message", "target", "code"):
                value = item.get(field_name)
                if isinstance(value, str) and len(value) > 40:
                    item[field_name] = value[:40]
                    clipped = True
                    break
            if clipped:
                break
        if clipped:
            view["truncated"] = True
            continue
        break
    return view


def verify_coverage(
    instruction_file: str | os.PathLike[str],
    source: str | os.PathLike[str] = APP_ROOT,
    tools_dir: str | os.PathLike[str] = TOOLS_DIR,
    mcp_evidence: str | os.PathLike[str] | None = None,
    soffice: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Rank file gate, token, conflict and numeric coverage defects."""
    gate = file_gate(instruction_file, source, tools_dir, mcp_evidence, soffice)
    app = Path(source)
    tools = Path(tools_dir)
    instruction_path = Path(instruction_file)
    try:
        raw, _ = _read_capped(instruction_path, MAX_INSTRUCTION_BYTES)
        instruction = raw.decode("utf-8", errors="replace")
    except OSError:
        instruction = ""
    warnings: list[str] = []
    try:
        register = load_register(tools, app)
    except (OSError, TypeError, ValueError) as exc:
        register = None
        _warn(warnings, f"register unavailable: {_short(exc)}")
    texts = _deliverable_texts(app, gate.get("targets", []), warnings)
    defects: list[dict[str, str]] = []
    for defect in gate.get("defects", []):
        _add_confirmed_defect(
            defects,
            "FILE_GATE",
            str(defect.get("code", "defect")),
            str(defect.get("target", "")),
            str(defect.get("message", "")),
        )
    normalized_texts = [_normalize_space(text) for text in texts]
    tokens = register["verify_tokens"] if register is not None else []
    hard_bound = 0
    for token in tokens:
        needle = _normalize_space(token)
        if any(needle in text for text in normalized_texts):
            hard_bound += 1
        else:
            _add_confirmed_defect(
                defects,
                "HARD",
                "missing_token",
                "deliverable",
                f"required token not found: {token}",
            )
    conflict_refs: list[str] = []

    def add_refs(items: list[str]) -> None:
        for item in items:
            if item not in conflict_refs:
                conflict_refs.append(item)

    if register is not None:
        add_refs(register["conflict_ids"])
    add_refs(CONFLICT_ID_RE.findall(instruction))
    for text in texts:
        add_refs(CONFLICT_ID_RE.findall(text))
    conflict_bound = 0
    if conflict_refs:
        indexed, problem = _conflict_index_ids(tools)
        if problem is not None:
            _warn(warnings, problem)
        for ref in conflict_refs:
            if indexed is not None and ref in indexed:
                conflict_bound += 1
            else:
                _add_confirmed_defect(
                    defects,
                    "CONFLICT",
                    "missing_conflict",
                    ref,
                    f"conflict reference not found in index: {ref}",
                )
    quantities: dict[str, list[float]] = {}
    for text in texts:
        for dimension, values in _quantity_index(text).items():
            quantities.setdefault(dimension, []).extend(values)
    numbers = register["verify_numbers"] if register is not None else []
    soft_bound = 0
    for item in numbers:
        dimension, factor = _unit_info(str(item["unit"]))
        expected = float(item["val"]) * factor
        tolerance = float(item["rel_tol"]) * abs(expected)
        epsilon = 1e-12 * max(1.0, abs(expected))
        candidates = quantities.get(dimension, [])
        if any(abs(actual - expected) <= tolerance + epsilon for actual in candidates):
            soft_bound += 1
            continue
        if candidates:
            _add_confirmed_defect(
                defects,
                "DELIVERABLE",
                "number_mismatch",
                "deliverable",
                f"reported {item['val']} {item['unit']} "
                f"outside rel_tol {item['rel_tol']}",
            )
        else:
            _add_confirmed_defect(
                defects,
                "DELIVERABLE",
                "missing_number",
                "deliverable",
                f"no reported value with compatible unit for "
                f"{item['val']} {item['unit']}",
            )
    order = {bound: index for index, bound in enumerate(COVERAGE_BOUNDS)}
    defects.sort(key=lambda defect: order[defect["bound"]])
    gate_pass = bool(gate.get("pass"))
    view: dict[str, Any] = {
        "pass": gate_pass and not defects,
        "status": CONFIRMED_DEFECT if defects else "CLEAN",
        "rank": [int(gate_pass), hard_bound, conflict_bound, soft_bound],
        "file_gate": gate,
        "defects": defects,
        "warnings": warnings,
        "truncated": False,
    }
    return _fit_coverage(view)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    digest_command = commands.add_parser("digest", help="inventory a directory")
    digest_command.add_argument("source")
    digest_command.add_argument("--tools-dir", default=str(TOOLS_DIR))
    render_command = commands.add_parser(
        "render_crop", help="render one PDF page to a bounded PNG"
    )
    render_command.add_argument("pdf")
    render_command.add_argument("--page", type=int, required=True)
    render_command.add_argument("--out", required=True)
    render_command.add_argument("--renderer", default=None)
    lookup_command = commands.add_parser("lookup", help="search indexed evidence")
    lookup_command.add_argument("query", nargs="?", default=None)
    lookup_command.add_argument("--top-k", type=int, default=10)
    lookup_command.add_argument("--examples", action="store_true")
    lookup_command.add_argument("--tools-dir", default=str(TOOLS_DIR))
    snapshot_command = commands.add_parser("snapshot", help="save or restore snapshots")
    snapshot_commands = snapshot_command.add_subparsers(
        dest="snapshot_command", required=True
    )
    save_command = snapshot_commands.add_parser("save", help="save a delta snapshot")
    save_command.add_argument("label")
    save_command.add_argument("--source", default=str(APP_ROOT))
    save_command.add_argument("--tools-dir", default=str(TOOLS_DIR))
    save_command.add_argument("--snapshots-dir", default=str(SNAPSHOTS_DIR))
    restore_command = snapshot_commands.add_parser("restore", help="restore a snapshot")
    restore_command.add_argument("label")
    restore_command.add_argument("--source", default=None)
    restore_command.add_argument("--tools-dir", default=str(TOOLS_DIR))
    restore_command.add_argument("--snapshots-dir", default=str(SNAPSHOTS_DIR))
    lock_command = commands.add_parser(
        "lock-register", help="validate, back up and lock register.json"
    )
    lock_command.add_argument("register", nargs="?", default=None)
    lock_command.add_argument("--app-root", default=str(APP_ROOT))
    lock_command.add_argument("--tools-dir", default=str(TOOLS_DIR))
    gate_command = commands.add_parser(
        "file_gate", help="verify deliverables against instruction and baseline"
    )
    gate_command.add_argument("--instruction-file", required=True)
    gate_command.add_argument("--source", default=str(APP_ROOT))
    gate_command.add_argument("--tools-dir", default=str(TOOLS_DIR))
    gate_command.add_argument("--mcp-evidence", default=None)
    coverage_command = commands.add_parser(
        "verify_coverage", help="verify deliverables against instruction and register"
    )
    coverage_command.add_argument("--instruction-file", required=True)
    coverage_command.add_argument("--source", default=str(APP_ROOT))
    coverage_command.add_argument("--tools-dir", default=str(TOOLS_DIR))
    coverage_command.add_argument("--mcp-evidence", default=None)
    args = parser.parse_args(argv)
    try:
        if args.command == "render_crop":
            view = render_crop(args.pdf, args.page, args.out, args.renderer)
        elif args.command == "digest":
            view = digest(args.source, args.tools_dir)
        elif args.command == "lookup":
            if args.query is None and not args.examples:
                parser.error("lookup requires QUERY or --examples")
            view = lookup(
                args.query,
                args.tools_dir,
                top_k=args.top_k,
                examples=args.examples,
            )
        elif args.command == "lock-register":
            view = lock_register(args.register, args.tools_dir, args.app_root)
        elif args.command == "file_gate":
            view = file_gate(
                args.instruction_file,
                args.source,
                args.tools_dir,
                args.mcp_evidence,
            )
        elif args.command == "verify_coverage":
            view = verify_coverage(
                args.instruction_file,
                args.source,
                args.tools_dir,
                args.mcp_evidence,
            )
        elif args.snapshot_command == "save":
            view = snapshot_save(
                args.label, args.source, args.tools_dir, args.snapshots_dir
            )
        else:
            view = snapshot_restore(
                args.label, args.source, args.tools_dir, args.snapshots_dir
            )
    except (OSError, TypeError, ValueError) as exc:
        print(f"ple_dataplane: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write((_dumps(view) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
