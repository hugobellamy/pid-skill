"""pid window: operating < alarm < trip < relief set <= design per protected item. The demo plant (T-101,
PSV-101 drawn at 9.5 barg, design 10) and a made-up V-2: PSV-11 (5) on process nozzle N1, PSV-12 (1) on
annulus nozzle AN1, and PT-20 on N1 with PAH-20 and PZHH-20 in its loop."""

from pathlib import Path

import pytest
from pydexpi.loaders.xml_serializer import DexpiXmlSerializer
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import load_plant
from pidskill.topology import PlantTopology
from pidskill.window import format_window

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


@pytest.fixture(scope="module")
def demo() -> PlantTopology:
    return PlantTopology(load_plant(DEMO))


def _bar(v: float) -> pc.PhysicalQuantity:
    return pc.PhysicalQuantity(unit=pc.PressureGaugeUnit.BAR, value=v)


def _pif(letters: str, sensing=None) -> pc.ProcessInstrumentationFunction:
    psg = [pc.ProcessSignalGeneratingFunction(id=f"PSG{letters}", sensingLocation=sensing)] if sensing else []
    return pc.ProcessInstrumentationFunction(
        id=f"PIF{letters}",
        processInstrumentationFunctionCategory="P",
        processInstrumentationFunctions=letters,
        processInstrumentationFunctionNumber="20",
        processSignalGeneratingFunctions=psg,
    )


@pytest.fixture(scope="module")
def vessel(tmp_path_factory) -> PlantTopology:
    nz = {
        n: pc.ProcessNozzle(id=f"V2{n}", subTagName=n, nodes=[pc.PipingNode(id=f"PV2{n}")])
        for n in ("N1", "AN1")
    }
    v2 = pc.PressureVessel(id="V2", tagName="V-2", nozzles=list(nz.values()))
    systems = []
    for i, (n, tag, set_p) in enumerate((("N1", "PSV-11", 5), ("AN1", "PSV-12", 1))):
        psv = pc.SpringLoadedGlobeSafetyValve(
            id=f"PSV{i}",
            nodes=[pc.PipingNode(id=f"PSV{i}a"), pc.PipingNode(id=f"PSV{i}b")],
            positionNumber=tag,
            setPressureHigh=_bar(set_p),
        )
        conns = [
            pc.Pipe(
                id=f"P{i}a",
                sourceItem=nz[n],
                sourceNode=nz[n].nodes[0],
                targetItem=psv,
                targetNode=psv.nodes[0],
            ),
            pc.Pipe(id=f"P{i}b", sourceItem=psv, sourceNode=psv.nodes[1]),
        ]
        seg = pc.PipingNetworkSegment(id=f"SG{i}", items=[psv], connections=conns)
        systems.append(pc.PipingNetworkSystem(id=f"L{i}", lineNumber=f"L-{i}", segments=[seg]))
    pifs = [_pif("T", nz["N1"]), _pif("AH"), _pif("ZHH")]
    pm = pc.PlantModel(
        id="PM", taggedPlantItems=[v2], pipingNetworkSystems=systems, processInstrumentationFunctions=pifs
    )
    d = tmp_path_factory.mktemp("window")
    em = pc.EngineeringModel(id="EM", conceptualModel=pm)
    (d / "S1.xml").write_text(DexpiXmlSerializer().export_to_string(em), encoding="utf-8")
    (d / "plant.pid.json").write_text(
        '{"format": "pid-overlay@1", "sheets": [{"id": "S1", "dexpi": "S1.xml"}]}', encoding="utf-8"
    )
    return PlantTopology(load_plant(d))


def _line(out: str, tag: str) -> str:
    return next(x for x in out.splitlines() if x.startswith(f"  {tag} "))


def test_window_from_drawings(demo):
    out = format_window(demo, [])
    assert out.startswith("Pressure windows of the 1 items a relief device protects")
    line = _line(out, "T-101")
    assert "operating ? < alarm ? < trip ? < relief 9.5 (PSV-101) <= design 10" in line
    assert "(no high pressure alarm or trip drawn on it)" in line and "OUT OF ORDER" not in line
    assert "Out of order: none." in out


def test_window_with_lists(demo, tmp_path):
    eq = tmp_path / "equipment.csv"
    eq.write_text("tag,operating_pressure,design_pressure\nT-101,2 barg,10 barg\n")
    rl = tmp_path / "relief.csv"
    rl.write_text("tag,set_pressure,protects\nPSV-101,11 barg,T-101\n")
    out = format_window(demo, [str(eq), str(rl)])
    assert "T-101 [S1]: operating 2 <" in out and "relief 11 (PSV-101) <= design 10" in out
    assert "OUT OF ORDER: relief PSV-101 11 > design 10" in out
    assert "PSV-101: list 11 barg, drawn 9.5 barg" in out
    assert "Out of order: T-101 (no alarm)." in out
    rl.write_text("tag,set_pressure,protects\nPSV-101,,T-101\n")  # a blank cell: the drawn 9.5 stands
    out = format_window(demo, [str(eq), str(rl)])
    assert "relief 9.5 (PSV-101) <= design 10" in out and "OUT OF ORDER" not in out


