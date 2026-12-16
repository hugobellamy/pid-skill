"""pid compare: a plant list's tags reconciled with the drawings of the demo plant (T-101, P-101 on S1 /
PID-001; E-201 on S2 / PID-002)."""

import json
from pathlib import Path

import pytest

from pidskill.compare import _dl1, col_unit, compare, format_compare
from pidskill.plant import load_plant
from pidskill.topology import PlantTopology

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def topo() -> PlantTopology:
    return PlantTopology(load_plant(DEMO))


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def test_equipment_list(topo, tmp_path):
    lst = _write(tmp_path, "equipment.csv", "tag,sheet\nT-101,1\nP-110,1\nE-201,1\nK-999,2\n")
    res = compare(topo.plant, topo, lst)
    assert res.matched == 2 and res.key_col == "tag"
    assert res.near == [
        "P-110 (sheet 1): not drawn; the drawing has P-101 on S1 (PID-001), which the list does not have "
        "(listed under another tag?)"
    ]
    assert res.listed_not_drawn == ["K-999 (sheet 2)"]
    assert res.diffs == ["E-201: sheet: list 1, drawn on S2 (PID-002)"]
    assert res.drawn_not_listed == []
    out = format_compare(res)
    assert "Listed under another tag (near-miss) (1):" in out and "Note: columns compared: sheet=sheet" in out


def test_drawn_not_listed_and_sheet_scope(topo, tmp_path):
    lst = _write(tmp_path, "equipment.csv", "tag\nT-101\nP-101\n")
    res = compare(topo.plant, topo, lst)
    assert res.drawn_not_listed == ["E-201 [S2 (PID-002)] (TubularHeatExchanger)"]
    one = _write(tmp_path, "s1.csv", "tag\nT-101\n")
    assert compare(topo.plant, topo, one, sheets=["S1"]).drawn_not_listed == [
        "P-101 [S1 (PID-001)] (CentrifugalPump)"
    ]
    # a sheet column naming one sheet scopes the drawn-not-listed search to it
    res = compare(topo.plant, topo, _write(tmp_path, "s1b.csv", "tag,sheet\nT-101,PID-001\nP-101,1\n"))
    assert res.drawn_not_listed == [] and any("the list names sheets S1 (PID-001)" in n for n in res.notes)
    out = format_compare(compare(topo.plant, topo, _write(tmp_path, "ok.csv", "tag\nT-101\nP-101\nE-201\n")))
    assert out.endswith("No differences found in the columns compared.")


def test_json_list(topo, tmp_path):
    doc = {"equipment": [{"tag": "T-101"}, {"tag": "X-1", "service": {"value": 5, "unit": "m3/h"}}]}
    res = compare(topo.plant, topo, _write(tmp_path, "basis.json", json.dumps(doc)))
    assert res.matched == 1 and res.listed_not_drawn == ["X-1 [equipment]"]
    assert res.drawn_not_listed == []  # a JSON document names some items, never all


def test_key_column_by_its_heading(topo, tmp_path):
    lst = _write(tmp_path, "equipment.csv", "Item Name,Tag No,Sheet\nTank,T-101,1\nPump,K-999,1\n")
    for key in ("Tag No", None):  # --key as the heading reads; unset, the column named like a tag
        res = compare(topo.plant, topo, lst, key=key)
        assert res.key_col == "tag_no" and res.listed_not_drawn == ["K-999 (sheet 1)"]
    with pytest.raises(ValueError, match="no column 'Tag Number'; its columns: item_name, sheet, tag_no"):
        compare(topo.plant, topo, lst, key="Tag Number")


def test_list_encodings(topo, tmp_path):
    win = tmp_path / "equipment.csv"
    win.write_bytes("tag,description\nT-101,Tank 20°C\n".encode("cp1252"))  # Excel's plain CSV
    assert compare(topo.plant, topo, win).n_rows == 1
    xlsx = tmp_path / "equipment.xlsx"
    xlsx.write_bytes(b"PK\x03\x04\x14\x00\x06\x00\x08\x00\x00\x00!\x00\x81\x8d")
    with pytest.raises(ValueError, match="lists must be UTF-8 CSV or JSON"):
        compare(topo.plant, topo, xlsx)


def test_col_unit():
    assert col_unit("set_kpag") == "kpag" and col_unit("set_barg_stamped") == "barg"
    assert col_unit("set_pressure") == "barg" and col_unit(None) == "barg"


def test_dl1_one_character_edits():
    assert _dl1("P-101", "P-1001") and _dl1("P-1001", "P-101") and _dl1("P-101", "P-11")
    assert _dl1("P-101", "p-102") and _dl1("P-101", "P-110")
    assert not _dl1("P-101", "P-101") and not _dl1("P-101", "P-10011") and not _dl1("P-101", "P-123")


def test_near_miss_claims_a_drawn_tag_once(topo, tmp_path):
    lst = _write(tmp_path, "eq.csv", "Tag\nP-101\nE-201\nT-1011\nT-1012\n")
    res = compare(topo.plant, topo, lst)
    assert len(res.near) == 1 and res.near[0].startswith("T-1011: not drawn; the drawing has T-101")
    assert res.listed_not_drawn == ["T-1012"]
