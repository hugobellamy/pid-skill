"""Tests for plant topology (piping, reach, roles, instruments, trips, sheet text) and valve states."""

from pathlib import Path

import pytest
from pydexpi.loaders.xml_serializer import DexpiXmlSerializer
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import load_plant
from pidskill.states import fail_code, is_closed, lock_code, secured_open, valve_state
from pidskill.topology import OpenEnd, PlantTopology

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def plant():
    return load_plant(DEMO)


@pytest.fixture(scope="module")
def topo(plant):
    return PlantTopology(plant)


def test_cross_sheet_reach_from_pump(plant, topo):
    hits = {h.target.tag: h for h in topo.reach(plant.resolve_one("P-101"))}
    assert set(hits) == {"T-101", "E-201"}

    # Suction: back through V-101 to the tank on the same sheet
    t101 = hits["T-101"]
    assert [v.tag for v in t101.via] == ["V-101"]
    assert (t101.start_nozzle, t101.target_nozzle) == ("N1", "N1")
    assert not t101.crossed_sheets and t101.direction == "in"

    # Discharge: through the check and control valves, across OPC-1 to sheet 2, into E-201's shell
    e201 = hits["E-201"]
    assert e201.target.sheet_id == "S2" and e201.crossed_sheets
    assert [v.tag for v in e201.via] == ["CV-101", "FV-101", "V-201"]
    assert (e201.start_nozzle, e201.target_nozzle, e201.target_chamber) == ("N2", "N1", "Shell")
    assert e201.line_numbers == ("L-102", "L-201")
    assert e201.direction == "out"


def test_reach_keeps_exchanger_chambers_apart(plant, topo):
    hits = topo.reach(plant.resolve_one("E-201"))
    by_chamber: dict[str | None, set[str]] = {}
    for h in hits:
        by_chamber.setdefault(h.start_chamber, set()).add(h.target.tag or h.target.key)
    # Process side reaches the pump (back across OPC-1) and product; cooling water only its own connectors
    assert by_chamber == {"Shell": {"P-101", "TO-PRODUCT"}, "Tube": {"CW-SUPPLY", "CW-RETURN"}}
    assert all(not h.crossed_sheets for h in hits if h.start_chamber == "Tube")

    t_hits = {h.target.tag: h for h in topo.reach(plant.resolve_one("T-101"))}
    assert set(t_hits) == {"P-101", "PSV-101"}
    assert t_hits["PSV-101"].start_nozzle == "N2"


def test_pipe_edges_carry_line_data(plant, topo):
    edge = next(e for e in topo.pipe_edges if e.edge_id == "S1:PIPE102A")
    assert (edge.source.tag, edge.target.tag) == ("P-101", "CV-101")
    assert edge.source_nozzle == "N2"
    assert (edge.line_number, edge.fluid, edge.piping_class, edge.nominal_size) == (
        "L-102",
        "WATER",
        "CS-150",
        "DN 50",
    )
    assert edge.direction == "forward"
    assert edge.direction_from(edge.source.qualified_key) == "->"
    # Overlay segment override, then the overlay piping spec for CS-150
    assert edge.operating_pressure == "5.5 barg"
    assert (edge.design_pressure, edge.material) == ("19.6 barg", "SA-106 Gr B")

    off = [e for e in topo.pipe_edges if e.off_page]
    assert [(e.source.key, e.target.key) for e in off] == [("S1:OPC1_OUT", "S2:OPC1_IN")]
    assert topo.nozzle_owner["S2:N_E201_3"][0].tag == "E-201"
    assert len(topo.nozzles_of["S2:E201"]) == 4


@pytest.mark.parametrize(
    ("query", "expected", "on_s2"),
    [
        ("vessel", {"T-101"}, set()),
        ("mover", {"P-101"}, set()),
        ("exchanger", {"E-201"}, {"E-201"}),
        ("relief", {"PSV-101"}, set()),
        ("valve", {"V-101", "CV-101", "FV-101", "PSV-101", "V-201", "V-202"}, {"V-201", "V-202"}),
        ("isolation_valve", {"V-101", "FV-101", "V-201", "V-202"}, {"V-201", "V-202"}),
        ("check_valve", {"CV-101"}, set()),
        ("control_valve", {"FV-101"}, set()),
        ("BallValve", {"V-201", "V-202"}, {"V-201", "V-202"}),
    ],
)
def test_list_by_type(topo, query, expected, on_s2):
    assert {r.tag for r in topo.list_by_type(query)} == expected
    assert {r.tag for r in topo.list_by_type(query, sheet_id="S2")} == on_s2


