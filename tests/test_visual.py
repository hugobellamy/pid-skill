"""`pid view`: workflow views, flow-ordered layout, the schematic SVG and the annotated drawing."""

import html
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from pidskill.plant import PlantLookupError, load_plant
from pidskill.topology import PlantTopology
from pidskill.values import object_tag
from pidskill.visual import (
    WORKFLOWS,
    build_view,
    drawing_svg,
    html_page,
    item_info,
    kind,
    layout,
    mermaid,
    render,
    schematic_svg,
    write_view,
)

DEMO = Path(__file__).parent / "fixtures" / "demo_plant"
SVG = "{http://www.w3.org/2000/svg}"

CASES = {
    "overview": [],
    "about": ["P-101"],
    "isolate": ["P-101"],
    "path": ["P-101", "E-201"],
    "downstream": ["P-101"],
    "fail": [],
}


@pytest.fixture(scope="module")
def topo():
    return PlantTopology(load_plant(DEMO))


def _keys(svg: str, mark: str) -> set[str]:
    return set(re.findall(rf'class="node [^"]*m-{mark}[^"]*" data-key="([^"]+)"', svg))


def _badges(svg: str) -> list[str]:
    return re.findall(r'<g class="badge"[^>]*><rect[^>]*/><text[^>]*>([^<]*)</text>', svg)


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_every_workflow_draws_valid_svg(topo, workflow):
    v = build_view(topo, workflow, CASES[workflow])
    svg = schematic_svg(topo, v)
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG}svg" and "schematic" in root.get("class")
    drawn = {g.get("data-key") for g in root.iter(f"{SVG}g") if g.get("data-key")}
    assert drawn == set(v.nodes)
    assert root.find(f"{SVG}style") is not None and "prefers-color-scheme:dark" in svg
    assert all(html.escape(t) in svg for t in (v.title, *v.notes))


def test_layout_runs_in_flow_order_with_each_item_in_its_own_place(topo):
    v = build_view(topo, "overview")
    pos = layout(topo, v)
    assert set(pos) == set(v.nodes)
    assert len({(round(x), round(y)) for x, y in pos.values()}) == len(pos)
    at = {object_tag(r.obj): pos[k] for k, r in v.nodes.items() if object_tag(r.obj)}
    assert at["T-101"][0] < at["V-101"][0] < at["P-101"][0] < at["CV-101"][0] < at["FV-101"][0]
    assert at["V-201"][0] < at["E-201"][0] < at["V-202"][0]
    # an instrument sits above and right of an item it signals
    x, y = at["LICSA-101"]
    assert any((x - ox, y - oy) == (38, -52) for ox, oy in (at["T-101"], at["FV-101"]))


def test_symbols_by_kind(topo):
    v = build_view(topo, "overview")
    kinds = {object_tag(r.obj) or k: kind(topo, r) for k, r in v.nodes.items()}
    assert kinds["T-101"] == "vessel" and kinds["P-101"] == "pump" and kinds["E-201"] == "exchanger"
    assert kinds["V-101"] == "valve" and kinds["CV-101"] == "check" and kinds["FV-101"] == "control"
    assert kinds["PSV-101"] == "relief" and kinds["LICSA-101"] == "instrument"
    assert kinds["OPC-1"] == kinds["TO-PRODUCT"] == "offpage"
    svg = schematic_svg(topo, v)
    for k in ("vessel", "pump", "exchanger", "valve", "check", "control", "relief", "offpage", "instrument"):
        assert f"node k-{k}" in svg
    assert 'class="signal"' in svg and 'marker-end="url(#arrow)"' in svg and 'class="edge offpage' in svg
    assert 'class="lnum"' in svg and ">L-101<" in svg
    assert '<text class="itag" y="-1">LICSA</text>' in svg  # instrument bubble: letters over number


def test_overview_badges_and_plant_area(topo):
    v = build_view(topo, "overview")
    svg = schematic_svg(topo, v)
    assert _keys(svg, "relief") == {"S1:PSV101"}
    assert {"NO", "FC", "set 9.5 barg", "NO, CSO", "Z-1"} <= set(_badges(svg))
    assert v.area_codes["S1:T101"] == "Z-1" and v.areas["S1:T101"] == "Z-1: Tank Bund"
    assert "Area Z-1: Tank Bund holds T-101" in v.notes
    tank_rows = dict(item_info(topo, v, v.nodes["S1:T101"])["rows"])
    assert tank_rows["area"] == "Z-1: Tank Bund" and "state" not in tank_rows
    assert "Relief device" in svg  # legend


