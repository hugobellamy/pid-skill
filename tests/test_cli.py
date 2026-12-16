"""Tests for the `pid` CLI."""

import json
import shutil
from pathlib import Path

from pidskill import cli
from pidskill.cli import cap_output, main

DEMO = str(Path(__file__).parent / "fixtures" / "demo_plant")


def test_cli_info(capsys):
    assert main(["info", DEMO]) == 0
    out = capsys.readouterr().out
    assert "Two-Sheet Demo Plant" in out
    assert "Layers: 1 DEXPI, 2 plant.pid.json" in out
    assert "T-101" in out and "PSV-101" in out


def test_cli_list(capsys):
    assert main(["list", DEMO]) == 0
    out = capsys.readouterr().out
    assert "equipment" in out and "relief" in out

    assert main(["list", DEMO, "valve", "--sheet", "PID-002"]) == 0
    out = capsys.readouterr().out
    assert "V-201" in out and "V-202" in out and "V-101" not in out


def test_cli_output_cap_and_full(capsys, monkeypatch):
    monkeypatch.setattr(cli, "cap_output", lambda text: cap_output(text, limit=80))
    assert main(["info", DEMO]) == 0
    assert "truncated" in capsys.readouterr().out

    assert main(["info", DEMO, "--full"]) == 0
    assert "truncated" not in capsys.readouterr().out


def test_cli_errors_exit_nonzero(capsys):
    assert main(["info", "/nonexistent/path.xml"]) == 2
    assert "error:" in capsys.readouterr().err

    assert main(["list", DEMO, "valve", "--sheet", "S9"]) == 2
    assert capsys.readouterr().err.startswith("error: Unknown sheet 'S9'")


def test_cli_about(capsys):
    assert main(["about", DEMO, "T-101", "FV-101"]) == 0
    out = capsys.readouterr().out
    assert "=== [S1] T-101 (Tank) [id=S1:T101] ===" in out
    assert "=== [S1] FV-101 (Globe Valve) [id=S1:FV101] ===" in out
    assert "  interlocks: I-101 (Low-Low Level Trip)" in out

    assert main(["about", DEMO, "P-101", "--reach"]) == 0
    assert "  reaches:" in capsys.readouterr().out


