"""pid relief: what each device protects, by chamber, and devices behind normally-closed valves set apart. A
made-up plant: V-2 with no chambers drawn, PSV-11 (5) on its process nozzle N1, PSV-12 (1) on its annulus
nozzle AN1, and PSV-13 (4) and PSV-14 (4) behind HV-13 (NC) and HV-14 (LC)."""

from pathlib import Path

import pytest
from pydexpi.loaders.xml_serializer import DexpiXmlSerializer
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import load_plant
from pidskill.relief import format_relief, nozzle_chamber
from pidskill.topology import PlantTopology

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def demo() -> PlantTopology:
    return PlantTopology(load_plant(DEMO))


@pytest.mark.parametrize("queries", [[], ["T-101"], ["PSV-101"]])
def test_relief_on_demo_plant(demo, queries):
    out = format_relief(demo, queries)
    assert out.startswith("Relief devices (1)")
    assert "PSV-101 (spring loaded globe safety valve) set 9.5 barg [S1]" in out
    assert "protects (nearest first): T-101 (design 10 barg)" in out
    assert "inlet path: no valve" in out and "Apart" not in out


def test_relief_none_found(demo):
    assert format_relief(demo, ["P-101"]) == "No relief devices found for P-101."


def _bar(v: float) -> pc.PhysicalQuantity:
    return pc.PhysicalQuantity(unit=pc.PressureGaugeUnit.BAR, value=v)


def _two(cls, id_: str, **kw):
    return cls(id=id_, nodes=[pc.PipingNode(id=f"{id_}a"), pc.PipingNode(id=f"{id_}b")], **kw)


def _pipe(id_, a, an, b=None, bn=None):
    return pc.Pipe(id=id_, sourceItem=a, sourceNode=an, targetItem=b, targetNode=bn)


@pytest.fixture(scope="module")
def annulus_topo(tmp_path_factory) -> PlantTopology:
    nz = {
        n: pc.ProcessNozzle(id=f"V2{n}", subTagName=n, nodes=[pc.PipingNode(id=f"PV2{n}")])
        for n in ("N1", "AN1", "N3", "N4")
    }
    v2 = pc.PressureVessel(id="V2", tagName="V-2", nozzles=list(nz.values()))
    segs = []
    for i, (n, tag, set_p, block) in enumerate(
        (
            ("N1", "PSV-11", 5, None),
            ("AN1", "PSV-12", 1, None),
            ("N3", "PSV-13", 4, "HV-13"),
            ("N4", "PSV-14", 4, "HV-14"),
        )
    ):
        psv = _two(
            pc.SpringLoadedGlobeSafetyValve, f"PSV{i}", positionNumber=tag, setPressureHigh=_bar(set_p)
        )
        if block is None:
            items, conns = [psv], [_pipe(f"P{i}a", nz[n], nz[n].nodes[0], psv, psv.nodes[0])]
        else:
            hv = _two(pc.GateValve, f"HV{i}", pipingComponentName=block)
            items = [hv, psv]
            conns = [
                _pipe(f"P{i}a", nz[n], nz[n].nodes[0], hv, hv.nodes[0]),
                _pipe(f"P{i}c", hv, hv.nodes[1], psv, psv.nodes[0]),
            ]
        conns.append(_pipe(f"P{i}b", psv, psv.nodes[1]))
        segs.append(pc.PipingNetworkSegment(id=f"SG{i}", items=items, connections=conns))
    systems = [
        pc.PipingNetworkSystem(id=f"L{i}", lineNumber=f"L-{i}", segments=[sg]) for i, sg in enumerate(segs)
    ]
    em = pc.EngineeringModel(
        id="EM", conceptualModel=pc.PlantModel(id="PM", taggedPlantItems=[v2], pipingNetworkSystems=systems)
    )
    d = tmp_path_factory.mktemp("annulus")
    (d / "S1.xml").write_text(DexpiXmlSerializer().export_to_string(em), encoding="utf-8")
    (d / "plant.pid.json").write_text(
        '{"format": "pid-overlay@1", "sheets": [{"id": "S1", "dexpi": "S1.xml"}], '
        '"overrides": {"HV-13": {"normal_position": "closed"}, '
        '"HV-14": {"normal_position": "open", "locked_state": "locked_closed"}}}',
        encoding="utf-8",
    )
    return PlantTopology(load_plant(d))


def test_nozzle_chamber_names():
    assert nozzle_chamber("AN1") == "annulus (nozzle AN1)"
    assert nozzle_chamber("VJ2") == "vacuum jacket (nozzle VJ2)"
    assert nozzle_chamber("Jacket in") == "Jacket in"
    assert nozzle_chamber("N1") is None and nozzle_chamber("ANNA") is None and nozzle_chamber(None) is None


def test_relief_puts_devices_behind_closed_valves_apart(annulus_topo):
    out = format_relief(annulus_topo, ["V-2"])
    head, apart = out.split("Apart (2; context, not answer items)")
    assert "Relief devices (2)" in head
    assert "PSV-11" in head and "V-2 on chamber annulus (nozzle AN1)" in head
    assert "PSV-13" in apart and "PSV-14" in apart and "PSV-13" not in head
    assert "normally-closed valve (NC, LC, CSC)" in apart
    assert "could isolate the relief (not locked or car-sealed open): HV-13" in apart


def test_secondary_chamber_with_multilanguage_description():
    from pidskill.relief import is_secondary_chamber

    def mls(text: str) -> pc.MultiLanguageString:
        return pc.MultiLanguageString(
            singleLanguageStrings=[pc.SingleLanguageString(language="en", value=text)]
        )

    vessel = pc.Vessel(
        id="V_MLS",
        tagName="V-10",
        chambers=[
            pc.Chamber(id="CH_PROC", subTagName="Process", chamberDescription=mls("Main process chamber")),
            pc.Chamber(id="CH_COOL", subTagName="Purge", chamberDescription=mls("Cooling jacket & purge")),
        ],
    )
    assert is_secondary_chamber(vessel, "Purge") is True
    assert is_secondary_chamber(vessel, "Process") is False
