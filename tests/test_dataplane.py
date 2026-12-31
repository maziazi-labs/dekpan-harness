"""Fixtures for the standalone PLE dataplane digest helper."""

import base64
import hashlib
import importlib.util
import json
import math
import os
import shlex
import stat
import struct
import subprocess
import sys
import time
import types
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import scripts.ple_dataplane as dataplane
import serve

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ple_dataplane.py"


def encoded_len(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def hash_files(directory):
    return {
        path.relative_to(directory).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def write_docx(path, paragraphs, tables=()):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = []
    for text in paragraphs:
        body.append(f"<w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p>")
    for table in tables:
        rows = []
        for row in table:
            cells = "".join(
                f"<w:tc><w:p><w:r><w:t>{escape(str(cell))}</w:t></w:r></w:p></w:tc>"
                for cell in row
            )
            rows.append(f"<w:tr>{cells}</w:tr>")
        body.append(f"<w:tbl>{''.join(rows)}</w:tbl>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{ns}"><w:body>{"".join(body)}</w:body></w:document>'
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", xml)


def column_name(index):
    name = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def write_xlsx(path, sheets):
    shared = []
    indexes = {}

    def string_id(value):
        if value not in indexes:
            indexes[value] = len(shared)
            shared.append(value)
        return indexes[value]

    sheet_xmls = []
    for rows in sheets.values():
        row_xml = []
        for row_index, row in enumerate(rows, 1):
            cells = []
            for col_index, value in enumerate(row):
                ref = f"{column_name(col_index)}{row_index}"
                if isinstance(value, str):
                    cells.append(f'<c r="{ref}" t="s"><v>{string_id(value)}</v></c>')
                else:
                    cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            row_xml.append(f'<row r="{row_index}">{"".join(cells)}</row>')
        sheet_xmls.append(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{''.join(row_xml)}</sheetData></worksheet>"
        )
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{escape(text)}</t></si>" for text in shared)
        + "</sst>"
    )
    workbook_sheets = []
    relationships = []
    for sheet_index, name in enumerate(sheets, 1):
        workbook_sheets.append(
            f'<sheet name="{escape(name)}" sheetId="{sheet_index}" '
            f'r:id="rId{sheet_index}"/>'
        )
        relationships.append(
            f'<Relationship Id="rId{sheet_index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/worksheet" '
            f'Target="worksheets/sheet{sheet_index}.xml"/>'
        )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{''.join(workbook_sheets)}</sheets></workbook>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        'relationships">' + "".join(relationships) + "</Relationships>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/sharedStrings.xml", shared_xml)
        for sheet_index, xml in enumerate(sheet_xmls, 1):
            archive.writestr(f"xl/worksheets/sheet{sheet_index}.xml", xml)


def write_dxf(path, layers=("WALLS", "NOTES"), texts=("Demolish north wall",)):
    pairs = [
        (0, "SECTION"),
        (2, "HEADER"),
        (0, "ENDSEC"),
        (0, "SECTION"),
        (2, "TABLES"),
        (0, "TABLE"),
        (2, "LAYER"),
    ]
    for layer in layers:
        pairs += [(0, "LAYER"), (2, layer)]
    pairs += [
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"),
        (2, "ENTITIES"),
        (0, "LINE"),
        (8, layers[0]),
    ]
    for text in texts:
        pairs += [(0, "TEXT"), (8, layers[-1]), (1, text)]
    pairs += [(0, "ENDSEC"), (0, "EOF")]
    path.write_text("".join(f"{code}\n{value}\n" for code, value in pairs))


def write_ifc(path, entities):
    lines = [
        "ISO-10303-21;",
        "HEADER;",
        "FILE_DESCRIPTION(('ViewDefinition [CoordinationView]'),'2;1');",
        "FILE_NAME('model.ifc','2024-01-01T00:00:00',(''),(''),'','','');",
        "FILE_SCHEMA(('IFC4'));",
        "ENDSEC;",
        "DATA;",
    ]
    for index, (entity_type, name) in enumerate(entities, 1):
        lines.append(f"#{index}={entity_type}('{index:022d}',$,'{name}',$,$,$);")
    lines += ["ENDSEC;", "END-ISO-10303-21;"]
    path.write_text("\n".join(lines) + "\n")


def run_digest(source, tools):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "digest",
            str(source),
            "--tools-dir",
            str(tools),
        ],
        capture_output=True,
        check=False,
    )


def run_lookup(tools, *args):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "lookup",
            *args,
            "--tools-dir",
            str(tools),
        ],
        capture_output=True,
        check=False,
    )


def test_digest_hashes_two_files_and_bounds_stdout(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "notes.txt").write_text("alpha\nbeta\n")
    (source / "data.csv").write_text("a,b\n1,2\n")
    before = hash_files(source)
    tools = tmp_path / "_ple_tools"

    result = run_digest(source, tools)

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_STDOUT_BYTES
    hashes = json.loads((tools / "initial_hashes.json").read_text())
    assert hashes == before
    assert len(hashes) == 2
    view = json.loads(result.stdout)
    assert len(view["inventory"]) == 2
    assert json.loads((tools / "digest_full.json").read_text())["inventory"]
    assert hash_files(source) == before


def test_mixed_corpus_without_optional_packages(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "notes.txt").write_text(
        "Check the RFI response.\nUse concrete grade 4000 psi.\n"
    )
    write_docx(
        source / "spec.docx",
        ["General notes", "All walls are fire rated"],
        tables=[[["Item", "Value"], ["Wall", "2h"]]],
    )
    rows = [["Name", "Qty"], ["Door", 4]]
    rows += [[f"R{r}C{c}" for c in range(25)] for r in range(58)]
    write_xlsx(source / "takeoff.xlsx", {"Items": rows})
    write_dxf(source / "plan.dxf")
    write_ifc(
        source / "model.ifc",
        [
            ("IFCPROJECT", "Project"),
            ("IFCWALL", "Wall 1"),
            ("IFCDOOR", "Door 1"),
        ],
    )
    (source / "scan.pdf").write_bytes(
        b"%PDF-1.4\n1 0 obj\n<< /Type /XObject /Subtype /Image >>\nendobj\n%%EOF\n"
    )
    (source / "broken.docx").write_bytes(b"not a zip")
    (source / "broken.xlsx").write_bytes(b"PK\x03\x04broken")
    (source / "broken.dxf").write_text("garbage that is not dxf\n")
    (source / "broken.ifc").write_text("not an ifc file\n")
    (source / "broken.pdf").write_bytes(b"not a pdf")
    (source / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(32)))
    before = hash_files(source)
    tools = tmp_path / "tools"

    result = run_digest(source, tools)

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_STDOUT_BYTES
    view = json.loads(result.stdout)
    full = json.loads((tools / "digest_full.json").read_text())
    hashes = json.loads((tools / "initial_hashes.json").read_text())
    assert hashes == before
    assert hash_files(source) == before

    entries = {entry["path"]: entry for entry in full["inventory"]}
    assert entries["spec.docx"]["status"] == "ok"
    assert entries["takeoff.xlsx"]["status"] == "ok"
    assert entries["plan.dxf"]["status"] == "ok"
    assert entries["model.ifc"]["status"] == "ok"
    assert entries["scan.pdf"]["flags"] == ["NEEDS_VISUAL_INSPECTION"]
    assert entries["photo.png"]["status"] == "unsupported"
    for name in (
        "broken.docx",
        "broken.xlsx",
        "broken.dxf",
        "broken.ifc",
        "broken.pdf",
    ):
        assert entries[name]["status"] == "error"
        assert any(name in line and "corrupt" in line for line in view["warnings"])

    rules = " ".join(rule["text"] for rule in view["rules"])
    assert "General notes" in rules
    assert "All walls are fire rated" in rules
    assert "Check the RFI response." in rules

    tables = {table["source"]: table for table in view["tables"]}
    takeoff = tables["takeoff.xlsx"]
    assert len(takeoff["rows"]) == 50
    assert max(len(row) for row in takeoff["rows"]) <= 20
    assert takeoff["rows"][0][:2] == ["Name", "Qty"]
    assert any(row == ["Item", "Value"] for row in tables["spec.docx"]["rows"])

    cad = {entry["source"]: entry for entry in view["cad"]}
    assert "WALLS" in cad["plan.dxf"]["layers"]
    assert cad["plan.dxf"]["entities"]["TEXT"] == 1
    assert cad["plan.dxf"]["texts"] == ["Demolish north wall"]
    assert cad["model.ifc"]["schema"] == "IFC4"
    assert cad["model.ifc"]["entities"]["IFCWALL"] == 1
    assert "Wall 1" in cad["model.ifc"]["names"]

    limits = {
        "inventory": dataplane.MAX_INVENTORY_BYTES,
        "rules": dataplane.MAX_RULES_BYTES,
        "tables": dataplane.MAX_TABLES_BYTES,
        "cad": dataplane.MAX_CAD_BYTES,
        "conflicts": dataplane.MAX_CONFLICTS_BYTES,
    }
    for section, limit in limits.items():
        assert encoded_len(view[section]) <= limit
    assert encoded_len(view) + 1 <= dataplane.MAX_STDOUT_BYTES


def test_slow_parser_times_out_and_continues(tmp_path, monkeypatch):
    source = tmp_path / "app"
    source.mkdir()
    (source / "slow.txt").write_text("slow\n")
    (source / "after.txt").write_text("still indexed\n")
    real_parse = dataplane._parse_file

    def slow_parse(path, rel, kind):
        if path.name == "slow.txt":
            time.sleep(1)
        return real_parse(path, rel, kind)

    monkeypatch.setattr(dataplane, "_parse_file", slow_parse)
    tools = tmp_path / "tools"

    started = time.monotonic()
    view = dataplane.digest(source, tools, timeout=0.05)
    elapsed = time.monotonic() - started

    assert elapsed < 0.8
    entries = {entry["path"]: entry for entry in view["inventory"]}
    assert entries["slow.txt"]["status"] == "timeout"
    assert entries["after.txt"]["status"] == "ok"
    assert any("slow.txt" in line and "timeout" in line for line in view["warnings"])
    hashes = json.loads((tools / "initial_hashes.json").read_text())
    assert set(hashes) == {"slow.txt", "after.txt"}


