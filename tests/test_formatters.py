"""Tests for the plain-text formatters: `format_info` and `format_list`."""

import shutil
from pathlib import Path

import pytest

from pidskill.formatters import _merge_suffixes, format_info, format_list
from pidskill.plant import load_plant
from pidskill.topology import PlantTopology

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def topo():
    return PlantTopology(load_plant(DEMO))


def test_info_two_sheet_plant_with_overlay(topo):
    out = format_info(topo)
    lines = out.splitlines()
    assert lines[:2] == ["Plant: Two-Sheet Demo Plant", "Layers: 1 DEXPI, 2 plant.pid.json"]
    assert "Sheets (2):" in lines
    assert "  S1 [PID-001] — Feed Storage and Pumping rev A" in lines
    assert "  S2 [PID-002] — Feed Cooling rev A" in lines
    assert "Counts: 3 equipment, 6 valves (1 relief), 2 instruments (2 loops)" in out
    assert "Fluids: CW, WATER" in lines
    assert "Piping classes: CS-150, CW-150" in lines
    assert "  [S1] T-101 (Tank) — Feed Surge Tank" in lines
    assert "  [S2] E-201 (Tubular Heat Exchanger) — Feed Cooler" in lines
    assert "  S1: PSV-101 9.5" in lines
    assert "Off-page links: 1 stitched, 3 external boundary" in lines
    assert "Interlocks (1): I-101" in lines
    assert "Plant areas (1): Z-1: Tank Bund (1 items)" in lines
    assert "Documents" not in out
    assert "openskill:id" not in out and "scan" not in out


def test_info_single_sheet_without_overlay():
    out = format_info(PlantTopology(load_plant(DEMO / "sheet1.xml")))
    lines = out.splitlines()
    assert lines[1] == "Layers: 1 DEXPI"
    assert "Sheets (1):" in lines
    assert "  T-101 (Tank) — Feed Surge Tank" in lines  # no sheet prefix on a one-sheet plant
    assert "E-201" not in out
    assert "Off-page links: 0 stitched, 1 external boundary" in lines
    assert "Interlocks" not in out
    assert "Plant areas (1): Z-1: Tank Bund (1 items)" in lines


def test_info_lists_documents_beside_the_plant(tmp_path):
    shutil.copytree(DEMO, tmp_path / "plant")
    docs = tmp_path / "documents"
    (docs / "specs").mkdir(parents=True)
    (docs / "datasheet.txt").write_text("x" * 3000)
    (docs / "specs" / "pump.txt").write_text("pump")
    (docs / ".hidden").write_text("skip")
    out = format_info(PlantTopology(load_plant(tmp_path / "plant")))
    assert "Documents (2): datasheet.txt (3 KB), specs/pump.txt (1 KB)" in out.splitlines()


def test_merge_suffixes():
    devs = [("PSV-113A", "10"), ("PSV-113B", "10"), ("PSV-114A", "12"), ("PSV-114B", "8"), ("RD-1", "")]
    assert _merge_suffixes(devs) == ["PSV-113A/B 10", "PSV-114A 12", "PSV-114B 8", "RD-1"]


def test_list_roles(topo):
    lines = format_list(topo, None).splitlines()
    assert lines[0].startswith("Roles")
    counts = dict(line.split() for line in lines[1:])
    assert counts["equipment"] == "3" and counts["valve"] == "6" and counts["off_page"] == "5"
    assert counts["control_valve"] == "1" and counts["relief"] == "1"


def test_list_roles_on_one_sheet_by_drawing_number(topo):
    counts = dict(line.split() for line in format_list(topo, None, sheet_id="PID-002").splitlines()[1:])
    assert counts["equipment"] == "1" and counts["valve"] == "2" and counts["off_page"] == "4"
    assert "mover" not in counts


def test_list_valves_with_states(topo):
    lines = format_list(topo, "valve").splitlines()
    assert lines[0].startswith("valve (6;")
    assert "  V-101 [S1] gate valve: NO" in lines
    assert "  CV-101 [S1] swing check valve" in lines
    assert "  FV-101 [S1] globe valve: FC" in lines
    assert "  PSV-101 [S1] spring loaded globe safety valve: set=9.5 barg" in lines
    assert "  V-202 [S2] ball valve: NO, CSO" in lines


def test_list_control_valves_and_sheet_filter(topo):
    assert format_list(topo, "control_valve").splitlines()[1:] == ["  FV-101 [S1] globe valve: FC"]
    assert format_list(topo, "valve", sheet_id="PID-002").splitlines()[1:] == [
        "  V-201 [S2] ball valve: NO",
        "  V-202 [S2] ball valve: NO, CSO",
    ]
    assert format_list(topo, "nothing") == "No items matching 'nothing'."


def test_list_off_page_connectors(topo):
    lines = format_list(topo, "off_page").splitlines()
    assert "  OPC-1 [S1:OPC1_OUT] [S1] flow out pipe off page connector: continues on S2 (PID-002)" in lines
    assert "  OPC-1 [S2:OPC1_IN] [S2] flow in pipe off page connector: continues on S1 (PID-001)" in lines
    assert "  TO-PRODUCT [S2] flow out pipe off page connector: no continuation (boundary)" in lines
    assert "Off-page links: 1 stitched, 3 external boundary" in lines
    assert lines[-1] == "Off-page references naming a sheet other than the continuation's: 0"
