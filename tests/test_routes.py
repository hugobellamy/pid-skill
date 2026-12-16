"""pid path and pid line: routes between two items and along one line, across sheets."""

import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import ItemRef, load_plant
from pidskill.roles import roles_of
from pidskill.routes import format_line, format_path, format_sources, paths, sources
from pidskill.topology import PipeEdge, PlantTopology
from pidskill.values import object_tag

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def topo():
    return PlantTopology(load_plant(DEMO))


def test_path_crosses_sheets_in_flow_order(topo):
    a, b = topo.plant.resolve_one("P-101"), topo.plant.resolve_one("E-201")
    (route,) = paths(topo, a, b)
    assert [n.tag for n in route.nodes if n.tag in ("CV-101", "FV-101", "V-201")] == [
        "CV-101",
        "FV-101",
        "V-201",
    ]
    assert route.flow == "a->b"
    out = format_path(topo, "P-101", "E-201")
    assert "CV-101 (swing check valve) -> FV-101 (globe valve, FC) -> V-201 (ball valve, NO)" in out
    assert "flow P-101 -> E-201; lines L-102, L-201; sheets S1, S2" in out


def test_path_reversed_is_listed_against_the_flow(topo):
    out = format_path(topo, "E-201", "P-101")
    assert "flow P-101 -> E-201 (listed against the flow)" in out


def test_no_path_through_other_equipment(topo):
    assert "No piping route from T-101 to E-201" in format_path(topo, "T-101", "E-201")


def test_paths_on_looped_piping_are_the_shortest():
    """A ladder of 40 rungs between two rails of tees: exponentially many simple routes, the 8 shortest."""
    n = 40
    ref = {k: ItemRef("S1", k, pc.Tank(id=k)) for k in "AB"}
    ref |= {f"{s}{i}": ItemRef("S1", f"{s}{i}", pc.PipeTee(id=f"{s}{i}")) for s in "LR" for i in range(n)}
    pairs = [("A", "L0"), (f"R{n - 1}", "B")]
    pairs += [(f"{s}{i}", f"{s}{i + 1}") for s in "LR" for i in range(n - 1)]
    pairs += [(f"L{i}", f"R{i}") for i in range(n)]
    adj = defaultdict(list)
    for i, (x, y) in enumerate(pairs):
        e = PipeEdge(f"e{i}", ref[x], ref[y], "S1")
        adj[ref[x].qualified_key].append(e)
        adj[ref[y].qualified_key].append(e)
    fake = SimpleNamespace(
        adj=adj, nozzle_owner={}, own_keys=lambda r: [r.qualified_key], roles=lambda r: roles_of(r.obj)
    )
    t = time.perf_counter()
    routes = paths(fake, ref["A"], ref["B"])
    assert time.perf_counter() - t < 2
    assert len(routes) == 8
    assert all(len(r.nodes) == n + 1 for r in routes)  # L0 .. Li, Ri .. R(n-1): no detours
    assert len({tuple(e.edge_id for e in r.edges) for r in routes}) == 8


def test_line_lists_valves_ends_and_continuation(topo):
    out = format_line(topo, ["L-102"])
    assert "=== line L-102 === size DN 50, class CS-150, fluid WATER; sheets S1" in out
    assert "in line (from one end): CV-101 (swing check valve) -> FV-101 (globe valve, FC)" in out
    assert "ends: P-101 (centrifugal pump); [S1] off-page 'OPC-1' -> continues on S2 as L-201" in out
    assert "other lines joining it" not in out  # a straight run
    assert "valves: 2; normally closed: none; locked or car-sealed: none" in out


def test_line_across_the_other_sheet_and_locks(topo):
    out = format_line(topo, ["L-201", "L-202"])
    assert "V-201 (ball valve, NO)" in out
    assert "off-page 'OPC-1' -> continues on S1 as L-102" in out and "E-201 (tubular heat exchanger)" in out
    assert "V-202 (ball valve, NO, CSO)" in out and "locked or car-sealed: V-202" in out


def test_line_unknown_names_candidates(topo):
    assert format_line(topo, ["L-9"]) == "No single line matching 'L-9'"
    assert "candidates: L-101, L-102, L-103-REL" in format_line(topo, ["L-10"])


def _source_tags(topo, q):
    found = sources(topo, topo.plant.resolve_one(q))
    return {k.split(":", 1)[1]: st for k, st in found.items()}


def test_sources_of_exchanger_are_upstream_only(topo):
    found = _source_tags(topo, "E-201")
    assert set(found) == {"T101", "OPC_CW_IN"}  # not TO-PRODUCT or CW-RETURN: they are downstream
    feed = found["T101"]
    assert feed.closed == 0 and feed.through == ("P-101",)
    assert feed.via == ("V-201", "FV-101", "CV-101")  # back across OPC-1 from sheet S2 to S1
    assert feed.lines == ("L-201", "L-102", "L-101")
    assert found["OPC_CW_IN"].lines == ("CW-201",)


def test_sources_of_pump_skip_its_discharge(topo):
    assert set(_source_tags(topo, "P-101")) == {"T101"}  # not E-201, which it feeds
    assert sources(topo, topo.plant.resolve_one("T-101")) == {}


def test_sources_without_through_stop_at_the_pump(topo):
    found = sources(topo, topo.plant.resolve_one("E-201"), through=False)
    assert {k.split(":", 1)[1] for k in found} == {"P101", "OPC_CW_IN"}


def test_format_sources_puts_open_routes_first(topo, monkeypatch):
    out = format_sources(topo, ["E-201"])
    assert "=== items that can send fluid into E-201 through piping (2) ===" in out
    assert "T-101 (tank) [S1]: open route; its own line's service: L" in out
    assert "CW-SUPPLY (flow in pipe off page connector) [S2]: open route; its own line's service: CW" in out
    assert "through P-101" in out and "TO-PRODUCT" not in out and "CW-RETURN" not in out

    monkeypatch.setattr("pidskill.routes.is_closed", lambda t, r: object_tag(r.obj) == "CV-101")
    out = format_sources(topo, ["E-201"])
    assert out.index("CW-SUPPLY") < out.index("T-101 (tank) [S1]: only through 1 closed valve(s): CV-101")
    assert "nothing can send fluid into it" in format_sources(topo, ["T-101"])