def test_overview_one_sheet(topo):
    v = build_view(topo, "overview", sheet_id="PID-001")
    assert v.sheet == "S1" and v.title.endswith("(sheet S1)")
    assert v.nodes and all(r.sheet_id == "S1" for r in v.nodes.values())
    assert not any(e.off_page for e in v.edges.values())
    assert "NO, CSO" not in _badges(schematic_svg(topo, v))  # V-202 is on S2


def test_about_shows_neighbours_to_the_first_equipment(topo):
    v = build_view(topo, "about", ["P-101"])
    svg = schematic_svg(topo, v)
    assert _keys(svg, "target") == {"S1:P101"}
    assert {"S1:T101", "S1:V101", "S1:CV101", "S1:FV101"} <= set(v.nodes)
    assert "S2:E201" in v.nodes and "S2:V202" not in v.nodes  # not walked on past the first equipment


def test_isolate_marks(topo):
    v = build_view(topo, "isolate", ["P-101"])
    svg = schematic_svg(topo, v)
    assert _keys(svg, "close") == {"S1:V101", "S2:V201"}
    assert _keys(svg, "target") == {"S1:P101"}
    assert _keys(svg, "passed") == {"S1:CV101", "S1:FV101"}
    assert "Close: V-101 (process), V-201 (process)" in v.notes
    assert "Close to isolate" in svg and "Passed: check or control valve" in svg


def test_path_marks_the_route(topo):
    v = build_view(topo, "path", ["P-101", "E-201"])
    assert all(v.marks[e] == "route" for e in v.edges)
    assert v.marks["S1:P101"] == v.marks["S2:E201"] == "target"
    assert "flow P-101 -> E-201" in v.notes[0]
    svg = schematic_svg(topo, v)
    assert 'class="edge e-route"' in svg and 'class="edge offpage e-route"' in svg
    assert {"S1:CV101", "S1:FV101", "S2:V201"} <= _keys(svg, "route")


def test_downstream_marks(topo):
    v = build_view(topo, "downstream", ["P-101"])
    assert v.marks["S2:E201"] == "reached" and v.marks["S1:P101"] == "target"
    assert "P-101: reaches E-201; lines L-201, L-102" in v.notes
    assert "First equipment reached" in schematic_svg(topo, v)


def test_fail_marks_sections(topo):
    v = build_view(topo, "fail")
    svg = schematic_svg(topo, v)
    assert _keys(svg, "failed") == {"S1:FV101"} and "FC → closed" in _badges(svg)
    assert _keys(svg, "relieved") == {"S1:T101", "S1:P101"}
    assert _keys(svg, "relief") == {"S1:PSV101"}
    assert _keys(svg, "vented") == {"S2:E201"}
    assert "[Blocked in, relieved] P-101, T-101; closed FV-101" in v.notes


def test_bad_requests(topo):
    with pytest.raises(ValueError, match="Unknown view 'tree'"):
        build_view(topo, "tree")
    with pytest.raises(ValueError, match="exactly two"):
        build_view(topo, "path", ["P-101"])
    with pytest.raises(ValueError, match="needs one or more"):
        build_view(topo, "isolate")
    with pytest.raises(PlantLookupError):
        build_view(topo, "about", ["X-999"])
    with pytest.raises(KeyError, match="Unknown sheet"):
        build_view(topo, "overview", sheet_id="S9")


def test_a_hostile_plant_name_stays_text():
    plant = load_plant(DEMO)
    plant.name = 'Unit <1> & "two"'
    topo = PlantTopology(plant)
    svg = schematic_svg(topo, build_view(topo, "isolate", ["P-101"]))
    root = ET.fromstring(svg)
    assert root.find(f"{SVG}text").text.startswith('Unit <1> & "two"')


# --- drawing: the sheet's own DEXPI Diagram, marked ---------------------------------------------------------


def _routes(svg: str) -> dict[str, str]:
    return dict(re.findall(r'<polyline class="e-route" points="([^"]+)"[^>]*data-edge="([^"]+)"', svg))