def test_list_by_type_off_page_and_roles(plant, topo):
    off = topo.list_by_type("off_page")
    assert {r.key for r in off} == {
        "S1:OPC1_OUT",
        "S2:OPC1_IN",
        "S2:OPC_PROD",
        "S2:OPC_CW_IN",
        "S2:OPC_CW_OUT",
    }
    assert {r.key for r in topo.list_by_type("off_page", sheet_id="PID-001")} == {"S1:OPC1_OUT"}
    assert topo.list_by_type("nozzle", sheet_id="S1")  # nozzles only on an explicit class query
    assert not any(isinstance(r.obj, pc.Nozzle) for r in topo.list_by_type("piping"))

    # Its actuating system makes FV-101 a control valve; roles are memoized per item
    fv = plant.resolve_one("FV-101")
    assert topo.roles(fv) == {"piping", "valve", "isolation_valve", "control_valve"}
    assert topo.roles(fv) is topo.roles(fv)


def test_positions_from_diagram_geometry(plant, topo):
    for tag in ("T-101", "P-101", "V-101", "E-201", "V-202"):
        assert plant.resolve_one(tag).qualified_key in topo.positions, tag
    assert topo.positions["S1:T101"] == (60.0, 110.0)
    assert topo.positions["S2:E201"] == (180.0, 146.0)
    # The tank sits left of the pump on sheet 1
    assert topo.positions["S1:T101"][0] < topo.positions["S1:P101"][0]


def test_open_ended_pipe_and_duplicate_tags(tmp_path: Path):
    n1 = pc.ProcessNozzle(id="N1", subTagName="N1", nodes=[pc.PipingNode(id="PN1")])
    n2 = pc.ProcessNozzle(id="N2", subTagName="N2", nodes=[pc.PipingNode(id="PN2")])
    tank = pc.Tank(id="TK1", tagName="T-1", nozzles=[n1, n2])
    nodes = {k: [pc.PipingNode(id=f"P{k}A"), pc.PipingNode(id=f"P{k}B")] for k in ("V1", "V2")}
    v1 = pc.BallValve(id="BV1", pipingComponentName="73KH12", nodes=nodes["V1"])
    v2 = pc.BallValve(id="BV2", pipingComponentName="73KH12", nodes=nodes["V2"])
    seg1 = pc.PipingNetworkSegment(
        id="SEG1",
        items=[v1, v2],
        connections=[
            pc.Pipe(id="P1", sourceItem=n1, sourceNode=n1.nodes[0], targetItem=v1, targetNode=v1.nodes[0]),
            pc.Pipe(id="P2", sourceItem=v1, sourceNode=v1.nodes[1], targetItem=v2, targetNode=v2.nodes[0]),
            pc.Pipe(id="P2B", sourceItem=v2, sourceNode=v2.nodes[1], targetItem=None),
        ],
    )
    seg2 = pc.PipingNetworkSegment(
        id="SEG2", connections=[pc.Pipe(id="P3", sourceItem=n2, sourceNode=n2.nodes[0], targetItem=None)]
    )
    pns = pc.PipingNetworkSystem(id="L1", lineNumber="L-OPEN", fluidCode="CW", segments=[seg1, seg2])
    em = pc.EngineeringModel(
        id="EM", conceptualModel=pc.PlantModel(id="PM", taggedPlantItems=[tank], pipingNetworkSystems=[pns])
    )
    xml_path = tmp_path / "open.xml"
    xml_path.write_text(DexpiXmlSerializer().export_to_string(em), encoding="utf-8")

    plant = load_plant(xml_path)
    topo = PlantTopology(plant)
    assert {r.key for r in plant.resolve("73KH12")} == {"BV1", "BV2"}

    hits = sorted(topo.reach(plant.resolve_one("T-1")), key=lambda h: h.start_nozzle)
    assert all(isinstance(h.target.obj, OpenEnd) for h in hits)
    assert [h.start_nozzle for h in hits] == ["N1", "N2"]
    # Both same-tag valves stay distinct items on the path
    assert [v.key for v in hits[0].via] == ["BV1", "BV2"]
    assert hits[1].via == () and hits[1].line_numbers == ("L-OPEN",)
    assert topo.item_segment["S1:BV2"][0].key == "SEG1"
    assert all(e.fluid == "CW" for e in topo.pipe_edges)


