"""Tests for the `pid` CLI."""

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
