"""pid isolate: boundary valves, a permit plan's leak paths, and positive isolation by blinds."""

from pathlib import Path

import pytest

from pidskill.isolation import blinds, format_isolation, isolation
from pidskill.plant import PlantLookupError, load_plant
from pidskill.topology import PlantTopology
from pidskill.values import object_tag

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def topo():
    return PlantTopology(load_plant(DEMO))


def test_isolation_bounds_pump_passing_check_and_control_valves(topo):
    res = isolation(topo, [topo.plant.resolve_one("P-101")])
    kinds = {object_tag(b.valve.obj): b.branch for b in res["boundary"]}
    assert kinds == {"V-101": "process", "V-201": "process"}
    assert not res["leaks"] and not res["unused"]

    out = format_isolation(topo, ["P-101"])
    assert "V-101 (gate valve, NO)" in out and "V-201 (ball valve, NO)" in out
    assert "passing CV-101 (check valve), FV-101 (control valve or regulator)" in out


def test_isolation_plan_resolves_qualified_and_lowercase_refs(topo):
    out = format_isolation(topo, ["P-101"], close=["S1:V-101", "v-201"])
    bounds = out.split("Proposed valves that bound the section (2):")[1].split("Leak paths")[0]
    assert "V-101 (gate valve, NO)" in bounds and "V-201 (ball valve, NO)" in bounds
    assert out.split("Leak paths")[1].splitlines()[1] == "  none"
    assert "never reaches" not in out


def test_isolation_plan_flags_leaks_and_non_isolation(topo):
    leaks = format_isolation(topo, ["P-101"], close=["V-101"]).split("Leak paths")[1]
    assert "V-201" in leaks

    out = format_isolation(topo, ["P-101"], close=["V-101", "FV-101"])
    assert "FV-101 (globe valve, FC): control valve or regulator; the block valve behind it: V-201" in out
    assert "V-201" in out.split("Leak paths")[1]

    with pytest.raises(PlantLookupError):
        format_isolation(topo, ["P-101"], close=["V-999"])


def test_blinds_none_fitted(topo):
    found = blinds(topo, [topo.plant.resolve_one("P-101")])
    assert found and all(b is None and valves == [] for _, b, valves in found)
    out = format_isolation(topo, ["P-101"], positive=True)
    assert out.startswith("Positive isolation of P-101")
    assert "NO BLIND before other equipment or the end\n" in out