def test_instrumentation_and_actuation(plant, topo):
    licsa = topo.instruments["S1:PIF101"]
    assert (licsa.ref.tag, licsa.loop_number) == ("LICSA-101", "101")
    assert [r.tag for r in licsa.sensors] == ["LT-101"]
    assert [(r.tag, nz) for r, nz in licsa.senses] == [("T-101", "N3")]
    assert [(r.tag, fail) for r, fail in licsa.actuates] == [("FV-101", "FailClose")]
    assert [(r.tag, port) for r, port, _ in licsa.signals_to] == [("FV-101", "StatusLowLowPort")]
    assert topo.instruments["S2:PIF201"].senses[0][0].tag == "E-201"

    act = topo.actuated_valves["S1:FV101"]
    assert (act.system.tag, act.fail_action) == ("AS-101", "FailClose")
    assert [r.tag for r in act.controlled_by] == ["LICSA-101"]
    assert topo.modulating_valves == {"S1:FV101"}  # driven by a controller (LIC)

    for tag in ("T-101", "FV-101", "LT-101"):
        assert [r.tag for r in topo.instruments_for(plant.resolve_one(tag))] == ["LICSA-101"], tag
    assert topo.instruments_for(plant.resolve_one("P-101")) == []


def test_trips(topo):
    trips = {t.tag: t for t in topo.trips()}
    assert set(trips) == {"LICSA-101", "I-101: Low-Low Level Trip"}
    licsa = trips["LICSA-101"]
    assert (licsa.source, licsa.loop, licsa.safety_class, licsa.location) == (
        "dexpi",
        "101",
        "SIL 2",
        "CentralLocation",
    )
    assert (licsa.senses, licsa.actuates) == (("T-101.N3",), ("FV-101 (FailClose)",))
    il = trips["I-101: Low-Low Level Trip"]
    assert (il.source, il.ref, il.safety_class, il.active_in_hand) == ("overlay", None, "SIL 2", True)
    assert (il.senses, il.actuates, il.setpoint) == (("LICSA-101 (LL)",), ("FV-101 -> close",), "10% level")


def test_native_notes_and_text_search(plant, topo):
    for sheet in ("s1", "PID-001"):  # sheet id or drawing number, any case
        [note] = [b for b in topo.search_text(["flooded"], sheet_id=sheet) if b.kind == "note"]
        assert note.text == "Note 1: Pump P-101 requires flooded suction from T-101."
        assert {r.tag for r in note.refs} == {"P-101", "T-101"}
        assert note.position is not None  # from the note's own drawing
    assert topo.search_text(["flooded"], sheet_id="S2") == []

    [note2] = [b for b in topo.notes_for_item["S1:PSV101"] if b.kind == "note"]
    assert note2.text == "Note 2: All relief valves discharge to a safe location."
    # Drawn labels belong to the item they are drawn for; a note's own drawing is not repeated as a label
    assert any(b.text == "SET 9.5 barg" for b in topo.notes_for_item["S1:PSV101"])
    assert [b.kind for b in topo.search_text(["relief", "safe"])] == ["note"]


def test_plant_areas_reading_order_and_find(plant, topo):
    [area] = topo.plant_areas()
    assert (area.ref.key, area.name, [m.tag for m in area.members]) == ("S1:Z1", "Z-1: Tank Bund", ["T-101"])

    order = [r.tag for r in topo.reading_order("PID-001")]
    assert order == ["LT-101", "LICSA-101", "PSV-101", "T-101", "V-101", "P-101", "CV-101", "FV-101", "OPC-1"]

    assert {r.tag for r in topo.find_by_words("flooded suction")} == {"P-101", "T-101"}
    assert {r.tag for r in topo.find_by_words("ball valve")} == {"V-201", "V-202"}
    assert topo.find_by_words("  ") == []


@pytest.mark.parametrize(
    ("tag", "state", "fail", "lock", "closed", "secured"),
    [
        ("V-101", "NO", None, None, False, False),
        ("FV-101", "FC", "FC", None, False, False),
        ("V-202", "NO, CSO", None, "CSO", False, True),
        ("CV-101", "", None, None, False, False),
    ],
)
def test_valve_states(plant, topo, tag, state, fail, lock, closed, secured):
    ref = plant.resolve_one(tag)
    assert valve_state(topo, ref) == state
    assert (fail_code(topo, ref), lock_code(topo, ref)) == (fail, lock)
    assert (is_closed(topo, ref), secured_open(topo, ref)) == (closed, secured)