def test_window_chain_and_chambers(vessel, tmp_path):
    eq = tmp_path / "equipment.csv"
    eq.write_text("tag,operating_pressure,design_pressure\nV-2,2,6\n")
    inst = tmp_path / "instruments.csv"
    inst.write_text("tag,setpoint\nPAH-20,3 barg\nPZHH-20,4 barg\n")
    out = format_window(vessel, [str(eq), str(inst)])
    line = _line(out, "V-2")
    # the annulus' PSV-12 at 1 barg is context, not the process window's lowest set
    assert "operating 2 < alarm 3 (PAH-20) < trip 4 (PZHH-20) < relief 5 (PSV-11) <= design 6" in line
    assert "OUT OF ORDER" not in line
    assert "relief: PSV-11=5;" in out and "other chamber (context): PSV-12 on annulus (nozzle AN1)=1" in out

    inst.write_text("tag,setpoint\nPAH-20,3 barg\nPZHH-20,5 barg\n")
    out = format_window(vessel, [str(eq), str(inst)])
    assert "OUT OF ORDER: trip 5 >= relief 5" in _line(out, "V-2")
    assert "Out of order: V-2." in out


def test_window_and_relief_with_multilanguage_chamber_description(tmp_path):
    from pidskill.relief import format_relief

    def mls(text: str) -> pc.MultiLanguageString:
        return pc.MultiLanguageString(
            singleLanguageStrings=[pc.SingleLanguageString(language="en", value=text)]
        )

    ch_proc = pc.Chamber(
        id="CH_PROC",
        subTagName="Process",
        chamberDescription=mls("Main process chamber"),
        upperLimitDesignPressure=_bar(10),
    )
    ch_jkt = pc.Chamber(
        id="CH_JKT",
        subTagName="Thermal",
        chamberDescription=mls("Cooling jacket"),
        upperLimitDesignPressure=_bar(3),
    )
    n1 = pc.ProcessNozzle(id="N1", subTagName="N1", chamber=ch_proc, nodes=[pc.PipingNode(id="PN1")])
    n2 = pc.ProcessNozzle(id="N2", subTagName="N2", chamber=ch_jkt, nodes=[pc.PipingNode(id="PN2")])
    v3 = pc.PressureVessel(id="V3", tagName="V-3", chambers=[ch_proc, ch_jkt], nozzles=[n1, n2])
    systems = []
    for i, (nz, tag, set_p) in enumerate(((n1, "PSV-31", 8), (n2, "PSV-32", 2))):
        psv = pc.SpringLoadedGlobeSafetyValve(
            id=f"PSV3{i}",
            nodes=[pc.PipingNode(id=f"PSV3{i}a"), pc.PipingNode(id=f"PSV3{i}b")],
            positionNumber=tag,
            setPressureHigh=_bar(set_p),
        )
        conns = [
            pc.Pipe(
                id=f"P3{i}a",
                sourceItem=nz,
                sourceNode=nz.nodes[0],
                targetItem=psv,
                targetNode=psv.nodes[0],
            ),
            pc.Pipe(id=f"P3{i}b", sourceItem=psv, sourceNode=psv.nodes[1]),
        ]
        seg = pc.PipingNetworkSegment(id=f"SG3{i}", items=[psv], connections=conns)
        systems.append(pc.PipingNetworkSystem(id=f"L3{i}", lineNumber=f"L-3{i}", segments=[seg]))
    pm = pc.PlantModel(id="PM_MLS", taggedPlantItems=[v3], pipingNetworkSystems=systems)
    em = pc.EngineeringModel(id="EM_MLS", conceptualModel=pm)
    (tmp_path / "S1.xml").write_text(DexpiXmlSerializer().export_to_string(em), encoding="utf-8")
    topo = PlantTopology(load_plant(tmp_path / "S1.xml"))

    rel_out = format_relief(topo, [])
    assert "PSV-31" in rel_out and "V-3 on chamber Process" in rel_out
    assert "PSV-32" in rel_out and "V-3 on chamber Thermal" in rel_out

    win_out = format_window(topo, [])
    assert "relief 8 (PSV-31) <= design 10" in _line(win_out, "V-3")
    assert "other chamber (context): PSV-32 on Thermal=2" in win_out
    assert "Out of order: none." in win_out
