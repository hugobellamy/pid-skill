"""Tests for the plain-text formatters: info, list, about, brief, read, text, trips and validate."""

import shutil
from pathlib import Path

import pytest

from pidskill import formatters
from pidskill.formatters import (
    _merge_suffixes,
    format_about,
    format_brief,
    format_info,
    format_list,
    format_read,
    format_text,
    format_trips,
    format_validate,
)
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


def test_about_tank(topo):
    lines = format_about(topo, ["T-101"]).splitlines()
    assert lines[0] == "=== [S1] T-101 (Tank) [id=S1:T101] ==="
    assert "  roles: equipment, vessel" in lines
    assert "  description: Feed Surge Tank" in lines
    assert "  attributes: nominalCapacityVolume=25 m³" in lines
    assert "  chamber Shell: Processing, Pdes=-0.1 barg..10 barg, Tdes=-10 °C..120 °C, mat=1.4404" in lines
    assert "    .N1 downstream (flow out of it): V-101 (gate valve, NO)" in lines
    assert "    .N1(Shell) -> [S1] P-101 (Centrifugal Pump).N1 via S1:V-101 [L-101]" in lines
    assert "  instruments: [S1] LICSA-101 (Process Instrumentation Function)" in lines
    assert "  plant area: Z-1: Tank Bund" in lines
    assert "    - Note 1: Pump P-101 requires flooded suction from T-101." in lines
    assert not any(line.lstrip().startswith(("evidence", "zones", "openskill")) for line in lines)


def test_about_pump_lines_per_nozzle_and_cross_sheet_reach(topo):
    out = format_about(topo, ["P-101"])
    assert "  attributes: designPressureHead=45 m, designVolumeFlowRate=12 m³/h" in out
    assert "  lines: .N1 L-101 DN 50 CS-150 fluid=WATER Pop=1.2 barg Pdes=19.6 barg; .N2 L-102" in out
    assert "    .N1 upstream (flow into it): V-101 (gate valve, NO)" in out
    assert "    .N2 downstream (flow out of it): CV-101 (swing check valve)" in out
    assert (
        "    .N2 -> [S2] E-201 (Tubular Heat Exchanger).N1(Shell) via S1:CV-101, S1:FV-101, S2:V-201 "
        "[L-102, L-201] (cross-sheet)"
    ) in out


def test_about_multi_chamber_exchanger(topo):
    out = format_about(topo, ["E-201"])
    assert "  chamber Shell: Processing, Pdes=?..16 barg, Tdes=?..150 °C, mat=1.4404" in out
    assert "  chamber Tube: Cooling, Pdes=?..10 barg, Tdes=?..120 °C, mat=1.4306" in out
    assert ".N3(Tube) CW-201 DN 40 CW-150 fluid=CW" in out
    assert "    .N3(Tube) -- [S2] CW-SUPPLY (Flow In Pipe Off Page Connector) [CW-201]" in out
    assert "    .N1(Shell) <- [S1] P-101" in out


def test_about_actuated_valve_with_interlock(topo):
    lines = format_about(topo, ["FV-101"]).splitlines()
    assert "  state: FC" in lines
    assert "    (connections) upstream (flow into it): CV-101 (swing check valve)" in lines
    assert "    (connections) downstream (flow out of it): V-201 (ball valve, NO)" in lines
    assert "  actuation: by S1:AS-101, controlled_by=S1:LICSA-101, fail=FailClose" in lines
    assert "  interlocks: I-101 (Low-Low Level Trip)" in lines


def test_about_off_page_continuation(topo):
    out = format_about(topo, ["S1:OPC1_OUT"])
    assert out.startswith("=== [S1] OPC-1 (Flow Out Pipe Off Page Connector) [id=S1:OPC1_OUT] ===")
    assert (
        "  continuation: continues on S2 (PID-002) at [S2] off-page 'OPC-1' [linked by dexpi-ref]; "
        "line there: L-201; first tagged item there: V-201 (ball valve, NO)"
    ) in out


def test_about_word_search_and_unknown(topo):
    out = format_about(topo, ["flooded suction"])
    assert out.splitlines() == [
        "=== Search 'flooded suction' (not a tag or id) ===",
        "  matching items: [S1] T-101 (Tank), [S1] P-101 (Centrifugal Pump)",
        "  matching text:",
        "    [S1/note] Note 1: Pump P-101 requires flooded suction from T-101.",
    ]
    assert format_about(topo, ["zzqx"]) == "No item or text matching 'zzqx'."


def test_about_reach_cap(topo, monkeypatch):
    monkeypatch.setattr(formatters, "MAX_REACH", 1)
    monkeypatch.setattr(formatters, "MAX_REACH_FULL", 3)
    short = format_about(topo, ["E-201"])
    assert short.count(" (Tubular Heat Exchanger)") == 1
    assert "    ... 3 more reached (equipment and relief first, nearest first); --reach for more" in short
    assert "    .N1(Shell) <- [S1] P-101" in short  # equipment first
    full = format_about(topo, ["E-201"], reach=True)
    assert "    ... 1 more reached (equipment and relief first, nearest first)" in full
    assert "--reach for more" not in full


