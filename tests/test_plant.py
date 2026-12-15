"""Tests for loading single- and multi-sheet DEXPI plants and looking up their items."""

import shutil
from pathlib import Path

import pytest
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import AmbiguousReferenceError, PlantLookupError, load_plant

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def plant():
    return load_plant(DEMO)


def test_single_sheet_reads_dexpi_metadata():
    single = load_plant(DEMO / "sheet1.xml")
    assert not single.multi_sheet
    assert single.overlay is None
    sheet = single.sheets[0]
    assert sheet.id == "S1"
    assert sheet.drawing_number == "PID-001"
    assert sheet.title == "Feed Storage and Pumping"
    assert sheet.revision == "A"
    assert sheet.sheet_number == "1"
    assert single.name == "Two-Sheet Demo Plant"

    area = single.resolve_one("Z1")
    assert isinstance(area.obj, pc.PlantArea)
    assert area.obj.plantAreaIdentificationCode == "Z-1"
    assert area.key == "Z1"
    notes = {n.id for n in sheet.plant_model.notes}
    assert notes == {"N1", "N2"}


def test_multi_sheet_with_overlay(plant):
    assert plant.multi_sheet
    assert plant.overlay_path == DEMO / "plant.pid.json"
    assert [s.id for s in plant.sheets] == ["S1", "S2"]
    assert [s.drawing_number for s in plant.sheets] == ["PID-001", "PID-002"]
    assert plant.sheet("pid-002") is plant.sheets[1]

    v202 = plant.resolve_one("V-202")
    override = plant.override_for(v202)
    assert override is not None
    assert override.normal_position == "open"
    assert override.locked_state == "car_seal_open"
    assert plant.override_for(plant.resolve_one("T-101")) is None

    spec = plant.piping_spec_for("cs-150")
    assert spec is not None and spec.material == "SA-106 Gr B"
    assert plant.piping_spec_for("XX-999") is None

    assert [il.id for il in plant.overlay.interlocks] == ["I-101"]
    assert plant.resolve_key_one(plant.overlay.interlocks[0].actions[0].target).qualified_key == "S1:FV101"


def test_folder_without_overlay_orders_sheets_by_sheet_number(tmp_path):
    shutil.copyfile(DEMO / "sheet1.xml", tmp_path / "b.xml")
    shutil.copyfile(DEMO / "sheet2.xml", tmp_path / "a.xml")
    plant = load_plant(tmp_path)
    assert plant.overlay is None
    assert [(s.id, s.path.name) for s in plant.sheets] == [("S1", "b.xml"), ("S2", "a.xml")]


@pytest.mark.parametrize("query", ["T-101", "t-101", "S1:T-101", "s1:T-101", "PID-001:T-101", "S1:T101"])
def test_resolve_tag_and_qualified_forms(plant, query):
    ref = plant.resolve_one(query)
    assert ref.qualified_key == "S1:T101"
    assert ref.key == "S1:T101"
    assert ref.tag == "T-101"
    assert ref.dexpi_type == "Tank"


def test_resolve_bare_dexpi_id(plant):
    ref = plant.resolve_one("P101")
    assert ref.qualified_key == "S1:P101"
    assert ref.tag == "P-101"


def test_resolve_errors(plant):
    with pytest.raises(PlantLookupError, match="DOES-NOT-EXIST"):
        plant.resolve_one("DOES-NOT-EXIST")
    assert plant.resolve("S9:T-101") == []
    assert plant.resolve_key_one("NOPE") is None
    with pytest.raises(KeyError):
        plant.sheet("S9")


def test_ambiguous_reference_lists_matches(plant):
    with pytest.raises(AmbiguousReferenceError) as err:
        plant.resolve_one("OPC-1")
    assert {m.qualified_key for m in err.value.matches} == {"S1:OPC1_OUT", "S2:OPC1_IN"}
    assert isinstance(err.value, PlantLookupError)


def test_malformed_sheet_names_the_file(tmp_path):
    shutil.copyfile(DEMO / "sheet1.xml", tmp_path / "sheet1.xml")
    (tmp_path / "sheet2.xml").write_text("<PlantModel><Equipment", encoding="utf-8")
    with pytest.raises(ValueError, match=r"^sheet2\.xml: not a readable DEXPI file \("):
        load_plant(tmp_path)


def test_off_page_connectors_stitched_across_sheets(plant):
    assert len(plant.off_page_links) == 1
    link = plant.off_page_links[0]
    assert (link.source.qualified_key, link.target.qualified_key) == ("S1:OPC1_OUT", "S2:OPC1_IN")
    assert (link.kind, link.direction, link.origin) == ("pipe", "forward", "dexpi-ref")

    external = {u.ref.qualified_key: u.reason for u in plant.unmatched_off_page}
    assert external == {"S2:OPC_PROD": "external", "S2:OPC_CW_IN": "external", "S2:OPC_CW_OUT": "external"}

    out, inlet = plant.resolve_one("S1:OPC-1"), plant.resolve_one("S2:OPC-1")
    assert [r.qualified_key for r in plant.partners(out)] == ["S2:OPC1_IN"]
    assert [r.qualified_key for r in plant.partners(inlet)] == ["S1:OPC1_OUT"]
    assert plant.partners(plant.resolve_one("T-101")) == []


def test_folder_above_the_plant_folder_loads_it(tmp_path):
    shutil.copytree(DEMO, tmp_path / "issue" / "plant")
    (tmp_path / "issue" / "documents").mkdir()
    plant = load_plant(tmp_path / "issue")
    assert plant.root == tmp_path / "issue" / "plant"
    assert [s.id for s in plant.sheets] == ["S1", "S2"]
    assert len(plant.off_page_links) == 1