def test_multibyte_output_stays_bounded(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    line = "规范要求😀" * 50
    (source / "spec.txt").write_text(
        "\n".join(f"{line}{index}" for index in range(400)) + "\n"
    )
    sheets = {
        f"Sheet{index}": [["数据😀" for _ in range(10)] for _ in range(10)]
        for index in range(6)
    }
    write_xlsx(source / "wide.xlsx", sheets)
    for index in range(4):
        write_dxf(
            source / f"plan{index}.dxf",
            layers=["WALLS", f"层{index}"],
            texts=[f"文本{index}😀" * 10],
        )
    for index in range(120):
        (source / f"file-with-a-long-name-{index:03d}.txt").write_text("x\n")
    tools = tmp_path / "tools"

    result = run_digest(source, tools)

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_STDOUT_BYTES
    view = json.loads(result.stdout.decode("utf-8"))
    assert encoded_len(view) + 1 <= dataplane.MAX_STDOUT_BYTES
    limits = {
        "inventory": dataplane.MAX_INVENTORY_BYTES,
        "rules": dataplane.MAX_RULES_BYTES,
        "tables": dataplane.MAX_TABLES_BYTES,
        "cad": dataplane.MAX_CAD_BYTES,
        "conflicts": dataplane.MAX_CONFLICTS_BYTES,
    }
    for section, limit in limits.items():
        assert encoded_len(view[section]) <= limit
    assert view["rules"] and view["tables"]


def test_fit_stdout_caps_combined_sections_without_mutating_input():
    def text(prefix):
        return prefix + "汉字" * 2000

    digest = {
        "root": "/app",
        "inventory": [{"path": f"f{i}", "size": 1} for i in range(200)],
        "rules": [{"source": "x", "text": text(f"r{i}")} for i in range(12)],
        "tables": [{"source": "y", "rows": [[text("t")]]} for _ in range(2)],
        "cad": [{"source": "z", "texts": [text("c")]} for _ in range(2)],
        "conflicts": [],
        "warnings": ["警告" * 500],
    }
    before = len(digest["rules"])

    fitted = dataplane._fit_stdout(digest)

    assert encoded_len(fitted) + 1 <= dataplane.MAX_STDOUT_BYTES
    assert len(digest["rules"]) == before
    fitted_text = dataplane._dumps(fitted).encode("utf-8").decode("utf-8")
    assert json.loads(fitted_text)["root"] == "/app"


def test_base64_deployment_fixture(tmp_path):
    tools = tmp_path / "_ple_tools"
    tools.mkdir()
    target = tools / "ple_dataplane.py"
    payload = tmp_path / "ple_dataplane.b64"
    payload.write_bytes(base64.b64encode(SCRIPT.read_bytes()))

    deployed = subprocess.run(
        [
            "bash",
            "-c",
            f"base64 -d < {shlex.quote(str(payload))} > {shlex.quote(str(target))}",
        ],
        capture_output=True,
        check=False,
    )

    assert deployed.returncode == 0, deployed.stderr.decode()
    assert target.read_bytes() == SCRIPT.read_bytes()
    source = tmp_path / "app"
    source.mkdir()
    (source / "a.txt").write_text("one\n")
    (source / "b.txt").write_text("two\n")
    run = subprocess.run(
        [
            sys.executable,
            str(target),
            "digest",
            str(source),
            "--tools-dir",
            str(tools),
        ],
        capture_output=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr.decode()
    assert len(run.stdout) <= dataplane.MAX_STDOUT_BYTES
    hashes = json.loads((tools / "initial_hashes.json").read_text())
    assert hashes == hash_files(source)


def test_xlsx_optional_openpyxl_fallback(tmp_path, monkeypatch):
    path = tmp_path / "book.xlsx"
    path.write_bytes(b"placeholder")

    class Sheet:
        title = "Data"

        def iter_rows(self, **_kwargs):
            return iter([("Name", "Qty"), ("Wall", 2)])

    class Book:
        def __init__(self):
            self.worksheets = [Sheet()]
            self.closed = False

        def close(self):
            self.closed = True

    book = Book()
    module = types.ModuleType("openpyxl")
    module.load_workbook = lambda *_args, **_kwargs: book
    monkeypatch.setitem(sys.modules, "openpyxl", module)

    def broken_zip(_path, _rel):
        raise ValueError("simulated zip parse failure")

    monkeypatch.setattr(dataplane, "_parse_xlsx_zip", broken_zip)

    parsed = dataplane._parse_xlsx(path, "book.xlsx")

    assert parsed.tables == [
        {
            "source": "book.xlsx",
            "name": "Data",
            "rows": [["Name", "Qty"], ["Wall", "2"]],
        }
    ]
    assert book.closed is True
    assert "openpyxl" in parsed.warnings[0]


def test_pdf_optional_pypdf_path(tmp_path, monkeypatch):
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.4\n")

    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            return self.text

    class Reader:
        def __init__(self, _name):
            self.pages = [Page("Rule A\nRule B"), Page("")]

    module = types.ModuleType("pypdf")
    module.PdfReader = Reader
    monkeypatch.setitem(sys.modules, "pypdf", module)

    parsed = dataplane._parse_pdf(path, "doc.pdf")

    assert [rule["text"] for rule in parsed.rules] == ["Rule A", "Rule B"]
    assert parsed.flags == ["NEEDS_VISUAL_INSPECTION"]


def test_pdf_optional_pymupdf_path(tmp_path, monkeypatch):
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.4\n")

    class Page:
        def get_text(self, _mode):
            return "From pymupdf"

    class Document:
        def __iter__(self):
            return iter([Page()])

        def close(self):
            self.closed = True

    document = Document()
    module = types.ModuleType("pymupdf")
    module.open = lambda _name: document
    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.setitem(sys.modules, "pymupdf", module)

    parsed = dataplane._parse_pdf(path, "doc.pdf")

    assert [rule["text"] for rule in parsed.rules] == ["From pymupdf"]
    assert parsed.flags == []
    assert document.closed is True


FAKE_PYMUPDF = r"""
import builtins
import struct
import zlib

PAGE_COUNT = {page_count}
PAGE_WIDTH = {width}
PAGE_HEIGHT = {height}
PAD_PER_PIXEL = {pad}
TEXT = {text!r}


class Matrix:
    def __init__(self, a, b):
        self.a = a
        self.b = b


def _chunk(kind, data):
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def _png(width, height):
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"\x00" * (height * (1 + width * 3))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(raw, 1))
        + _chunk(b"IEND", b"")
    )


class Pixmap:
    def __init__(self, width, height):
        self.width = width
        self.height = height

    def tobytes(self, fmt):
        assert fmt == "png"
        return _png(self.width, self.height) + b"\x00" * (
            self.width * self.height * PAD_PER_PIXEL
        )


class _Rect:
    width = PAGE_WIDTH
    height = PAGE_HEIGHT


class Page:
    rect = _Rect()

    def get_text(self, mode):
        return TEXT

    def get_pixmap(self, matrix, alpha):
        assert alpha is False
        return Pixmap(
            max(1, round(PAGE_WIDTH * matrix.a)),
            max(1, round(PAGE_HEIGHT * matrix.a)),
        )


class Document:
    page_count = PAGE_COUNT

    def __init__(self):
        self.pages = [Page() for _ in range(PAGE_COUNT)]

    def __getitem__(self, index):
        return self.pages[index]

    def __iter__(self):
        return iter(self.pages)

    def close(self):
        self.closed = True


def open(path):
    with builtins.open(path, "rb") as handle:
        if handle.read(5) != b"%PDF-":
            raise ValueError("missing %PDF header")
    return Document()
"""


def fake_source(page_count=1, width=800, height=1000, pad=0, text=""):
    return FAKE_PYMUPDF.format(
        page_count=page_count, width=width, height=height, pad=pad, text=text
    )


def load_fake_pymupdf(monkeypatch, tmp_path, **options):
    directory = tmp_path / "fakelib"
    directory.mkdir(exist_ok=True)
    source = directory / "pymupdf.py"
    source.write_text(fake_source(**options))
    spec = importlib.util.spec_from_file_location("pymupdf", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setitem(sys.modules, "pymupdf", module)
    return module


def run_dataplane(args, pythonpath=None):
    env = dict(os.environ)
    if pythonpath is not None:
        env["PYTHONPATH"] = os.pathsep.join(
            [str(pythonpath), env.get("PYTHONPATH", "")]
        )
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        check=False,
        env=env,
    )


def png_size(data):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_render_crop_cli_writes_bounded_png(tmp_path):
    fake = tmp_path / "fakelib"
    fake.mkdir()
    (fake / "pymupdf.py").write_text(fake_source(width=800, height=1000))
    pdf = tmp_path / "drawing.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    out = tmp_path / "crops" / "page.png"

    result = run_dataplane(
        ["render_crop", str(pdf), "--page", "1", "--out", str(out)],
        pythonpath=fake,
    )

    assert result.returncode == 0, result.stderr.decode()
    info = json.loads(result.stdout)
    data = out.read_bytes()
    width, height = png_size(data)
    assert (width, height) == (info["width"], info["height"])
    assert max(width, height) == dataplane.MAX_IMAGE_EDGE
    assert max(width, height) <= 2048
    assert len(data) == info["bytes"] < dataplane.MAX_IMAGE_BYTES
    assert info["page"] == 1
    assert info["renderer"] == "pymupdf"


def test_render_crop_shrinks_until_below_byte_limit(tmp_path):
    fake = tmp_path / "fakelib"
    fake.mkdir()
    (fake / "pymupdf.py").write_text(fake_source(width=1000, height=1000, pad=2))
    pdf = tmp_path / "photo.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    out = tmp_path / "page.png"

    result = run_dataplane(
        ["render_crop", str(pdf), "--page", "1", "--out", str(out)],
        pythonpath=fake,
    )

    assert result.returncode == 0, result.stderr.decode()
    info = json.loads(result.stdout)
    data = out.read_bytes()
    width, height = png_size(data)
    assert len(data) == info["bytes"] < 1_500_000
    assert (width, height) == (info["width"], info["height"])
    assert 0 < max(width, height) < dataplane.MAX_IMAGE_EDGE


def test_render_crop_reports_unsupported_renderer_and_invalid_page(
    tmp_path, monkeypatch, capsys
):
    load_fake_pymupdf(monkeypatch, tmp_path, page_count=1)
    pdf = tmp_path / "drawing.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    out = tmp_path / "page.png"

    assert (
        dataplane.main(["render_crop", str(pdf), "--page", "0", "--out", str(out)]) == 2
    )
    assert "invalid page" in capsys.readouterr().err

    assert (
        dataplane.main(
            [
                "render_crop",
                str(pdf),
                "--page",
                "1",
                "--out",
                str(out),
                "--renderer",
                "ghostscript",
            ]
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "unsupported renderer" in err
    assert "ghostscript" in err

    assert (
        dataplane.main(["render_crop", str(pdf), "--page", "2", "--out", str(out)]) == 2
    )
    assert "invalid page" in capsys.readouterr().err
    assert not out.exists()


def test_missing_renderer_leaves_text_digest_available(tmp_path, monkeypatch, capsys):
    source = tmp_path / "app"
    source.mkdir()
    (source / "notes.txt").write_text("alpha\n")
    (source / "scan.pdf").write_bytes(
        b"%PDF-1.4\n1 0 obj\n<< /Type /XObject /Subtype /Image >>\nendobj\n%%EOF\n"
    )
    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.setitem(sys.modules, "pymupdf", None)
    monkeypatch.setitem(sys.modules, "fitz", None)
    tools = tmp_path / "tools"

    view = dataplane.digest(source, tools)
    entries = {entry["path"]: entry for entry in view["inventory"]}
    assert entries["scan.pdf"]["flags"] == ["NEEDS_VISUAL_INSPECTION"]
    assert [rule["text"] for rule in view["rules"]] == ["alpha"]

    out = tmp_path / "page.png"
    code = dataplane.main(
        ["render_crop", str(source / "scan.pdf"), "--page", "1", "--out", str(out)]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "renderer unavailable" in err
    assert "Traceback" not in err
    assert not out.exists()


def test_visual_hint_does_not_trigger_rendering(tmp_path, monkeypatch):
    module = load_fake_pymupdf(monkeypatch, tmp_path)
    calls = []
    original = module.Page.get_pixmap

    def spy(self, **kwargs):
        calls.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(module.Page, "get_pixmap", spy)
    monkeypatch.setitem(sys.modules, "pypdf", None)
    source = tmp_path / "scan"
    source.mkdir()
    (source / "sheet.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    tools = tmp_path / "tools"

    view = dataplane.digest(source, tools)

    assert view["inventory"][0]["flags"] == ["NEEDS_VISUAL_INSPECTION"]
    assert calls == []
    assert not list(source.glob("*.png"))
    assert not list(tools.glob("*.png"))


def test_hermes_config_enables_vision_only_when_requested(monkeypatch):
    monkeypatch.setenv("MODEL_NAME", "gemini-4-neon")
    relay = types.SimpleNamespace(
        url="http://127.0.0.1:9",
        token="tok",
        context_length=None,
        effort=lambda: "medium",
    )
    session = types.SimpleNamespace(workdir="/app", mcp_servers=[])

    monkeypatch.delenv("ENABLE_VISION", raising=False)
    default = serve.hermes_config(session, None, {"model": {}, "providers": {}}, relay)
    assert "vision" in default["agent"]["disabled_toolsets"]

    monkeypatch.setenv("ENABLE_VISION", "1")
    enabled = serve.hermes_config(session, None, {"model": {}, "providers": {}}, relay)
    assert "vision" not in enabled["agent"]["disabled_toolsets"]
    assert "browser" in enabled["agent"]["disabled_toolsets"]
    assert "vision" in serve.DISABLED_TOOLSETS


def test_digest_extracts_verbatim_conflicts_with_stable_ids(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    lines = [
        "Drawing set: grid A",
        "Superseded drawing S-2.",
        "Rev A applies.",
        "Revision 3 applies.",
        "RFI 14: door width 900 mm.",
        "Addendum 1 applies.",
        "Accepted submittal for concrete.",
        "Record set is controlling.",
        "Differ from the issued set.",
        "Void the earlier sheet.",
        "As-built conditions.",
        "Replaced by sheet S-3.",
        "Override the note.",
        "RFI 14 accepted: door width 900 mm.",
    ]
    (source / "notes.txt").write_text("\n".join(lines) + "\n")
    write_docx(source / "spec.docx", ["Superseded detail for door 4"])
    tools = tmp_path / "tools"

    first = run_digest(source, tools)
    assert first.returncode == 0, first.stderr.decode()
    first_view = json.loads(first.stdout)
    second = run_digest(source, tools)
    assert second.returncode == 0, second.stderr.decode()
    second_view = json.loads(second.stdout)

    conflicts = first_view["conflicts"]
    assert conflicts == second_view["conflicts"]
    assert len({entry["id"] for entry in conflicts}) == len(conflicts)
    assert len(conflicts) <= 150
    assert encoded_len(conflicts) <= dataplane.MAX_CONFLICTS_BYTES
    kinds = {entry["kind"] for entry in conflicts}
    assert kinds == {
        "superseded",
        "rev",
        "revision",
        "rfi",
        "addendum",
        "accepted",
        "record set",
        "differ",
        "void",
        "as-built",
        "replaced by",
        "override",
    }
    rfi_line = lines.index("RFI 14 accepted: door width 900 mm.") + 1
    rfi = next(
        entry
        for entry in conflicts
        if entry["source"] == "notes.txt" and entry["line"] == rfi_line
    )
    assert rfi["anchor"] == f"notes.txt:{rfi_line}"
    assert rfi["text"] == lines[rfi_line - 1]
    assert rfi["kind"] == "rfi"
    docx = next(entry for entry in conflicts if entry["source"] == "spec.docx")
    assert docx["anchor"] == "spec.docx:1"
    assert docx["text"] == "Superseded detail for door 4"
    assert (tools / "index.db").is_file()


def test_lookup_returns_anchored_verbatim_evidence(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    lines = [
        "General notes",
        "RFI 14 accepted: door width 900 mm.",
        "Accepted submittal: keep 800 mm.",
        "Superseded by Rev 2.",
    ]
    (source / "notes.txt").write_text("\n".join(lines) + "\n")
    tools = tmp_path / "tools"
    digest_result = run_digest(source, tools)
    assert digest_result.returncode == 0, digest_result.stderr.decode()
    digest_view = json.loads(digest_result.stdout)
    expected = next(
        entry for entry in digest_view["conflicts"] if entry["anchor"] == "notes.txt:2"
    )

    result = run_lookup(tools, "RFI", "--top-k", "1")

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_LOOKUP_BYTES
    assert b"Traceback" not in result.stderr
    view = json.loads(result.stdout)
    assert view["query"] == "RFI"
    assert view["top_k"] == 1
    assert view["count"] == 1
    assert len(view["matches"]) == 1
    match = view["matches"][0]
    assert match["id"] == expected["id"]
    assert match["anchor"] == "notes.txt:2"
    assert match["source"] == "notes.txt"
    assert match["line"] == 2
    assert match["text"] == lines[1]
    assert isinstance(match["score"], float)

    default = json.loads(run_lookup(tools, "accepted").stdout)
    assert default["top_k"] == 10
    assert len(default["matches"]) == 2
    assert {item["anchor"] for item in default["matches"]} == {
        "notes.txt:2",
        "notes.txt:3",
    }


def test_lookup_handles_missing_and_empty_index(tmp_path):
    tools = tmp_path / "tools"
    missing = run_lookup(tools, "RFI")
    assert missing.returncode == 0
    assert b"Traceback" not in missing.stderr
    missing_view = json.loads(missing.stdout)
    assert missing_view["matches"] == []
    assert missing_view["count"] == 0
    assert missing_view["error"]

    source = tmp_path / "empty"
    source.mkdir()
    assert run_digest(source, tools).returncode == 0
    empty = run_lookup(tools, "RFI")
    assert empty.returncode == 0
    assert b"Traceback" not in empty.stderr
    empty_view = json.loads(empty.stdout)
    assert empty_view["matches"] == []
    assert empty_view["count"] == 0
    assert "error" not in empty_view


def test_lookup_handles_malformed_queries(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "notes.txt").write_text("RFI 14 accepted: door width 900 mm.\n")
    tools = tmp_path / "tools"
    assert run_digest(source, tools).returncode == 0

    for query in ('"', "***", "", "NEAR(", "AND OR", "RFI: door*"):
        result = run_lookup(tools, query)
        assert result.returncode == 0, (query, result.stderr.decode())
        assert b"Traceback" not in result.stderr
        assert len(result.stdout) <= dataplane.MAX_LOOKUP_BYTES
        view = json.loads(result.stdout)
        if query in ('"', "***", ""):
            assert view["error"]
            assert view["matches"] == []
        if query == "RFI: door*":
            assert view["matches"][0]["anchor"] == "notes.txt:1"


def test_lookup_examples_and_top_k_bound(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    lines = [f"RFI {index} accepted for door {index}." for index in range(14)]
    (source / "rfis.txt").write_text("\n".join(lines) + "\n")
    tools = tmp_path / "tools"
    assert run_digest(source, tools).returncode == 0

    result = run_lookup(tools, "--examples", "--top-k", "3")

    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["count"] == 0
    assert view["matches"] == []
    assert [item["anchor"] for item in view["examples"]] == [
        "rfis.txt:1",
        "rfis.txt:2",
        "rfis.txt:3",
    ]
    assert view["examples"][0]["text"] == lines[0]

    ranked = json.loads(run_lookup(tools, "RFI", "--top-k", "1000").stdout)
    assert ranked["top_k"] == dataplane.MAX_TOP_K
    assert len(ranked["matches"]) == 14


def test_conflicts_bounded_to_150_entries_and_20kb(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    lines = [f"RFI {index:03d} accepted" for index in range(300)]
    (source / "many.txt").write_text("\n".join(lines) + "\n")
    tools = tmp_path / "tools"

    result = run_digest(source, tools)

    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert len(view["conflicts"]) == 150
    assert encoded_len(view["conflicts"]) <= dataplane.MAX_CONFLICTS_BYTES
    assert any("conflicts truncated" in line for line in view["warnings"])
    truncated = json.loads(run_lookup(tools, "RFI 250", "--top-k", "1").stdout)
    assert truncated["count"] == 1
    assert truncated["matches"][0]["anchor"] == "many.txt:251"
    assert truncated["matches"][0]["text"] == "RFI 250 accepted"


def test_index_truncation_warns_at_limit(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    lines = [
        f"RFI {index} accepted" for index in range(dataplane.MAX_INDEX_ENTRIES + 1)
    ]
    (source / "huge.txt").write_text("\n".join(lines) + "\n")
    tools = tmp_path / "tools"

    result = run_digest(source, tools)

    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert len(view["conflicts"]) == 150
    assert any("index truncated at" in line for line in view["warnings"])


def test_lookup_output_stays_within_12kb(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    lines = [f"RFI {index} " + "detail " * 40 for index in range(80)]
    (source / "long.txt").write_text("\n".join(lines) + "\n")
    tools = tmp_path / "tools"
    assert run_digest(source, tools).returncode == 0

    result = run_lookup(tools, "RFI", "--top-k", "50")

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_LOOKUP_BYTES
    view = json.loads(result.stdout)
    assert 0 < len(view["matches"]) < 50
    assert view["count"] == len(view["matches"])
    assert encoded_len(view) + 1 <= dataplane.MAX_LOOKUP_BYTES


def test_lookup_warm_p95_under_50ms_on_documented_corpus(tmp_path):
    """Corpus: 60 text files, 720 lines, 60 conflict entries in index.db.

    Warm-up: 5 lookups. Measured: 50 in-process lookups cycling five terms.
    """
    source = tmp_path / "app"
    source.mkdir()
    for file_index in range(60):
        lines = [f"General note {file_index}-{line}" for line in range(11)]
        lines.insert(
            file_index % 12,
            f"RFI {file_index} accepted for revision {file_index}",
        )
        (source / f"doc-{file_index:02d}.txt").write_text("\n".join(lines) + "\n")
    tools = tmp_path / "tools"
    dataplane.digest(source, tools)
    terms = ["RFI", "accepted", "revision", "General", "missing-term"]
    for index in range(5):
        dataplane.lookup(terms[index % len(terms)], tools)
    timings = []
    for index in range(50):
        started = time.perf_counter()
        dataplane.lookup(terms[index % len(terms)], tools)
        timings.append(time.perf_counter() - started)
    p95 = sorted(timings)[max(0, math.ceil(0.95 * len(timings)) - 1)]
    print(
        f"corpus=60 files/720 lines/60 conflicts warmup=5 queries=50 "
        f"p95_ms={p95 * 1000:.2f}"
    )
    assert p95 < 0.050


def run_snapshot(action, label, source, tools, snapshots):
    command = [
        sys.executable,
        str(SCRIPT),
        "snapshot",
        action,
        label,
        "--tools-dir",
        str(tools),
        "--snapshots-dir",
        str(snapshots),
    ]
    if source is not None:
        command += ["--source", str(source)]
    return subprocess.run(command, capture_output=True, check=False)


def test_snapshot_round_trip_restores_changed_deleted_and_removes_orphans(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "keep.txt").write_text("keep\n")
    (source / "change.txt").write_text("original change\n")
    (source / "delete.txt").write_text("original delete\n")
    (source / "nested").mkdir()
    (source / "nested" / "input.txt").write_text("nested\n")
    tools = tmp_path / "tools"
    snapshots = tmp_path / "snapshots"
    assert run_digest(source, tools).returncode == 0
    before = hash_files(source)

    saved = run_snapshot("save", "pre_gate", source, tools, snapshots)
    assert saved.returncode == 0, saved.stderr.decode()
    assert hash_files(source) == before

    (source / "change.txt").write_text("mutated\n")
    (source / "delete.txt").unlink()
    (source / "orphan.txt").write_text("orphan\n")
    (source / "nested" / "new").mkdir()
    (source / "nested" / "new" / "orphan2.txt").write_text("orphan2\n")

    restored = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert restored.returncode == 0, restored.stderr.decode()
    summary = json.loads(restored.stdout)
    assert summary["verified"] is True
    assert summary["restored"] == ["change.txt", "delete.txt"]
    assert summary["removed"] == ["nested/new/orphan2.txt", "orphan.txt"]
    assert summary["backed_up"] == [
        "change.txt",
        "nested/new/orphan2.txt",
        "orphan.txt",
    ]
    assert hash_files(source) == before
    backup = snapshots / "_originals" / "pre_gate"
    assert (backup / "change.txt").read_text() == "mutated\n"
    assert (backup / "orphan.txt").read_text() == "orphan\n"
    assert not (backup / "delete.txt").exists()

    repeated = run_snapshot("restore", "pre_gate", None, tools, snapshots)
    assert repeated.returncode == 0, repeated.stderr.decode()
    repeated_summary = json.loads(repeated.stdout)
    assert repeated_summary["restored"] == []
    assert repeated_summary["removed"] == []
    assert repeated_summary["backed_up"] == []
    assert hash_files(source) == before
    assert (backup / "change.txt").read_text() == "mutated\n"


def test_snapshot_stores_only_changed_files_and_records_deleted(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "a.txt").write_text("alpha\n")
    (source / "b.txt").write_text("beta\n")
    (source / "c.txt").write_text("gamma\n")
    tools = tmp_path / "tools"
    snapshots = tmp_path / "snapshots"
    assert run_digest(source, tools).returncode == 0

    (source / "a.txt").write_text("alpha saved\n")
    (source / "b.txt").unlink()
    (source / "new.txt").write_text("new saved\n")
    saved_state = hash_files(source)

    saved = run_snapshot("save", "pre_gate", source, tools, snapshots)
    assert saved.returncode == 0, saved.stderr.decode()
    assert hash_files(source) == saved_state

    snapshot_dir = snapshots / "pre_gate"
    assert sorted(path.name for path in snapshot_dir.iterdir()) == [
        "files",
        "manifest.json",
    ]
    stored_files = sorted(
        path.relative_to(snapshot_dir / "files").as_posix()
        for path in (snapshot_dir / "files").rglob("*")
        if path.is_file()
    )
    assert stored_files == ["a.txt", "new.txt"]
    manifest = json.loads((snapshot_dir / "manifest.json").read_text())
    assert manifest["label"] == "pre_gate"
    assert manifest["root"] == str(source.resolve())
    assert manifest["files"] == saved_state
    assert manifest["stored"] == {
        "a.txt": saved_state["a.txt"],
        "new.txt": saved_state["new.txt"],
    }
    assert manifest["deleted"] == ["b.txt"]

    (source / "a.txt").write_text("alpha mutated\n")
    (source / "c.txt").unlink()
    (source / "new.txt").unlink()
    (source / "orphan.txt").write_text("orphan\n")

    restored = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert restored.returncode == 0, restored.stderr.decode()
    assert hash_files(source) == saved_state
    assert not (source / "b.txt").exists()
    assert not (source / "orphan.txt").exists()
    repeated = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert repeated.returncode == 0, repeated.stderr.decode()
    assert hash_files(source) == saved_state


def test_snapshot_rejects_corrupt_manifest_and_tampered_files_before_mutation(
    tmp_path,
):
    source = tmp_path / "app"
    source.mkdir()
    (source / "a.txt").write_text("alpha\n")
    (source / "b.txt").write_text("beta\n")
    tools = tmp_path / "tools"
    snapshots = tmp_path / "snapshots"
    assert run_digest(source, tools).returncode == 0
    (source / "a.txt").write_text("alpha saved\n")
    assert run_snapshot("save", "pre_gate", source, tools, snapshots).returncode == 0
    manifest_path = snapshots / "pre_gate" / "manifest.json"
    good_manifest = manifest_path.read_text()

    (source / "a.txt").write_text("alpha mutated\n")
    (source / "orphan.txt").write_text("orphan\n")
    mutated = hash_files(source)

    manifest_path.write_text("{not json")
    corrupt = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert corrupt.returncode == 2
    assert "corrupt manifest" in corrupt.stderr.decode()
    assert hash_files(source) == mutated

    tampered = json.loads(good_manifest)
    tampered["stored"]["a.txt"] = "0" * 64
    manifest_path.write_text(json.dumps(tampered))
    mismatch = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert mismatch.returncode == 2
    assert "stored hash mismatch" in mismatch.stderr.decode()
    assert hash_files(source) == mutated

    manifest_path.write_text(good_manifest)
    blob = snapshots / "pre_gate" / "files" / "a.txt"
    blob.write_text("tampered blob\n")
    bad_blob = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert bad_blob.returncode == 2
    assert "hash mismatch" in bad_blob.stderr.decode()
    assert hash_files(source) == mutated
    assert not (snapshots / "_originals" / "pre_gate").exists()

    blob.write_text("alpha saved\n")
    ok = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert ok.returncode == 0, ok.stderr.decode()
    assert (source / "a.txt").read_text() == "alpha saved\n"
    assert not (source / "orphan.txt").exists()


def test_snapshot_rejects_traversal_and_symlink_escape_before_mutation(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "a.txt").write_text("alpha\n")
    tools = tmp_path / "tools"
    snapshots = tmp_path / "snapshots"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "target.txt").write_text("outside\n")
    outside_before = hash_files(outside)
    assert run_digest(source, tools).returncode == 0
    (source / "a.txt").write_text("alpha saved\n")
    assert run_snapshot("save", "pre_gate", source, tools, snapshots).returncode == 0
    manifest_path = snapshots / "pre_gate" / "manifest.json"
    good_manifest = manifest_path.read_text()

    (source / "a.txt").write_text("mutated\n")
    (source / "orphan.txt").write_text("orphan\n")
    mutated = hash_files(source)

    traversal = json.loads(good_manifest)
    traversal["files"]["../escape.txt"] = "0" * 64
    manifest_path.write_text(json.dumps(traversal))
    rejected = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert rejected.returncode == 2
    assert "unsafe path" in rejected.stderr.decode()
    assert hash_files(source) == mutated
    assert not (tmp_path / "escape.txt").exists()

    manifest_path.write_text(good_manifest)
    (source / "escape").symlink_to(outside, target_is_directory=True)
    escaped = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert escaped.returncode == 2
    assert "symlink escapes root" in escaped.stderr.decode()
    assert hash_files(source) == mutated
    assert hash_files(outside) == outside_before
    assert not (snapshots / "_originals" / "pre_gate").exists()

    (source / "escape").unlink()
    (source / "a.txt").unlink()
    (source / "a.txt").symlink_to(outside / "target.txt")
    linked_target = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert linked_target.returncode == 2
    assert "symlink" in linked_target.stderr.decode()
    assert (source / "orphan.txt").exists()
    assert hash_files(outside) == outside_before

    (source / "a.txt").unlink()
    (source / "a.txt").write_text("mutated\n")
    blob = snapshots / "pre_gate" / "files" / "a.txt"
    blob.unlink()
    blob.symlink_to(outside / "target.txt")
    linked_blob = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert linked_blob.returncode == 2
    assert "symlink" in linked_blob.stderr.decode()
    assert hash_files(source) == mutated
    assert hash_files(outside) == outside_before


def test_snapshot_rejects_unsafe_labels_and_missing_baseline(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "a.txt").write_text("alpha\n")
    tools = tmp_path / "tools"
    snapshots = tmp_path / "snapshots"

    missing = run_snapshot("save", "pre_gate", source, tools, snapshots)
    assert missing.returncode == 2
    assert "missing baseline hashes" in missing.stderr.decode()
    assert not snapshots.exists()

    assert run_digest(source, tools).returncode == 0
    for label in ("../escape", "a/b", "..", ".hidden"):
        saved = run_snapshot("save", label, source, tools, snapshots)
        restored = run_snapshot("restore", label, source, tools, snapshots)
        assert saved.returncode == 2
        assert restored.returncode == 2
        assert "invalid snapshot label" in saved.stderr.decode()
        assert "invalid snapshot label" in restored.stderr.decode()
    assert not (tmp_path / "escape").exists()
    assert not (snapshots / "escape").exists()


def test_snapshot_restore_replaces_orphan_file_blocking_restored_directory(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "sub").mkdir()
    (source / "sub" / "c.txt").write_text("original\n")
    tools = tmp_path / "tools"
    snapshots = tmp_path / "snapshots"
    assert run_digest(source, tools).returncode == 0
    (source / "sub" / "c.txt").write_text("saved\n")
    assert run_snapshot("save", "pre_gate", source, tools, snapshots).returncode == 0

    (source / "sub" / "c.txt").unlink()
    (source / "sub").rmdir()
    (source / "sub").write_text("blocking orphan\n")

    restored = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert restored.returncode == 0, restored.stderr.decode()
    summary = json.loads(restored.stdout)
    assert summary["restored"] == ["sub/c.txt"]
    assert summary["removed"] == ["sub"]
    assert summary["verified"] is True
    assert (source / "sub").is_dir()
    assert (source / "sub" / "c.txt").read_text() == "saved\n"
    backup = snapshots / "_originals" / "pre_gate" / "sub"
    assert backup.read_text() == "blocking orphan\n"
    repeated = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert repeated.returncode == 0, repeated.stderr.decode()
    assert json.loads(repeated.stdout)["restored"] == []


def test_snapshot_restore_rejects_baseline_file_blocking_restored_directory(tmp_path):
    source = tmp_path / "app"
    source.mkdir()
    (source / "sub").write_text("baseline file\n")
    tools = tmp_path / "tools"
    snapshots = tmp_path / "snapshots"
    assert run_digest(source, tools).returncode == 0
    (source / "sub").unlink()
    (source / "sub").mkdir()
    (source / "sub" / "c.txt").write_text("saved\n")
    assert run_snapshot("save", "pre_gate", source, tools, snapshots).returncode == 0

    (source / "sub" / "c.txt").unlink()
    (source / "sub").rmdir()
    (source / "sub").write_text("blocking baseline file\n")
    (source / "orphan.txt").write_text("orphan\n")
    mutated = hash_files(source)

    rejected = run_snapshot("restore", "pre_gate", source, tools, snapshots)
    assert rejected.returncode == 2
    assert "non-directory path: sub" in rejected.stderr.decode()
    assert hash_files(source) == mutated
    assert (source / "orphan.txt").exists()
    assert not (snapshots / "_originals" / "pre_gate").exists()


def run_lock_register(source, tools, app_root):
    command = [
        sys.executable,
        str(SCRIPT),
        "lock-register",
        "--tools-dir",
        str(tools),
        "--app-root",
        str(app_root),
    ]
    if source is not None:
        command.insert(3, str(source))
    return subprocess.run(command, capture_output=True, check=False)


def test_lock_register_validates_backs_up_and_locks_readonly(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "out").mkdir()
    source = app / "register.json"
    register = {
        "expected_artifact": "out/report.xlsx",
        "verify_tokens": ["R-14", "door width 900 mm"],
        "verify_numbers": [
            {"val": 1000, "unit": "W", "rel_tol": 0},
            {"val": 1.5, "unit": "m", "rel_tol": 0.02},
        ],
        "conflict_ids": ["conflict-abc123def456"],
    }
    source.write_text(json.dumps(register))
    assert stat.S_IMODE(source.stat().st_mode) != 0o444
    tools = tmp_path / "tools"

    result = run_lock_register(source, tools, app)

    assert result.returncode == 0, result.stderr.decode()
    assert b"Traceback" not in result.stderr
    assert len(result.stdout) <= dataplane.MAX_REGISTER_BYTES
    summary = json.loads(result.stdout)
    assert summary["locked"] is True
    assert summary["missing"] is False
    assert summary["mode"] == "0444"
    assert summary["expected_artifact"] == "out/report.xlsx"
    assert summary["verify_tokens"] == register["verify_tokens"]
    assert summary["verify_numbers"] == register["verify_numbers"]
    assert summary["conflict_ids"] == register["conflict_ids"]
    assert summary["counts"] == {
        "verify_tokens": 2,
        "verify_numbers": 2,
        "conflict_ids": 1,
    }
    assert summary["truncated"] is False
    assert stat.S_IMODE(source.stat().st_mode) == 0o444
    backup = tools / "register.json"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o444
    assert json.loads(backup.read_text()) == register
    assert dataplane.load_register(tools, app) == register

    repeated = run_lock_register(source, tools, app)
    assert repeated.returncode == 0, repeated.stderr.decode()
    assert json.loads(repeated.stdout)["locked"] is True
    assert json.loads(backup.read_text()) == register
    assert stat.S_IMODE(source.stat().st_mode) == 0o444


def test_lock_register_rejects_invalid_without_chmod_or_backup_overwrite(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    tools = tmp_path / "tools"
    source = app / "register.json"
    good = {
        "expected_artifact": "report.md",
        "verify_tokens": ["grade 4000 psi"],
        "verify_numbers": [{"val": 4000, "unit": "psi", "rel_tol": 0.01}],
        "conflict_ids": ["conflict-0123456789ab"],
    }
    source.write_text(json.dumps(good))
    assert run_lock_register(source, tools, app).returncode == 0
    backup = tools / "register.json"
    good_backup = backup.read_bytes()
    outside = tmp_path / "outside"
    outside.mkdir()
    (app / "link").symlink_to(outside, target_is_directory=True)

    invalid_cases = [
        ("{not json", "malformed register JSON"),
        ("[]", "JSON object"),
        ('{"verify_tokens": []}', "expected_artifact"),
        (
            '{"expected_artifact": "report.md", "verify_tokens": "grade"}',
            "verify_tokens",
        ),
        ('{"expected_artifact": "report.md", "verify_tokens": [1]}', "verify_tokens"),
        (
            '{"expected_artifact": "report.md", "verify_tokens": [""]}',
            "verify_tokens",
        ),
        (
            '{"expected_artifact": "report.md", "verify_numbers": {}}',
            "verify_numbers",
        ),
        (
            '{"expected_artifact": "report.md", "verify_numbers": [1]}',
            "verify_numbers",
        ),
        (
            (
                '{"expected_artifact": "report.md", "verify_numbers": '
                '[{"val": true, "unit": "W", "rel_tol": 0}]}'
            ),
            "number",
        ),
        (
            (
                '{"expected_artifact": "report.md", "verify_numbers": '
                '[{"val": 1, "unit": "", "rel_tol": 0}]}'
            ),
            "unit",
        ),
        (
            (
                '{"expected_artifact": "report.md", "verify_numbers": '
                '[{"val": 1, "unit": "W"}]}'
            ),
            "rel_tol",
        ),
        (
            (
                '{"expected_artifact": "report.md", "verify_numbers": '
                '[{"val": 1, "unit": "W", "rel_tol": -0.1}]}'
            ),
            "nonnegative",
        ),
        (
            (
                '{"expected_artifact": "report.md", "verify_numbers": '
                '[{"val": 1, "unit": "W", "rel_tol": true}]}'
            ),
            "number",
        ),
        (
            (
                '{"expected_artifact": "report.md", "verify_numbers": '
                '[{"val": 1e999, "unit": "W", "rel_tol": 0}]}'
            ),
            "finite",
        ),
        (
            (
                '{"expected_artifact": "report.md", "verify_numbers": '
                '[{"val": 1, "unit": "W", "rel_tol": NaN}]}'
            ),
            "malformed register JSON",
        ),
        ('{"expected_artifact": "../escape.md"}', "unsafe path"),
        ('{"expected_artifact": "/etc/passwd"}', "unsafe path"),
        ('{"expected_artifact": "a/../../escape.md"}', "unsafe path"),
        ('{"expected_artifact": "link/out.md"}', "symlink"),
        (
            '{"expected_artifact": "report.md", "conflict_ids": "conflict-1"}',
            "conflict_ids",
        ),
        ('{"expected_artifact": "report.md", "conflict_ids": [""]}', "conflict"),
        ('{"expected_artifact": 3}', "expected_artifact"),
        ('{"expected_artifact": []}', "expected_artifact"),
    ]
    for text, needle in invalid_cases:
        source.chmod(0o644)
        source.write_text(text)
        result = run_lock_register(source, tools, app)
        assert result.returncode == 2, (text, result.stdout, result.stderr)
        assert needle in result.stderr.decode(), (text, result.stderr.decode())
        assert b"Traceback" not in result.stderr
        assert stat.S_IMODE(source.stat().st_mode) == 0o644, text
        assert backup.read_bytes() == good_backup, text
        assert stat.S_IMODE(backup.stat().st_mode) == 0o444
        assert dataplane.load_register(tools, app) == good


def test_lock_register_missing_register_is_usable_without_backup(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    tools = tmp_path / "tools"
    missing = app / "register.json"

    result = run_lock_register(missing, tools, app)

    assert result.returncode == 0, result.stderr.decode()
    assert b"Traceback" not in result.stderr
    assert len(result.stdout) <= dataplane.MAX_REGISTER_BYTES
    summary = json.loads(result.stdout)
    assert summary["locked"] is False
    assert summary["missing"] is True
    assert not (tools / "register.json").exists()
    assert dataplane.load_register(tools, app) is None

    (app / "deliverable.txt").write_text("evidence\n")
    assert run_digest(app, tools).returncode == 0
    digest_view = json.loads((tools / "digest_full.json").read_text())
    assert "deliverable.txt" in {entry["path"] for entry in digest_view["inventory"]}
    assert dataplane.load_register(tools, app) is None


def test_lock_register_missing_source_keeps_good_backup(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    tools = tmp_path / "tools"
    source = app / "register.json"
    register = {
        "expected_artifact": "report.md",
        "verify_tokens": ["keep"],
        "verify_numbers": [],
        "conflict_ids": [],
    }
    source.write_text(json.dumps(register))
    assert run_lock_register(source, tools, app).returncode == 0
    source.unlink()

    result = run_lock_register(source, tools, app)

    assert result.returncode == 0, result.stderr.decode()
    assert json.loads(result.stdout)["missing"] is True
    assert dataplane.load_register(tools, app) == register


def test_lock_register_summary_stays_bounded_for_large_valid_register(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    tools = tmp_path / "tools"
    source = app / "register.json"
    register = {
        "expected_artifact": ["out/a.txt", "out/b.xlsx"],
        "verify_tokens": [f"tokens-{index:03d}-" + "é" * 80 for index in range(400)],
        "verify_numbers": [
            {"val": index + 0.5, "unit": "kW", "rel_tol": 0.01} for index in range(400)
        ],
        "conflict_ids": [f"conflict-{index:012x}" for index in range(100)],
    }
    source.write_text(json.dumps(register))

    result = run_lock_register(source, tools, app)

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_REGISTER_BYTES
    summary = json.loads(result.stdout)
    assert summary["truncated"] is True
    assert summary["counts"] == {
        "verify_tokens": 400,
        "verify_numbers": 400,
        "conflict_ids": 100,
    }
    assert summary["expected_artifact"] == ["out/a.txt", "out/b.xlsx"]
    backup = json.loads((tools / "register.json").read_text())
    assert backup == register
    assert stat.S_IMODE(source.stat().st_mode) == 0o444
    assert stat.S_IMODE((tools / "register.json").stat().st_mode) == 0o444


def test_lock_register_failure_keeps_source_permissions_and_no_temp(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    tools = tmp_path / "tools"
    backup_dir = tools / "register.json"
    backup_dir.mkdir(parents=True)
    source = app / "register.json"
    source.write_text(
        json.dumps(
            {
                "expected_artifact": "report.md",
                "verify_tokens": ["keep"],
                "verify_numbers": [],
                "conflict_ids": [],
            }
        )
    )
    assert stat.S_IMODE(source.stat().st_mode) == 0o644

    result = run_lock_register(source, tools, app)

    assert result.returncode == 2
    assert b"Traceback" not in result.stderr
    assert stat.S_IMODE(source.stat().st_mode) == 0o644
    assert backup_dir.is_dir()
    assert not (tools / ".register.json.tmp").exists()
    assert list(tools.iterdir()) == [backup_dir]


def write_formula_xlsx(path, cells):
    cell_xml = []
    for ref, formula, cached in cells:
        attrs = f' r="{ref}"'
        if cached in ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?"):
            attrs += ' t="e"'
        children = ""
        if formula is not None:
            children += f"<f>{escape(formula)}</f>"
        if cached is not None:
            children += f"<v>{escape(str(cached))}</v>"
        cell_xml.append(f"<c{attrs}>{children}</c>")
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData><row r="1">{"".join(cell_xml)}</row></sheetData></worksheet>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        'relationships"><Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)


def write_valid_xlsx(path, label="final"):
    write_xlsx(path, {"Data": [["Item", label], ["Door", 2]]})


def run_file_gate(instruction_file, source, tools, *extra):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "file_gate",
            "--instruction-file",
            str(instruction_file),
            "--source",
            str(source),
            "--tools-dir",
            str(tools),
            *extra,
        ],
        capture_output=True,
        check=False,
    )


def install_fake_openpyxl(monkeypatch, rows=(("1",),)):
    class Sheet:
        title = "Sheet1"

        def iter_rows(self, values_only=True):
            return iter(rows)

    class Book:
        def __init__(self):
            self.worksheets = [Sheet()]
            self.closed = False

        def close(self):
            self.closed = True

    module = types.ModuleType("openpyxl")
    module.load_workbook = lambda *_args, **_kwargs: Book()
    monkeypatch.setitem(sys.modules, "openpyxl", module)


def test_file_gate_instruction_target_positive_and_unchanged_starter(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    report = app / "report.xlsx"
    write_valid_xlsx(report, "starter")
    tools = tmp_path / "tools"
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Create `/app/report.xlsx` with the final summary.\n")
    assert run_digest(app, tools).returncode == 0
    (app / "memo.txt").write_text("unrelated\n")

    unchanged = run_file_gate(instruction, app, tools)
    assert unchanged.returncode == 0, unchanged.stderr.decode()
    view = json.loads(unchanged.stdout)
    assert view["pass"] is False
    assert view["targets"][0]["path"] == "report.xlsx"
    assert view["targets"][0]["sources"] == ["instruction"]
    assert any(defect["code"] == "unchanged" for defect in view["defects"])

    write_valid_xlsx(report, "final")
    changed = run_file_gate(instruction, app, tools)
    assert changed.returncode == 0, changed.stderr.decode()
    view = json.loads(changed.stdout)
    assert view["pass"] is True
    assert view["defects"] == []
    assert view["targets"][0]["path"] == "report.xlsx"
    assert view["targets"][0]["changed"] is True


def test_file_gate_stray_valid_file_cannot_mask_missing_target(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "notes.txt").write_text("starter\n")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    (app / "memo.txt").write_text("stray valid change\n")
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Deliver /app/report.xlsx before finishing.\n")

    result = run_file_gate(instruction, app, tools)

    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is False
    assert [target["path"] for target in view["targets"]] == ["report.xlsx"]
    assert view["targets"][0]["status"] == "missing"
    assert any(
        defect["target"] == "report.xlsx" and defect["code"] == "missing"
        for defect in view["defects"]
    )


def test_file_gate_expected_artifact_source(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "out").mkdir()
    report = app / "out" / "report.md"
    report.write_text("starter memo\n")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    source = app / "register.json"
    source.write_text(
        json.dumps(
            {
                "expected_artifact": "out/report.md",
                "verify_tokens": [],
                "verify_numbers": [],
                "conflict_ids": [],
            }
        )
    )
    assert run_lock_register(source, tools, app).returncode == 0
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Complete the requested memo.\n")

    unchanged = run_file_gate(instruction, app, tools)
    view = json.loads(unchanged.stdout)
    assert view["pass"] is False
    assert any(defect["code"] == "unchanged" for defect in view["defects"])

    report.write_text("final memo with evidence\n")
    changed = run_file_gate(instruction, app, tools)
    view = json.loads(changed.stdout)
    assert view["pass"] is True
    assert view["targets"][0]["path"] == "out/report.md"
    assert view["targets"][0]["sources"] == ["expected_artifact"]

    report.unlink()
    missing = run_file_gate(instruction, app, tools)
    view = json.loads(missing.stdout)
    assert view["pass"] is False
    assert any(defect["code"] == "missing" for defect in view["defects"])


def test_file_gate_sha_diff_fallback_ignores_hidden_and_temp_noise(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "notes.txt").write_text("starter\n")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Complete the deliverable.\n")

    empty = run_file_gate(instruction, app, tools)
    view = json.loads(empty.stdout)
    assert view["pass"] is False
    assert any(defect["code"] == "no_target" for defect in view["defects"])

    (app / "notes.txt").write_text("a real changed deliverable\n")
    positive = run_file_gate(instruction, app, tools)
    view = json.loads(positive.stdout)
    assert view["pass"] is True
    assert view["targets"][0]["path"] == "notes.txt"
    assert view["targets"][0]["sources"] == ["diff"]

    assert run_digest(app, tools).returncode == 0
    (app / ".cache").mkdir()
    (app / ".cache" / "hidden.txt").write_text("hidden\n")
    (app / "~$notes.docx").write_text("office lock\n")
    (app / "scratch.tmp").write_text("temporary\n")
    (app / "draft.txt~").write_text("editor backup\n")
    noise = run_file_gate(instruction, app, tools)
    view = json.loads(noise.stdout)
    assert view["pass"] is False
    assert any(defect["code"] == "no_target" for defect in view["defects"])
    assert view["targets"] == []


def test_file_gate_pure_mcp_requires_action_evidence(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "notes.txt").write_text("starter\n")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    (app / "stray.txt").write_text("valid stray file\n")
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Use the compliance MCP server to submit the notice.\n")

    missing = run_file_gate(instruction, app, tools)
    view = json.loads(missing.stdout)
    assert view["pass"] is False
    assert any(defect["code"] == "mcp_evidence" for defect in view["defects"])

    evidence = tmp_path / "mcp_evidence.json"
    evidence.write_text(json.dumps([{"tool": "submit_notice", "ok": True}]))
    passed = run_file_gate(instruction, app, tools, "--mcp-evidence", str(evidence))
    view = json.loads(passed.stdout)
    assert view["pass"] is True
    assert view["defects"] == []
    assert view["targets"][0]["kind"] == "mcp"
    assert view["targets"][0]["actions"] == 1

    evidence.write_text("[]")
    denied = run_file_gate(instruction, app, tools, "--mcp-evidence", str(evidence))
    view = json.loads(denied.stdout)
    assert view["pass"] is False
    assert any(defect["code"] == "mcp_evidence" for defect in view["defects"])


def test_file_gate_rejects_empty_and_unparseable_targets(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "empty.txt").write_text("starter content\n")
    write_valid_xlsx(app / "broken.xlsx", "starter")
    (app / "bad.json").write_text('{"ok": true}')
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    instruction = tmp_path / "instruction.md"
    instruction.write_text(
        "Update /app/empty.txt, /app/broken.xlsx and /app/bad.json.\n"
    )
    (app / "empty.txt").write_text("")
    (app / "broken.xlsx").write_bytes(b"PK\x03\x04not a workbook")
    (app / "bad.json").write_text("{not json")

    result = run_file_gate(instruction, app, tools)

    view = json.loads(result.stdout)
    assert view["pass"] is False
    status = {target["path"]: target["status"] for target in view["targets"]}
    assert status["empty.txt"] == "empty"
    assert status["broken.xlsx"] == "unparseable"
    assert status["bad.json"] == "unparseable"


def test_file_gate_formula_error_and_unknown_cache_warnings(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    report = app / "report.xlsx"
    write_valid_xlsx(report, "starter")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Deliver /app/report.xlsx.\n")

    write_formula_xlsx(report, [("A1", "1/0", "#DIV/0!")])
    confirmed = run_file_gate(instruction, app, tools)
    view = json.loads(confirmed.stdout)
    assert view["pass"] is False
    assert any(defect["code"] == "formula_error" for defect in view["defects"])
    assert "#DIV/0!" in confirmed.stdout.decode()

    write_formula_xlsx(report, [("A1", "1+1", None)])
    monkeypatch.setattr(dataplane, "_find_soffice", lambda _explicit=None: None)
    unknown = dataplane.file_gate(instruction, app, tools)
    assert unknown["pass"] is True
    assert unknown["defects"] == []
    assert any("unknown cached" in line for line in unknown["warnings"])
    assert any("soffice unavailable" in line for line in unknown["warnings"])


def test_file_gate_failed_recalc_leaves_original_intact_and_missing_soffice(
    tmp_path, monkeypatch
):
    app = tmp_path / "app"
    app.mkdir()
    report = app / "report.xlsx"
    write_valid_xlsx(report, "starter")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Deliver /app/report.xlsx.\n")
    write_formula_xlsx(report, [("A1", "1+1", "2")])
    original = report.read_bytes()
    install_fake_openpyxl(monkeypatch)
    failing = tmp_path / "soffice"
    failing.write_text("#!/bin/sh\nexit 1\n")
    failing.chmod(0o755)

    failed = dataplane.file_gate(instruction, app, tools, soffice=failing)

    assert failed["pass"] is True
    assert any("recalculation failed" in line for line in failed["warnings"])
    assert report.read_bytes() == original

    monkeypatch.setattr(dataplane, "_find_soffice", lambda _explicit=None: None)
    missing = dataplane.file_gate(instruction, app, tools)
    assert missing["pass"] is True
    assert any("soffice unavailable" in line for line in missing["warnings"])
    assert not any("unknown cached" in line for line in missing["warnings"])
    assert report.read_bytes() == original


def test_file_gate_successful_recalc_replaces_validated_copy(tmp_path, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    report = app / "report.xlsx"
    write_valid_xlsx(report, "starter")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Deliver /app/report.xlsx.\n")
    write_formula_xlsx(report, [("A1", "1+1", "2")])
    original_sha = hashlib.sha256(report.read_bytes()).hexdigest()
    install_fake_openpyxl(monkeypatch)
    soffice = tmp_path / "soffice"
    soffice.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "outdir = pathlib.Path(args[args.index('--outdir') + 1])\n"
        "src = pathlib.Path(args[-1])\n"
        "(outdir / src.name).write_bytes(b'recalculated workbook')\n"
    )
    soffice.chmod(0o755)

    result = dataplane.file_gate(instruction, app, tools, soffice=soffice)

    assert result["pass"] is True
    assert result["defects"] == []
    assert report.read_bytes() == b"recalculated workbook"
    assert hashlib.sha256(report.read_bytes()).hexdigest() != original_sha
    assert (
        result["targets"][0]["sha256"]
        == hashlib.sha256(report.read_bytes()).hexdigest()
    )


def test_file_gate_output_is_bounded_to_32kb(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "starter.txt").write_text("starter\n")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    for index in range(300):
        (app / f"{index:04d}-{'x' * 150}.txt").write_text("valid content\n")
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Complete the deliverable.\n")

    result = run_file_gate(instruction, app, tools)

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_FILE_GATE_BYTES
    view = json.loads(result.stdout)
    assert {"pass", "targets", "warnings", "defects"} <= set(view)
    assert encoded_len(view) + 1 <= dataplane.MAX_FILE_GATE_BYTES
    assert view["truncated"] is True


def test_file_gate_bare_filename_before_sentence_period_is_explicit_target(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "notes.txt").write_text("starter\n")
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    (app / "stray.txt").write_text("valid stray change\n")
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Save the result to report.xlsx.\n")

    result = run_file_gate(instruction, app, tools)

    view = json.loads(result.stdout)
    assert view["pass"] is False
    assert [target["path"] for target in view["targets"]] == ["report.xlsx"]
    assert view["targets"][0]["status"] == "missing"
    assert any(
        defect["target"] == "report.xlsx" and defect["code"] == "missing"
        for defect in view["defects"]
    )


def test_instruction_targets_or_actions_across_repeated_paths():
    text = (
        "Read data.xlsx and create report.xlsx from it. "
        "Then update data.xlsx with totals."
    )

    assert set(dataplane._instruction_targets(text)) == {"data.xlsx", "report.xlsx"}


def run_verify_coverage(instruction_file, source, tools, *extra):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "verify_coverage",
            "--instruction-file",
            str(instruction_file),
            "--source",
            str(source),
            "--tools-dir",
            str(tools),
            *extra,
        ],
        capture_output=True,
        check=False,
    )


def prepare_coverage(
    tmp_path,
    final_text,
    register=None,
    instruction_text="Deliver report.txt.\n",
    extra_files=None,
):
    app = tmp_path / "app"
    app.mkdir(parents=True)
    (app / "report.txt").write_text("starter\n")
    for rel, content in (extra_files or {}).items():
        (app / rel).write_text(content)
    if register is not None:
        (app / "register.json").write_text(json.dumps(register))
    tools = tmp_path / "tools"
    digest = run_digest(app, tools)
    assert digest.returncode == 0, digest.stderr.decode()
    (app / "report.txt").write_text(final_text)
    instruction = tmp_path / "instruction.md"
    instruction.write_text(instruction_text)
    if register is not None:
        locked = run_lock_register(app / "register.json", tools, app)
        assert locked.returncode == 0, locked.stderr.decode()
    return app, tools, instruction, json.loads(digest.stdout)


def test_verify_coverage_si_scaling_matches_kw_and_w_at_zero_tolerance(tmp_path):
    register = {
        "expected_artifact": "report.txt",
        "verify_tokens": ["R-14"],
        "verify_numbers": [{"val": 1, "unit": "kW", "rel_tol": 0}],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "a", "Report R-14: measured 1,000 W.\n", register
    )
    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is True
    assert view["status"] == "CLEAN"
    assert view["rank"] == [1, 1, 0, 1]
    assert view["defects"] == []
    assert encoded_len(view) + 1 <= dataplane.MAX_COVERAGE_BYTES

    reverse = {
        "expected_artifact": "report.txt",
        "verify_tokens": ["R-14"],
        "verify_numbers": [{"val": 1000, "unit": "W", "rel_tol": 0}],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "b", "Report R-14: measured 1 kW.\n", reverse
    )
    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is True
    assert view["rank"] == [1, 1, 0, 1]

    small = {
        "expected_artifact": "report.txt",
        "verify_numbers": [{"val": 900, "unit": "mm", "rel_tol": 0}],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "c", "Clearance is 0.9 m.\n", small
    )
    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is True
    assert view["rank"] == [1, 0, 0, 1]


def test_verify_coverage_incompatible_units_do_not_satisfy_requirement(tmp_path):
    register = {
        "expected_artifact": "report.txt",
        "verify_numbers": [{"val": 1, "unit": "kW", "rel_tol": 0}],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "a", "Measured delay: 5 s.\n", register
    )
    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is False
    assert view["status"] == "CONFIRMED_DEFECT"
    assert view["rank"] == [1, 0, 0, 0]
    defect = view["defects"][0]
    assert defect["status"] == "CONFIRMED_DEFECT"
    assert defect["bound"] == "DELIVERABLE"
    assert defect["code"] == "missing_number"

    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "b", "Delay: 5 s. Power: 2 kW.\n", register
    )
    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is False
    assert view["rank"] == [1, 0, 0, 0]
    assert view["defects"][0]["code"] == "number_mismatch"


def test_verify_coverage_boundary_tolerances_are_inclusive_and_bounded(tmp_path):
    register = {
        "expected_artifact": "report.txt",
        "verify_numbers": [{"val": 1000, "unit": "W", "rel_tol": 0.01}],
    }
    cases = {
        "high": ("Power 1010 W.\n", True),
        "low": ("Power 990 W.\n", True),
        "above": ("Power 1010.1 W.\n", False),
        "below": ("Power 989.9 W.\n", False),
        "scaled-high": ("Power 1.01 kW.\n", True),
        "scaled-above": ("Power 1.0101 kW.\n", False),
    }
    for name, (text, passes) in cases.items():
        app, tools, instruction, _ = prepare_coverage(tmp_path / name, text, register)
        result = run_verify_coverage(instruction, app, tools)
        assert result.returncode == 0, result.stderr.decode()
        view = json.loads(result.stdout)
        assert view["pass"] is passes, name
        assert view["rank"] == [1, 0, 0, int(passes)], name

    zero = {
        "expected_artifact": "report.txt",
        "verify_numbers": [
            {"val": 1000, "unit": "W", "rel_tol": 0},
            {"val": 0, "unit": "W", "rel_tol": 0},
        ],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "zero", "Power 1000 W and offset 0 W.\n", zero
    )
    result = run_verify_coverage(instruction, app, tools)
    view = json.loads(result.stdout)
    assert view["pass"] is True
    assert view["rank"] == [1, 0, 0, 2]

    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "zero-off", "Power 1000.1 W and offset 0.1 W.\n", zero
    )
    result = run_verify_coverage(instruction, app, tools)
    view = json.loads(result.stdout)
    assert view["pass"] is False
    assert view["rank"] == [1, 0, 0, 0]


def test_verify_coverage_hard_tokens_and_register_absence(tmp_path):
    register = {
        "expected_artifact": "report.txt",
        "verify_tokens": ["R-14", "door width 900 mm"],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "a", "Report R-14: door width\n900 mm.\n", register
    )
    result = run_verify_coverage(instruction, app, tools)
    view = json.loads(result.stdout)
    assert view["pass"] is True
    assert view["rank"] == [1, 2, 0, 0]

    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "b", "Report R-14 only.\n", register
    )
    result = run_verify_coverage(instruction, app, tools)
    view = json.loads(result.stdout)
    assert view["pass"] is False
    assert view["rank"] == [1, 1, 0, 0]
    defect = view["defects"][0]
    assert defect["status"] == "CONFIRMED_DEFECT"
    assert defect["bound"] == "HARD"
    assert defect["code"] == "missing_token"
    assert "door width 900 mm" in defect["message"]

    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "c", "Final content without register.\n", None
    )
    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["file_gate"]["pass"] is True
    assert view["pass"] is True
    assert view["rank"] == [1, 0, 0, 0]
    assert view["defects"] == []


def test_verify_coverage_without_register_still_checks_conflicts(tmp_path):
    app, tools, instruction, _ = prepare_coverage(
        tmp_path,
        "Draft cites conflict-000000000000 without an index entry.\n",
        None,
    )
    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["file_gate"]["pass"] is True
    assert view["pass"] is False
    assert view["rank"] == [1, 0, 0, 0]
    defect = view["defects"][0]
    assert defect["status"] == "CONFIRMED_DEFECT"
    assert defect["bound"] == "CONFLICT"
    assert defect["code"] == "missing_conflict"
    assert defect["target"] == "conflict-000000000000"


def test_verify_coverage_resolves_conflict_ids_against_digest_index(tmp_path):
    note = "RFI 14 accepted: door width 900 mm.\n"
    app, tools, instruction, digest_view = prepare_coverage(
        tmp_path,
        "Final report.\n",
        None,
        extra_files={"notes.txt": note},
    )
    indexed = next(
        item["id"] for item in digest_view["conflicts"] if item["source"] == "notes.txt"
    )
    register = {
        "expected_artifact": "report.txt",
        "conflict_ids": [indexed, "conflict-000000000000"],
    }
    (app / "register.json").write_text(json.dumps(register))
    locked = run_lock_register(app / "register.json", tools, app)
    assert locked.returncode == 0, locked.stderr.decode()

    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is False
    assert view["rank"] == [1, 0, 1, 0]
    assert len(view["defects"]) == 1
    defect = view["defects"][0]
    assert defect["bound"] == "CONFLICT"
    assert defect["code"] == "missing_conflict"
    assert defect["target"] == "conflict-000000000000"


def test_verify_coverage_orders_defects_and_prioritizes_file_validity(tmp_path):
    register = {
        "expected_artifact": "report.txt",
        "verify_tokens": ["R-14"],
        "verify_numbers": [{"val": 1, "unit": "kW", "rel_tol": 0}],
        "conflict_ids": ["conflict-000000000000"],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "all", "nothing useful\n", register
    )
    (app / "report.txt").unlink()
    result = run_verify_coverage(instruction, app, tools)
    view = json.loads(result.stdout)
    assert [item["bound"] for item in view["defects"]] == [
        "FILE_GATE",
        "HARD",
        "CONFLICT",
        "DELIVERABLE",
    ]
    assert all(item["status"] == "CONFIRMED_DEFECT" for item in view["defects"])
    assert view["rank"] == [0, 0, 0, 0]

    note = "RFI 14 accepted: door width 900 mm.\n"
    valid_register = {
        "expected_artifact": "report.txt",
        "verify_tokens": ["R-14"],
    }
    app, tools, instruction, _ = prepare_coverage(
        tmp_path / "valid", "Report R-14.\n", valid_register
    )
    first = json.loads(run_verify_coverage(instruction, app, tools).stdout)
    second = json.loads(run_verify_coverage(instruction, app, tools).stdout)
    assert first["rank"] == second["rank"] == [1, 1, 0, 0]

    conflict_register = {
        "expected_artifact": "report.txt",
        "conflict_ids": ["placeholder"],
    }
    app, tools, instruction, digest_view = prepare_coverage(
        tmp_path / "invalid",
        "Final text.\n",
        None,
        extra_files={"notes.txt": note},
    )
    indexed = next(
        item["id"] for item in digest_view["conflicts"] if item["source"] == "notes.txt"
    )
    conflict_register["conflict_ids"] = [indexed, "conflict-000000000000"]
    (app / "register.json").write_text(json.dumps(conflict_register))
    locked = run_lock_register(app / "register.json", tools, app)
    assert locked.returncode == 0, locked.stderr.decode()
    (app / "report.txt").unlink()
    broken = json.loads(run_verify_coverage(instruction, app, tools).stdout)
    assert broken["rank"] == [0, 0, 1, 0]
    assert first["rank"] > broken["rank"]


def test_verify_coverage_reads_tokens_and_numbers_from_docx(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    report = app / "report.docx"
    write_docx(report, ["starter"])
    tools = tmp_path / "tools"
    assert run_digest(app, tools).returncode == 0
    write_docx(report, ["R-14", "Power 1,000 W"])
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Deliver report.docx.\n")
    register = {
        "expected_artifact": "report.docx",
        "verify_tokens": ["R-14"],
        "verify_numbers": [{"val": 1, "unit": "kW", "rel_tol": 0}],
    }
    source = app / "register.json"
    source.write_text(json.dumps(register))
    locked = run_lock_register(source, tools, app)
    assert locked.returncode == 0, locked.stderr.decode()

    result = run_verify_coverage(instruction, app, tools)
    assert result.returncode == 0, result.stderr.decode()
    view = json.loads(result.stdout)
    assert view["pass"] is True
    assert view["rank"] == [1, 1, 0, 1]


def test_verify_coverage_output_is_bounded_to_32kb(tmp_path):
    register = {
        "expected_artifact": "report.txt",
        "verify_tokens": [f"token-{index:04d}-" + "x" * 80 for index in range(400)],
        "verify_numbers": [
            {"val": index + 0.5, "unit": "kW", "rel_tol": 0.01} for index in range(400)
        ],
        "conflict_ids": [f"conflict-{index:012x}" for index in range(100)],
    }
    app, tools, instruction, _ = prepare_coverage(tmp_path, "tiny final\n", register)
    result = run_verify_coverage(instruction, app, tools)

    assert result.returncode == 0, result.stderr.decode()
    assert len(result.stdout) <= dataplane.MAX_COVERAGE_BYTES
    view = json.loads(result.stdout)
    assert {"pass", "rank", "file_gate", "defects", "warnings"} <= set(view)
    assert view["truncated"] is True
    assert encoded_len(view) + 1 <= dataplane.MAX_COVERAGE_BYTES


def test_verify_coverage_missing_instruction_file_exits_2(tmp_path):
    result = run_verify_coverage(tmp_path / "missing.md", tmp_path, tmp_path / "tools")
    assert result.returncode == 2
    assert b"Traceback" not in result.stderr
