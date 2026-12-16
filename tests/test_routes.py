"""pid path and pid line: routes between two items and along one line, across sheets."""

import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import ItemRef, load_plant
from pidskill.roles import roles_of
from pidskill.routes import format_line, format_path, paths
from pidskill.topology import PipeEdge, PlantTopology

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
