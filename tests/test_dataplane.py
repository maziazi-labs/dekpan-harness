"""Fixtures for the standalone PLE dataplane digest helper."""

import base64
import hashlib
import json
import shlex
import subprocess
import sys
import time
import types
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import scripts.ple_dataplane as dataplane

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