def test_drawing_isolate_on_the_sheet_as_drawn(topo):
    # Default (no sheet_id) stacks every drawn sheet the view touches
    v = build_view(topo, "isolate", ["P-101"])
    svg = drawing_svg(topo, v)
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG}svg" and "drawing" in root.get("class")
    assert '<g id="S1-P101" class="representation-group" data-key="S1:P101"' in svg
    assert '<g id="S2-V201" class="representation-group" data-key="S2:V201"' in svg
    assert _keys(svg, "target") == {"S1:P101"} and _keys(svg, "close") == {"S1:V101", "S2:V201"}
    assert "Close to isolate" in svg and "Asked about" in svg  # legend
    assert "Sheets S1, S2 as drawn (their DEXPI diagrams, rendered by pyDEXPI)." in v.notes
    assert not any(n.startswith("Marked on other sheets:") for n in v.notes)

    # Explicit single sheet stays single-sheet and notes off-sheet marks
    v1 = build_view(topo, "isolate", ["P-101"])
    svg1 = drawing_svg(topo, v1, "S1")
    ET.fromstring(svg1)
    assert '<g id="P101" class="representation-group" data-key="S1:P101"' in svg1
    assert _keys(svg1, "target") == {"S1:P101"} and _keys(svg1, "close") == {"S1:V101"}
    assert "Sheet S1 as drawn (its DEXPI diagram, rendered by pyDEXPI)." in v1.notes
    assert "Marked on other sheets: V-201 (S2)" in v1.notes


def test_drawing_layer_classes_state_badges_and_legend(topo):
    v = build_view(topo, "overview")
    svg = drawing_svg(topo, v)
    root = ET.fromstring(svg)

    def by_class(name: str) -> list[ET.Element]:
        return [el for el in root.iter() if name in (el.get("class") or "").split()]

    # Instruments and signal lines carry layer classes for the instruments tick box
    inst_ids = {el.get("id") for el in by_class("k-instrument")}
    sig_ids = {el.get("id") for el in by_class("signal")}
    assert {"S1-PIF101", "S1-PSG101", "S1-AS101", "S1-CA101", "S2-PIF201"} <= inst_ids
    assert {"S1-MLF101", "S1-SCF101"} <= sig_ids

    # DEXPI line-number labels carry lnum for the line numbers tick box
    lnums = by_class("lnum")
    assert lnums and any("DN 50-L-101-CS-150" in "".join(el.itertext()) for el in lnums)

    # Valve & relief pills use .badge; legend examples use .pill so states toggle leaves the legend alone
    badge_texts = {"".join(el.itertext()) for el in by_class("badge")}
    assert {"NO", "FC", "set 9.5 barg", "NO, CSO"} <= badge_texts
    legends = by_class("legend")
    assert len(legends) == 1
    assert any("Valve state badges:" in "".join(el.itertext()) for el in legends)
    assert len(by_class("pill")) == 5

    # Element IDs stay unique across stacked sheets
    ids = [el.get("id") for el in root.iter() if el.get("id")]
    assert len(ids) == len(set(ids))


def test_drawing_custom_label_line_numbers_and_inline_instrument_not_hidden():
    from pydexpi.pydexpi_classes import pydexpi_classes as pc
    from pydexpi.pydexpi_classes.core import diagram as dg

    plant = load_plant(DEMO)
    s1 = plant.sheet("S1")
    # Reuse valid stroke / text elements already on the sheet to build synthetic diagram elements
    sample_pl = next(
        el
        for g in s1.model.diagram.groups
        for cg in getattr(g, "groups", None) or []
        for el in getattr(cg, "elements", None) or []
        if isinstance(el, dg.PolyLine)
    )
    sample_txt = next(
        el
        for g in s1.model.diagram.groups
        for cg in getattr(g, "groups", None) or []
        for el in getattr(cg, "elements", None) or []
        if isinstance(el, dg.Text)
    )
    ime = pc.FlowMeasuringElement(id="FE101")
    s1.model.diagram.groups.append(
        dg.RepresentationGroup(
            id="G_FE101",
            represents=ime,
            groups=[
                dg.Static(
                    id="ST_FE101",
                    elements=[
                        sample_pl.model_copy(
                            update={"id": "PL_FE", "points": [dg.Point(x=120, y=172), dg.Point(x=125, y=172)]}
                        )
                    ],
                )
            ],
        )
    )
    s1.model.diagram.groups.append(
        pc.CustomLabel(
            id="CL_LNUM",
            elements=[
                sample_txt.model_copy(
                    update={"id": "T_LNUM", "text": 'N2-1/4"-PP-001', "position": dg.Point(x=150, y=150)}
                )
            ],
        )
    )
    topo = PlantTopology(plant)
    svg = drawing_svg(topo, build_view(topo, "overview"), "S1")
    root = ET.fromstring(svg)

    fe_el = next(el for el in root.iter() if el.get("id") == "FE101")
    assert "k-instrument" not in (fe_el.get("class") or "").split()

    lnum_texts = [el.text for el in root.iter(f"{SVG}text") if "lnum" in (el.get("class") or "").split()]
    assert 'N2-1/4"-PP-001' in lnum_texts
    # Title block and notes in CustomLabel must NOT be tagged as line numbers
    assert "Two-Sheet Demo Plant" not in lnum_texts