def test_brief(topo):
    assert format_brief(topo, ["T-101", "XX-999", "S2:V-201"]).splitlines() == [
        "T-101: drawn, tank; S1 (PID-001)",
        "XX-999: NOT ON THE DRAWINGS",
        "S2:V-201: drawn, ball valve; S2 (PID-002)",
    ]


def test_read_whole_plant(topo):
    out = format_read(topo)
    s1, s2, links = out.split("\n\n")
    lines = s1.splitlines()
    assert lines[0] == "## S1 [PID-001] — Feed Storage and Pumping rev A"
    drawn = lines[lines.index("Drawn (top-left to bottom-right):") + 1 : lines.index("Lines:")]
    assert [d.split()[0] for d in drawn] == [
        *("LT-101", "LICSA-101", "PSV-101", "T-101", "V-101", "P-101", "CV-101", "FV-101", "OPC-1")
    ]
    assert "  T-101 tank: Feed Surge Tank" in lines and "  FV-101 globe valve: FC" in lines
    assert "  L-101 (DN 50, CS-150, WATER): T-101, V-101, P-101" in lines
    assert "  LICSA-101 (loop 101): senses S1:T-101.N3; actuates S1:FV-101 (FailClose); SIL 2" in lines
    assert "  Note 1: Pump P-101 requires flooded suction from T-101." in lines
    assert s2.startswith("## S2 [PID-002] — Feed Cooling rev A")
    assert "  V-202 ball valve: NO, CSO" in s2.splitlines()
    assert links.splitlines() == [
        "## Off-page links",
        "  S1:OPC-1 -> S2:OPC-1 (pipe)",
        "  S2:TO-PRODUCT: boundary — To Product Storage",
        "  S2:CW-SUPPLY: boundary",
        "  S2:CW-RETURN: boundary",
    ]


def test_read_one_sheet(topo):
    out = format_read(topo, sheet_id="PID-001")
    assert out.startswith("## S1 [PID-001]") and "## S2" not in out and "E-201" not in out.split("Lines:")[0]
    assert out.endswith("## Off-page links\n  S1:OPC-1 -> S2:OPC-1 (pipe)")


def test_text_all_and_title_block(topo):
    lines = format_text(topo).splitlines()
    assert lines[0].startswith("[S1/title-block] projectName=Two-Sheet Demo Plant, drawingNumber=PID-001")
    assert "[S1/label] Feed Surge Tank -> S1:T-101" in lines
    assert "[S1/label] T-101 -> S1:T-101" not in lines  # the tag beside its own symbol
    assert not any(ln.startswith("[S1/title-block] DRAWING NO.") for ln in lines)  # MetaData already says it


def test_text_find_near_and_sheet(topo):
    assert format_text(topo, find=["flooded"]).splitlines() == [
        "[S1/note] Note 1: Pump P-101 requires flooded suction from T-101. -> S1:T-101, S1:P-101"
    ]
    near = format_text(topo, near="P-101").splitlines()
    assert near == [
        "[S1/note] Note 1: Pump P-101 requires flooded suction from T-101. -> S1:T-101, S1:P-101",
        "[S1/label] Feed Transfer Pump -> S1:P-101",
        "[S1/label] NOTE 1 -> S1:P-101",
        "[S2/label] From Pump P-101 -> S2:OPC-1",
    ]
    s1 = format_text(topo, sheet_id="s1")
    assert s1 == format_text(topo, sheet_id="PID-001") and "[S2/" not in s1 and "[S1/note]" in s1
    assert format_text(topo, find=["no-such-word"]) == "No matching sheet text."


def test_trips(topo):
    assert format_trips(topo).splitlines() == [
        "Instruments (1):",
        "  LICSA-101 (loop=101, SIL 2, CentralLocation)",
        "    watches: T-101.N3",
        "    acts on: FV-101 (FailClose)",
        "Actuated valves (1):",
        "  S1:FV-101 globe valve: fail=FailClose, by S1:LICSA-101",
        "Interlocks, plant.pid.json (1):",
        "  I-101: Low-Low Level Trip (SIL 2, setpoint=10% level, active in hand)",
        "    trigger: LICSA-101 (LL)",
        "    action: FV-101 -> close",
    ]


def test_trips_without_overlay():
    out = format_trips(PlantTopology(load_plant(DEMO / "sheet2.xml")))
    assert out == "No trips, switching instruments, actuated valves, or interlocks found."


def test_validate_clean_plant(topo):
    assert format_validate(topo.plant) == ("OK: Two-Sheet Demo Plant (2 sheet(s), 0 validation issues).", 0)


def test_validate_flags_unresolved_overlay_keys(tmp_path):
    shutil.copytree(DEMO, tmp_path / "plant")
    overlay = tmp_path / "plant" / "plant.pid.json"
    overlay.write_text(
        overlay.read_text().replace('"S2:V201"', '"S2:NOPE"').replace('"S1:FV101"', '"FV-999"')
    )
    text, code = format_validate(load_plant(tmp_path / "plant"))
    assert code == 1
    assert text.splitlines() == [
        "Validation: 2 error(s), 0 warning(s).",
        "[overlay/key] overrides: 'S2:NOPE' names no object",
        "[overlay/key] interlocks.I-101: 'FV-999' names no object",
    ]
