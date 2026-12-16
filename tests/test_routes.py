"""pid path, pid line, pid sources and pid downstream: routes through the piping, across sheets."""

import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import ItemRef, load_plant
from pidskill.roles import roles_of
from pidskill.routes import (
    consumers,
    downstream,
    fail_scenario,
    format_consumers,
    format_downstream,
    format_fail,
    format_line,
    format_path,
    format_sources,
    paths,
    sources,
)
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


def test_downstream_of_pump_crosses_sheets_to_exchanger(topo):
    r = downstream(topo, topo.plant.resolve_one("P-101"))
    assert [o.tag for o, _ in r["reached"]] == ["E-201"]
    assert r["lines"] == ["L-201", "L-102"]  # back from E-201 on S2 across OPC-1 to S1
    assert r["stopped_at"] == [] and r["against"] == []
    out = format_downstream(topo, ["P-101"])
    assert "=== downstream of P-101 (from nozzle(s) N2; valves in normal positions) ===" in out
    assert "  reaches: E-201 (tubular heat exchanger)" in out and "lines on the way: L-201, L-102" in out


def test_downstream_stops_at_normally_closed_valve(topo, monkeypatch):
    monkeypatch.setattr("pidskill.routes.is_closed", lambda t, r: object_tag(r.obj) == "V-201")
    r = downstream(topo, topo.plant.resolve_one("P-101"))
    assert r["reached"] == [] and [v.tag for v in r["stopped_at"]] == ["V-201"]
    out = format_downstream(topo, ["P-101"])
    assert "  reaches: nothing" in out and "stopped at normally closed: V-201" in out


def _consumers(topo, *qs):
    found = consumers(topo, [topo.plant.resolve_one(q) for q in qs])
    return {r["ref"].tag: r for r in found.values()}


def test_consumers_flag_routes_without_check_valve(topo):
    cw = _consumers(topo, "CW-SUPPLY")
    assert set(cw) == {"E-201"} and cw["E-201"]["open"]
    pump = _consumers(topo, "P-101")
    assert set(pump) == {"E-201"} and not pump["E-201"]["open"] and pump["E-201"]["checks"] == {"CV-101"}

    out = format_consumers(topo, ["CW-SUPPLY"])
    assert "E-201 (tubular heat exchanger) [S2]: a route with NO check valve" in out
    assert "reached by a route with no check valve: E-201" in out
    out = format_consumers(topo, ["P-101"])
    assert "every route through a check valve: CV-101" in out and "no check valve: none" in out


def test_fail_closes_fv101_and_bounds_two_sections(topo):
    r = fail_scenario(topo)
    assert r["changed"] == ["S1:FV101"] and r["failed"]["S1:FV101"]
    by_items = {tuple(sorted(x.tag for x in s["items"])): s for s in r["sections"]}
    assert set(by_items) == {("P-101", "T-101"), ("E-201",)}
    trapped = by_items[("P-101", "T-101")]
    assert [v.tag for v in trapped["closed_by_failure"]] == ["FV-101"]
    assert [x.tag for x in trapped["pressure"]] == ["P-101"] and trapped["heat"] == []
    assert [x.tag for x in trapped["relief"]] == ["PSV-101"] and not trapped["open"]
    exch = by_items[("E-201",)]
    assert exch["open"] and exch["relief"] == [] and [x.tag for x in exch["heat"]] == ["E-201"]

    out = format_fail(topo)
    assert "Valves that change position (1): FV-101 -> closed" in out
    assert "  [relieved] P-101, T-101" in out and "relief: PSV-101" in out
    assert "  [open to atmosphere/boundary] E-201" in out and "BLOCKED IN" not in out