def test_plant_area_code_fc_does_not_leak_into_state():
    from pydexpi.pydexpi_classes import pydexpi_classes as pc

    plant = load_plant(DEMO)
    s1 = plant.sheet("S1")
    z1 = next(o for o in s1.objects() if isinstance(o, pc.PlantArea))
    z1.plantAreaIdentificationCode = "FC"
    z1.plantAreaName = "Fume Cupboard"
    topo = PlantTopology(plant)
    v = build_view(topo, "overview")
    rows = dict(item_info(topo, v, v.nodes["S1:T101"])["rows"])
    assert "state" not in rows
    assert rows["area"] == "FC: Fume Cupboard"
    # Drawing state badges only reflect valve/relief states, never plant area codes
    assert "T-101 FC" not in drawing_svg(topo, v, "S1")


def test_html_drawing_multi_sheet_and_offpage_partners(topo):
    v = build_view(topo, "overview")
    page = render(topo, v, "html", "drawing")
    data = _data(page)
    assert [s["id"] for s in data["sheets"]] == ["S1", "S2"]
    assert data["partners"]["S1:OPC1_OUT"] == "S2:OPC1_IN"
    assert data["partners"]["S2:OPC1_IN"] == "S1:OPC1_OUT"
    assert data["boxes"]["S1:OPC1_OUT"][1] < 297
    assert data["boxes"]["S2:OPC1_IN"][1] > 297
    assert "#stage > svg" in page
    assert "data.sheets.length > 1" in page


def test_drawing_halo_hugs_the_symbol(topo):
    svg = drawing_svg(topo, build_view(topo, "isolate", ["P-101"]))
    halo = re.search(
        r'<g class="node m-target" data-key="S1:P101"><rect class="halo"[^>]* x="([\d.]+)" y="([\d.]+)" '
        r'width="([\d.]+)" height="([\d.]+)"',
        svg,
    )
    x, y, w, h = map(float, halo.groups())
    assert 170 < x < 176 and 157 < y < 163 and w < 30 and h < 30  # the pump at 176-194, 163-181; not (0,0)


def test_drawing_route_follows_the_drawn_pipes(topo):
    v = build_view(topo, "path", ["P-101", "E-201"])
    s1 = _routes(drawing_svg(topo, v, "S1"))
    assert s1 == {
        "196.00,172.00 213.00,172.00": "S1:PIPE102A",
        "223.00,172.00 257.00,172.00": "S1:PIPE102B",
        "267.00,172.00 330.00,172.00": "S1:PIPE102C",
    }
    v = build_view(topo, "path", ["P-101", "E-201"])
    svg = drawing_svg(topo, v, "S2")
    assert set(_routes(svg).values()) == {"S2:PIPE201A", "S2:PIPE201B"}
    assert _keys(svg, "target") == {"S2:E201"} and _keys(svg, "route") == {"S2:V201", "S2:OPC1_IN"}
    assert any(n.startswith("Marked on other sheets: P-101 (S1)") for n in v.notes)


def test_drawing_fail(topo):
    svg = drawing_svg(topo, build_view(topo, "fail"), "S1")
    ET.fromstring(svg)
    assert _keys(svg, "failed") == {"S1:FV101"}
    assert _keys(svg, "relieved") == {"S1:T101", "S1:P101"}
    assert _keys(svg, "relief") == {"S1:PSV101"}
    assert "FV-101 FC → closed" in svg  # callout: tag and badge


def test_drawing_needs_diagram_geometry():
    plant = load_plant(DEMO)
    plant.sheet("S1").model.diagram = None
    topo = PlantTopology(plant)
    with pytest.raises(ValueError, match="Sheet S1 has no DEXPI Diagram geometry"):
        drawing_svg(topo, build_view(topo, "isolate", ["P-101"]))


# --- HTML page, Mermaid, render and write_view --------------------------------------------------------------


def _data(page: str) -> dict:
    return json.loads(
        re.search(r'<script id="view-data" type="application/json">(.*?)</script>', page, re.S)[1]
    )


