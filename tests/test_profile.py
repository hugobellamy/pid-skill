"""Plants whose exporter leaves data where pyDEXPI does not look: off-page partners named only by a profile
`CrossReferenceLabel`, items whose class has no tag property (named by their drawn label), and items held
under a fallback class (`.../unclassified`)."""

import re
from pathlib import Path

from pidskill.plant import load_plant
from pidskill.roles import roles_of

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"


def _drop_connector_ref(xml: str, ref_id: str, partner: str) -> str:
    """Remove a connector's DEXPI ConnectorReference and name its partner in a profile property instead."""
    pat = re.compile(
        r'<Components property="ConnectorReference">\s*<Object id="'
        + ref_id
        + r'".*?</Object>\s*</Components>',
        re.S,
    )
    label = f'<Data property="acme/CrossReferenceLabel"><String>{partner}</String></Data>'
    xml, n = pat.subn(label, xml)
    assert n == 1
    return xml


def _make_plant(folder: Path) -> Path:
    """The demo plant's two sheets, without an overlay, reworked as a profile-heavy exporter writes them."""
    folder.mkdir(parents=True, exist_ok=True)
    s1 = (DEMO / "sheet1.xml").read_text()
    s2 = (DEMO / "sheet2.xml").read_text()
    s1 = _drop_connector_ref(s1, "OPC1_OUT_REF", "OPC1_IN")
    s2 = _drop_connector_ref(s2, "OPC1_IN_REF", "OPC1_OUT")
    # the relief valve as the generic class with no tag property, named only by its drawn label
    s1 = s1.replace(
        'type="Plant/Piping.SpringLoadedGlobeSafetyValve"', 'type="Plant/Piping.SafetyValveOrFitting"'
    )
    s1, n = re.subn(r'<Data property="PositionNumber">\s*<String>PSV-101</String>\s*</Data>', "", s1)
    assert n == 1
    (folder / "sheet1.xml").write_text(s1)
    (folder / "sheet2.xml").write_text(s2)
    return folder


def test_cross_reference_label_stitches_sheets(tmp_path):
    plant = load_plant(_make_plant(tmp_path))
    pairs = {(lk.source.qualified_key, lk.target.qualified_key, lk.origin) for lk in plant.off_page_links}
    assert pairs == {("S1:OPC1_OUT", "S2:OPC1_IN", "cross-reference")}
    assert {u.ref.object_id for u in plant.unmatched_off_page} == {"OPC_PROD", "OPC_CW_IN", "OPC_CW_OUT"}


def test_untagged_relief_valve_named_by_its_label(tmp_path):
    plant = load_plant(_make_plant(tmp_path))
    psv = plant.resolve_one("PSV-101")
    assert psv.object_id == "PSV101"
    assert psv.dexpi_type == "SafetyValveOrFitting"
    assert "relief" in roles_of(psv.obj)


def test_sheet_cache_gives_the_same_plant(tmp_path, monkeypatch):
    src = _make_plant(tmp_path / "plant")
    monkeypatch.setenv("PID_CACHE_DIR", str(tmp_path / "cache"))
    first = load_plant(src)
    assert len(list((tmp_path / "cache").glob("*.pickle"))) == 2
    second = load_plant(src)
    assert len(second.off_page_links) == len(first.off_page_links) == 1
    assert second.resolve_one("PSV-101").object_id == "PSV101"
    assert second.sheets[0].profile_data == first.sheets[0].profile_data


def test_fallback_class_marked_unclassified(tmp_path):
    src = _make_plant(tmp_path)
    s1 = (src / "sheet1.xml").read_text()
    tank = '<Object id="T101" type="Plant/ProcessEquipment.Tank">'
    assert tank in s1
    s1 = s1.replace(tank, tank + '<Data property="acme/unclassified"><String>package_unit</String></Data>', 1)
    (src / "sheet1.xml").write_text(s1)
    t101 = load_plant(src).resolve_one("T-101")
    assert "package" in roles_of(t101.obj) and "vessel" not in roles_of(t101.obj)
    assert "drawn as package_unit" in t101.display_name
