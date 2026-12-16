"""pid compare: a plant list's tags reconciled with the drawings of the demo plant (T-101, P-101 on S1 /
PID-001; E-201 on S2 / PID-002)."""

import json
import shutil
from pathlib import Path

import pytest

from pidskill.compare import _dl1, col_unit, compare, format_compare, format_document, tag_diff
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


# --- pid diff / pid doc ------------------------------------------------------------------------------------


@pytest.fixture
def revised(tmp_path) -> Path:
    """The demo plant re-issued: V-201 retagged V-299, PSV-101 set 9.5 -> 10.5, V-101 normally closed."""
    new = tmp_path / "new"
    shutil.copytree(DEMO, new)
    s2 = new / "sheet2.xml"
    s2.write_text(s2.read_text().replace(">V-201<", ">V-299<"))
    s1 = new / "sheet1.xml"
    s1.write_text(s1.read_text().replace("<Double>9.5</Double>", "<Double>10.5</Double>", 1))
    ov = new / "plant.pid.json"
    ov.write_text(
        ov.read_text().replace(
            '"S1:V101": {"normal_position": "open"}', '"S1:V101": {"normal_position": "closed"}'
        )
    )
    return new


def test_tag_diff(topo, revised):
    out = tag_diff(topo, PlantTopology(load_plant(revised)))
    lines = out.splitlines()
    # one line up top counts every item touched, so 'Changed (n)' is never read as all there is
    assert lines[1] == (
        "Items added, removed or changed (4): PSV-101, V-101, V-201, V-299 (1 added, 1 removed, 2 changed in "
        "kind, position, pressure or lines)"
    )
    assert "Removed (in old only) (1): V-201 (BallValve) [S2]" in lines
    assert "Added (in new only) (1): V-299 (BallValve) [S2]" in lines
    assert "Changed, in both issues (2):" in lines
    assert "  PSV-101: set pressure: 9.5 barg -> 10.5 barg" in lines
    assert "  V-101: position: NO -> NC" in lines
    same = tag_diff(topo, topo)
    assert (
        "Items added, removed or changed (0): none" in same and "Changed, in both issues (0):\n  none" in same
    )
    assert "V-201" not in tag_diff(topo, PlantTopology(load_plant(revised)), sheets=["S1"])


def test_tag_diff_documents(topo, revised, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "valve-list.csv").write_text("tag\nV-101\nV-201\nV-202\nFV-101\n")
    (docs / "sop.md").write_text("Open V-201 slowly. Check PSV-101.\n")
    out = tag_diff(topo, PlantTopology(load_plant(revised)), docs=docs)
    assert "Documents to revise (under " in out
    assert "  V-201 (removed or changed) is named in: sop.md, valve-list.csv" in out
    assert "  PSV-101 (removed or changed) is named in: sop.md" in out
    assert (
        "  V-299 (added, BallValve): documents that list items of this kind (share of the other 1): " in out
    )
    assert "valve-list.csv (100%)" in out


def test_document_names_object_ids(topo, tmp_path):
    doc = {"effects": [{"id": "e1", "target": "V101", "action": "close"}, {"id": "e2", "target": "S1:P101"}]}
    p = _write(tmp_path, "ce.json", json.dumps(doc))
    out = format_document(topo.plant, p, ["close"])
    assert out.splitlines() == [
        "ce.json: 1 records containing close (object ids replaced by tags)",
        "[effects] id=e1; target=V-101; action=close",
    ]
    assert "target=P-101" in format_document(topo.plant, p)