def test_cli_about_brief(capsys):
    assert main(["about", DEMO, "T-101", "XX-999", "--brief"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "T-101: drawn, tank; S1 (PID-001)",
        "XX-999: NOT ON THE DRAWINGS",
    ]


def test_cli_read_text_trips(capsys):
    assert main(["read", DEMO, "--sheet", "PID-002"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("## S2 [PID-002] — Feed Cooling rev A") and "T-101" not in out

    assert main(["text", DEMO, "--find", "flooded"]) == 0
    assert capsys.readouterr().out.startswith("[S1/note] Note 1: Pump P-101 requires flooded suction")

    assert main(["trips", DEMO]) == 0
    out = capsys.readouterr().out
    assert "  LICSA-101 (loop=101, SIL 2, CentralLocation)" in out and "  I-101: Low-Low Level Trip" in out

    assert main(["text", DEMO, "--sheet", "S9"]) == 2
    assert capsys.readouterr().err.startswith("error: Unknown sheet 'S9'")


def test_cli_validate(capsys):
    assert main(["validate", DEMO]) == 0
    assert capsys.readouterr().out.startswith("OK: Two-Sheet Demo Plant")


def test_cli_path_and_line(capsys):
    assert main(["path", DEMO, "P-101", "E-201"]) == 0
    out = capsys.readouterr().out
    assert "Routes from P-101 to E-201 (1;" in out and "FV-101 (globe valve, FC)" in out

    assert main(["line", DEMO, "L-102", "L-201"]) == 0
    out = capsys.readouterr().out
    assert "=== line L-102 ===" in out and "=== line L-201 ===" in out

    assert main(["path", DEMO, "P-101", "NOPE-999"]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_sources(capsys):
    assert main(["sources", DEMO, "E-201", "P-101"]) == 0
    out = capsys.readouterr().out
    assert "=== items that can send fluid into E-201 through piping (2) ===" in out
    assert "=== items that can send fluid into P-101 through piping (1) ===" in out
    assert "CW-SUPPLY" in out and "CW-RETURN" not in out

    assert main(["sources", DEMO, "E-201", "--no-through"]) == 0
    out = capsys.readouterr().out
    assert "P-101 (centrifugal pump) [S1]: open route" in out and "T-101" not in out


def test_cli_downstream(capsys):
    assert main(["downstream", DEMO, "P-101"]) == 0
    out = capsys.readouterr().out
    assert "=== downstream of P-101" in out and "reaches: E-201 (tubular heat exchanger)" in out

    assert main(["downstream", DEMO, "CW-SUPPLY", "--any-position"]) == 0
    out = capsys.readouterr().out
    assert "=== equipment reached downstream of CW-SUPPLY (1)" in out
    assert "E-201 (tubular heat exchanger) [S2]: a route with NO check valve" in out


def test_cli_isolate(capsys):
    assert main(["isolate", DEMO, "P-101"]) == 0
    out = capsys.readouterr().out
    assert "V-101 (gate valve, NO)" in out and "V-201 (ball valve, NO)" in out

    assert main(["isolate", DEMO, "P-101", "--close", "V-101"]) == 0
    assert "V-201" in capsys.readouterr().out.split("Leak paths")[1]

    assert main(["isolate", DEMO, "P-101", "--blinds"]) == 0
    assert "NO BLIND" in capsys.readouterr().out

    assert main(["isolate", DEMO, "P-101", "--close", "V-2O1"]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_fail(capsys):
    assert main(["fail", DEMO]) == 0
    out = capsys.readouterr().out
    assert "FV-101 -> closed" in out and "[relieved] P-101, T-101" in out


def test_cli_relief(capsys):
    assert main(["relief", DEMO]) == 0
    out = capsys.readouterr().out
    assert "PSV-101 (spring loaded globe safety valve) set 9.5 barg" in out and "T-101" in out

    assert main(["relief", DEMO, "P-101"]) == 0
    assert "No relief devices found for P-101." in capsys.readouterr().out


def test_cli_window(capsys, tmp_path):
    assert main(["window", DEMO]) == 0
    assert "relief 9.5 (PSV-101) <= design 10" in capsys.readouterr().out
    eq = tmp_path / "equipment.csv"
    eq.write_text("tag,operating_pressure,design_pressure\nT-101,2,9\n")
    assert main(["window", DEMO, "--lists", str(eq)]) == 0
    assert "OUT OF ORDER: relief PSV-101 9.5 > design 9" in capsys.readouterr().out


def test_cli_compare(capsys, tmp_path):
    lst = tmp_path / "equipment.csv"
    lst.write_text("tag,sheet\nT-101,1\nP-110,1\nE-201,1\nK-999,2\n")
    assert main(["compare", DEMO, str(lst)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Compared equipment.csv (4 rows, key 'tag') with the drawings: 2 matched.")
    assert "P-110 (sheet 1): not drawn; the drawing has P-101 on S1 (PID-001)" in out
    assert "E-201: sheet: list 1, drawn on S2 (PID-002)" in out
    assert main(["compare", DEMO, str(lst), "--key", "Tag No"]) == 2
    assert "has no column 'Tag No'" in capsys.readouterr().err


def test_cli_diff(capsys, tmp_path):
    new = tmp_path / "new"
    shutil.copytree(DEMO, new)
    (new / "sheet2.xml").write_text((new / "sheet2.xml").read_text().replace(">V-201<", ">V-299<"))
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "sop.md").write_text("Open V-201 slowly.\n")
    assert main(["diff", DEMO, str(new), "--docs", str(docs)]) == 0
    out = capsys.readouterr().out
    assert "Items added, removed or changed (2): V-201, V-299" in out
    assert "V-201 (removed or changed) is named in: sop.md" in out
    assert main(["diff", DEMO, str(new), "--sheet", "S9"]) == 2
    assert "Unknown sheet" in capsys.readouterr().err


def test_cli_doc(capsys, tmp_path):
    """An issue: plant/ beside documents/ holding a long JSON, a long CSV and a short note."""
    shutil.copytree(DEMO, tmp_path / "plant")
    docs = tmp_path / "documents"
    docs.mkdir()
    basis = {
        "project": {"name": "Demo", "revision": "B"},
        "equipment": [{"tag": f"T-{i}", "design_pressure": i, "service": "water tank"} for i in range(150)],
    }
    (docs / "design-basis.json").write_text(json.dumps(basis, indent=1))
    (docs / "equipment-list.csv").write_text(
        "tag,design_pressure\n" + "".join(f"T-{i},{i} barg\n" for i in range(400))
    )
    (docs / "note.md").write_text("# Note\nV101 stays open; FV101 fails closed.\n")
    issue = str(tmp_path)

    assert main(["doc", issue, "design-basis.json"]) == 0  # found in documents/ by name; long: an index
    out = capsys.readouterr().out
    assert "design-basis.json:" in out and "151 records; index (not the records):" in out
    assert "  equipment: 150 items (tag, design_pressure, service)" in out
    assert "    project.name: Demo" in out
    assert "Use --find WORD [WORD ...] to search records, or --full to print all." in out
    assert "T-42" not in out and len(out) < 1000

    assert main(["doc", issue, "design-basis.json", "--find", "T-42"]) == 0
    out = capsys.readouterr().out
    assert "1 records containing T-42" in out and "tag=T-42; design_pressure=42" in out

    assert main(["doc", issue, "design-basis.json", "--full"]) == 0
    out = capsys.readouterr().out
    assert "151 records (object ids" in out and "tag=T-149" in out and "index" not in out

    assert main(["doc", issue, str(docs / "equipment-list.csv")]) == 0
    out = capsys.readouterr().out
    assert "  columns: tag, design_pressure" in out and "  rows: 400; first 5:" in out
    assert "    T-4,4 barg" in out and "T-5," not in out

    assert main(["doc", str(tmp_path / "plant"), "note.md"]) == 0  # short: whole, object ids as tags
    assert "V-101 stays open; FV-101 fails closed." in capsys.readouterr().out

    assert main(["info", issue]) == 0
    assert "  Query with pid doc PATH FILE --find WORD (not cat)" in capsys.readouterr().out.splitlines()

    assert main(["doc", issue, "missing.csv"]) == 2
    assert "No document missing.csv (looked in" in capsys.readouterr().err


def test_cli_view(capsys, tmp_path):
    assert main(["view", DEMO, "isolate", "P-101"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("---\ntitle: ") and "flowchart LR" in out and "class " in out
    for ext in ("svg", "html", "mmd"):
        target = tmp_path / f"v.{ext}"
        assert main(["view", DEMO, "path", "P-101", "E-201", "-o", str(target)]) == 0
        assert capsys.readouterr().out.strip() == str(target)
        assert target.stat().st_size > 500
    assert main(["view", DEMO, "-o", str(tmp_path / "o.svg"), "--sheet", "S1", "--mode", "schematic"]) == 0
    capsys.readouterr()
    assert main(["view", DEMO, "path", "P-101"]) == 2
    assert "exactly two" in capsys.readouterr().err
    assert main(["view", DEMO, "-o", str(tmp_path / "x.png")]) == 2
    assert "Unsupported view extension" in capsys.readouterr().err


def test_cli_view_mermaid_is_never_cut(capsys, monkeypatch):
    monkeypatch.setattr(cli, "cap_output", lambda text: text[:40])
    assert main(["info", DEMO]) == 0
    assert len(capsys.readouterr().out) == 40
    assert main(["view", DEMO]) == 0
    out = capsys.readouterr().out
    assert out.startswith("---\ntitle: ") and len(out) > 40 and "flowchart LR" in out
