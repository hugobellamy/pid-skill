"""Tests for the optional `plant.pid.json` overlay loader and validator."""

from pathlib import Path

import pytest

from pidskill.overlay import load_overlay, overlay_keys, validate_overlay_file

FIXTURE = Path(__file__).parent / "fixtures" / "demo_plant" / "plant.pid.json"


def test_load_fixture_overlay():
    ov = load_overlay(FIXTURE)
    assert [s.id for s in ov.sheets] == ["S1", "S2"]
    assert ov.piping_specs["CS-150"].material == "SA-106 Gr B"
    assert ov.piping_specs["CS-150"].design_pressure.format() == "19.6 barg"
    assert ov.overrides["S2:V202"].locked_state == "car_seal_open"
    assert ov.overrides["S1:SEG101"].operating_pressure.format() == "1.2 barg"
    assert len(ov.interlocks) == 1
    assert ov.interlocks[0].sil == "SIL 2"
    keys = {k for _, k in overlay_keys(ov)}
    assert {"S1:V101", "S2:V202", "S1:PIF101", "S1:FV101"} <= keys


def test_validate_overlay_valid():
    assert validate_overlay_file(FIXTURE) == []


def test_validate_overlay_rejects_unknown_field(tmp_path: Path):
    bad = tmp_path / "plant.pid.json"
    bad.write_text('{"format": "pid-overlay@1", "bogus_key": 123}', encoding="utf-8")
    errors = validate_overlay_file(bad)
    assert any("bogus_key" in e for e in errors)


def test_overlay_rejects_bad_enum_values(tmp_path: Path):
    bad = tmp_path / "plant.pid.json"
    bad.write_text(
        '{"relations": [{"kind": "touches", "from": "A", "to": "B"}],'
        ' "interlocks": [{"id": "I", "reset": "sometimes"}]}',
        encoding="utf-8",
    )
    errors = validate_overlay_file(bad)
    assert any("relations" in e for e in errors) and any("reset" in e for e in errors)


def test_overlay_rejects_duplicate_sheet_ids(tmp_path: Path):
    bad = tmp_path / "plant.pid.json"
    sheets = '[{"id": "S1", "dexpi": "a.xml"}, {"id": "S1", "dexpi": "b.xml"}]'
    bad.write_text(f'{{"format": "pid-overlay@1", "sheets": {sheets}}}', encoding="utf-8")
    assert any("duplicate sheet ids: S1" in e for e in validate_overlay_file(bad))
    with pytest.raises(ValueError, match="duplicate sheet ids: S1"):
        load_overlay(bad)