def test_html_page_carries_an_inspector_per_item(topo):
    v = build_view(topo, "isolate", ["P-101"])
    page = html_page(topo, v, schematic_svg(topo, v))
    assert page.count("<svg") == 1 and "{{" not in page and "evidence" not in page
    data = _data(page)
    assert set(data["items"]) == set(v.nodes) and data["notes"] == v.notes
    pump = data["items"]["S1:P101"]
    assert pump["title"] == "P-101" and pump["key"] == "S1:P101"
    rows = dict(pump["rows"])
    assert rows["class"] == type(v.nodes["S1:P101"].obj).__name__ and rows["in this view"] == "Asked about"
    assert rows["sheet"].startswith("S1") and "lines" in rows
    assert dict(item_info(topo, v, v.nodes["S1:V101"])["rows"])["in this view"] == "Close to isolate"


def test_mermaid_flowchart(topo):
    v = build_view(topo, "isolate", ["P-101"])
    mmd = mermaid(topo, v)
    assert mmd.startswith(f"---\ntitle: {json.dumps(v.title)}\n---\nflowchart LR\n")
    assert len(re.findall(r"^  n\d+ [-.]", mmd, re.M)) >= len(v.edges)
    assert "classDef close" in mmd and "classDef target" in mmd
    assert all(f"%% {n}" in mmd for n in v.notes)


def test_render_modes(topo):
    v = build_view(topo, "isolate", ["P-101"])
    assert "drawing" in ET.fromstring(render(topo, v, "svg")).get("class")  # S1 has Diagram geometry
    v = build_view(topo, "isolate", ["P-101"])
    assert "schematic" in ET.fromstring(render(topo, v, "svg", "schematic")).get("class")
    v = build_view(topo, "isolate", ["P-101"])
    assert "drawing" in ET.fromstring(render(topo, v, "svg", "drawing")).get("class")
    page = render(topo, build_view(topo, "fail"), "html", "drawing")
    assert 'class="pidview drawing"' in page and set(_data(page)["items"])
    with pytest.raises(ValueError, match="Unknown mode"):
        render(topo, v, "svg", "scan")
    with pytest.raises(ValueError, match="schematic only"):
        render(topo, v, "mmd", "drawing")


def test_render_auto_falls_back_to_the_schematic_without_geometry():
    plant = load_plant(DEMO)
    for s in plant.sheets:
        s.model.diagram = None
    topo = PlantTopology(plant)
    v = build_view(topo, "isolate", ["P-101"])
    assert "schematic" in ET.fromstring(render(topo, v, "svg")).get("class")
    with pytest.raises(ValueError, match="no DEXPI Diagram geometry"):
        render(topo, v, "svg", "drawing")


def test_write_view(topo, tmp_path):
    assert write_view(topo, "fail", []).startswith("---\ntitle: ")
    for ext in ("svg", "html", "mmd"):
        out = tmp_path / "sub" / f"v.{ext}"
        assert write_view(topo, "path", ["P-101", "E-201"], str(out)) == str(out)
        text = out.read_text(encoding="utf-8")
        assert {"svg": "<svg", "html": "<!doctype html>", "mmd": "flowchart LR"}[ext] in text
    svg = tmp_path / "s1.svg"
    write_view(topo, "overview", [], str(svg), sheet="S1", mode="schematic")
    assert "schematic" in ET.fromstring(svg.read_text()).get("class")
    with pytest.raises(ValueError, match="Unsupported view extension '.png'"):
        write_view(topo, "overview", [], str(tmp_path / "x.png"))
    assert not (tmp_path / "x.png").exists()


def test_a_plant_name_cannot_break_the_page_or_the_front_matter():
    plant = load_plant(DEMO)
    plant.name = 'Unit 1: <!--{{SVG}}</script> "x"'
    topo = PlantTopology(plant)
    v = build_view(topo, "isolate", ["P-101"])
    page = render(topo, v, "html", "schematic")
    assert page.count("<svg") == 1  # the title's "{{SVG}}" is left as text, not filled with the drawing
    assert "<!--" not in page and "&lt;!--{{SVG}}&lt;/script&gt;" in page
    blob = re.search(r'<script id="view-data" type="application/json">(.*?)</script>', page, re.S)[1]
    assert "<" not in blob and json.loads(blob)["title"] == v.title
    title = render(topo, v, "mmd").split("\n")[1]
    assert title.startswith('title: "') and json.loads(title.removeprefix("title: ")) == v.title
