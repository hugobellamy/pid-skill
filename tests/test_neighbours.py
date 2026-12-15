"""Tests for flow-aware direct neighbour discovery."""

from pathlib import Path

from pidskill.neighbours import describe, first_tagged, flow_side, nozzle_side, short_class
from pidskill.plant import load_plant
from pidskill.topology import PlantTopology

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


def test_describe_and_short_class():
    topo = PlantTopology(load_plant(DEMO))
    p101 = topo.plant.resolve_one("P-101")
    fv101 = topo.plant.resolve_one("FV-101")
    v202 = topo.plant.resolve_one("V-202")

    assert short_class(p101) == "centrifugal pump"
    assert describe(topo, p101) == "P-101 (centrifugal pump)"
    assert "FC" in describe(topo, fv101)
    assert "NO" in describe(topo, v202) and "CSO" in describe(topo, v202)


def test_nozzle_side_classification():
    assert nozzle_side("SUCT") == "up"
    assert nozzle_side("INLET") == "up"
    assert nozzle_side("DISCH") == "down"
    assert nozzle_side("VENT") == "down"
    assert nozzle_side("DRAIN") == "down"
    assert nozzle_side("N1") is None


def test_first_tagged_and_flow_side():
    topo = PlantTopology(load_plant(DEMO))

    p101 = topo.plant.resolve_one("P-101")
    sides: dict[str, str | None] = {}
    hits = first_tagged(topo, p101, sides=sides)
    all_tags = {r.tag for refs in hits.values() for r in refs}
    assert {"V-101", "CV-101"} <= all_tags
    up_tags = {r.tag for refs in hits.values() for r in refs if sides.get(r.qualified_key) == "up"}
    down_tags = {r.tag for refs in hits.values() for r in refs if sides.get(r.qualified_key) == "down"}
    assert "V-101" in up_tags and "CV-101" in down_tags

    cv101 = topo.plant.resolve_one("CV-101")
    cv_sides: dict[str, str | None] = {}
    cv_hits = first_tagged(topo, cv101, sides=cv_sides)
    cv_by_tag = {r.tag: cv_sides.get(r.qualified_key) for refs in cv_hits.values() for r in refs}
    assert cv_by_tag["P-101"] == "up" and cv_by_tag["FV-101"] == "down"
    assert "upstream" in (flow_side("SUCTION") or "") and "downstream" in (flow_side("DISCH") or "")
