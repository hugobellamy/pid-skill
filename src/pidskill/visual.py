"""Workflow views of a plant (`pid view`): what to show and mark, drawn two ways.

- **schematic**: a flow-ordered diagram generated from the topology, so it works on any DEXPI file.
- **drawing**: the sheet as drawn (its DEXPI `Diagram`, rendered by pyDEXPI's `DrawDiagram`), with the marked
  items haloed, tagged and explained in a legend.
"""

from __future__ import annotations

import html
import json
import math
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree
from pydexpi.exports.svg_export import DrawDiagram
from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.core import diagram as dg

from pidskill.isolation import isolation, not_isolation
from pidskill.neighbours import describe
from pidskill.plant import ItemRef, Sheet
from pidskill.routes import Route, downstream, fail_scenario, paths
from pidskill.states import is_closed, valve_state
from pidskill.topology import OpenEnd, PipeEdge, PlantTopology
from pidskill.values import clean_value, fmt_quantity, mls_text, object_tag

WORKFLOWS = ("overview", "about", "isolate", "path", "downstream", "fail")
MODES = ("auto", "schematic", "drawing")
Box = tuple[float, float, float, float]

# mark -> (colour, legend text). Mid-tone colours that read on white and on dark paper alike.
MARKS = {
    "target": ("#2563eb", "Asked about"),
    "route": ("#2563eb", "Route / flow path"),
    "close": ("#dc2626", "Close to isolate"),
    "passed": ("#8b95a5", "Passed: check or control valve, no isolation"),
    "trapped": ("#d97706", "Trapped inside the isolation"),
    "relief": ("#16a34a", "Relief device"),
    "open": ("#7c3aed", "Open end or boundary"),
    "reached": ("#0d9488", "First equipment reached"),
    "stop": ("#dc2626", "Normally closed: stops the flow"),
    "against": ("#d97706", "Against a check valve: not followed"),
    "failed": ("#ea580c", "Moves to its fail position"),
    "blocked": ("#dc2626", "Blocked in with no relief"),
    "relieved": ("#16a34a", "Blocked in, relieved"),
    "vented": ("#0284c7", "Closed in but open to a boundary"),
}


@dataclass
class View:
    """What to draw: items, pipe connections, instrument signals, and the marks that carry the workflow."""

    title: str
    notes: list[str] = field(default_factory=list)
    nodes: dict[str, ItemRef] = field(default_factory=dict)
    edges: dict[str, PipeEdge] = field(default_factory=dict)
    signals: list[tuple[str, str]] = field(default_factory=list)  # (instrument key, item key)
    marks: dict[str, str] = field(default_factory=dict)  # item key or edge id -> mark
    badges: dict[str, str] = field(default_factory=dict)  # extra state/workflow badge text by item key
    areas: dict[str, str] = field(default_factory=dict)  # plant area display name by item key
    area_codes: dict[str, str] = field(default_factory=dict)  # short area code by item key (for schematics)
    sheet: str | None = None
    regions: list[dict] = field(default_factory=list)  # sheet regions in rendered drawing coordinates
    boxes: dict[str, list[float]] = field(default_factory=dict)  # item boxes in rendered SVG coordinates


# --- building views ---------------------------------------------------------------------------------------


def _tag(ref: ItemRef) -> str:
    if isinstance(ref.obj, pc.PipeOffPageConnector):
        return clean_value(ref.obj.pipeConnectorNumber) or object_tag(ref.obj) or "off-page"
    return object_tag(ref.obj) or ("open end" if isinstance(ref.obj, OpenEnd) else "")


def _tags(refs) -> str:
    return ", ".join(sorted({_tag(r) or r.object_id for r in refs})) or "none"


def _add(v: View, e: PipeEdge) -> None:
    v.edges[e.edge_id] = e
    v.nodes.setdefault(e.source.qualified_key, e.source)
    v.nodes.setdefault(e.target.qualified_key, e.target)


def _mark(v: View, ref: ItemRef, mark: str) -> None:
    v.nodes.setdefault(ref.qualified_key, ref)
    v.marks.setdefault(ref.qualified_key, mark)


def _show_route(v: View, r: Route, mark: str | None = "route") -> None:
    """A route's connections; with a mark, its connections and the tagged items on the way are marked."""
    for e in r.edges:
        _add(v, e)
        if mark:
            v.marks[e.edge_id] = mark
    for n in r.nodes if mark else ():
        if object_tag(n.obj):
            _mark(v, n, mark)


def _route_to(topo: PlantTopology, v: View, a: ItemRef, b: ItemRef, mark: str | None = "route") -> None:
    """The first route from a to b that passes no normally closed valve on the way."""
    if routes := paths(topo, a, b):
        ok = [r for r in routes if not any(is_closed(topo, n) for n in r.nodes)]
        _show_route(v, (ok or routes)[0], mark)


def _region(topo: PlantTopology, v: View, starts: list[ItemRef], stop, limit: int = 400) -> None:
    """Every connection reached from the starts, not walking on past items where `stop(ref)` holds."""
    seen = {s.qualified_key for s in starts}
    queue = deque(seen)
    while queue and len(v.edges) < limit:
        key = queue.popleft()
        for e in topo.adj.get(key, ()):
            _add(v, e)
            o = e.other(key)
            if o.qualified_key not in seen:
                seen.add(o.qualified_key)
                if not stop(o):
                    queue.append(o.qualified_key)


def _add_instruments(topo: PlantTopology, v: View) -> None:
    for key in list(v.nodes):
        for inst in topo.instruments_for_item.get(key, ()):
            v.nodes.setdefault(inst.qualified_key, inst)
            v.signals.append((inst.qualified_key, key))


def _area_code(area) -> str:
    return clean_value(getattr(area.ref.obj, "plantAreaIdentificationCode", None)) or area.name


def build_view(
    topo: PlantTopology,
    workflow: str = "overview",
    refs: list[str] | None = None,
    *,
    sheet_id: str | None = None,
) -> View:
    """The view for one workflow; `refs` are tags or ids as the other `pid` commands take them."""
    plant = topo.plant
    if workflow not in WORKFLOWS:
        raise ValueError(f"Unknown view {workflow!r}: use one of {', '.join(WORKFLOWS)}.")
    targets = [plant.resolve_one(q) for q in refs or []]
    if workflow in ("about", "isolate", "downstream") and not targets:
        raise ValueError(f"view {workflow} needs one or more items.")
    sheet_id = plant.sheet(sheet_id).id if sheet_id else None
    names = ", ".join(_tag(t) or t.object_id for t in targets)
    v = View(title=f"{plant.name} - {workflow} {names}".strip(), sheet=sheet_id)
    for t in targets:
        _mark(v, t, "target")

    if workflow in ("overview", "fail"):
        for e in topo.pipe_edges:
            if sheet_id is None or (e.sheet_id == sheet_id and not e.off_page):
                _add(v, e)
        for eq in topo.list_by_type("equipment", sheet_id=sheet_id):
            v.nodes.setdefault(eq.qualified_key, eq)
        v.title += f" (sheet {sheet_id})" if sheet_id else ""
    if workflow == "overview":
        for ref in v.nodes.values():
            if "relief" in topo.roles(ref) or isinstance(ref.obj, OpenEnd):
                v.marks[ref.qualified_key] = "relief" if "relief" in topo.roles(ref) else "open"
        for area in topo.plant_areas():
            members = [r for r in area.members if r.qualified_key in v.nodes]
            if members:
                v.notes.append(f"Area {area.name} holds {_tags(members)}")
                code = _area_code(area)
                v.areas.update({r.qualified_key: area.name for r in members})
                v.area_codes.update({r.qualified_key: code for r in members})
        _add_instruments(topo, v)
    elif workflow == "about":
        ends = {"equipment", "relief"}
        for t in targets:
            k = t.qualified_key
            _region(topo, v, [t], lambda r, k=k: r.qualified_key != k and bool(topo.roles(r) & ends), 120)
            info = topo.instruments.get(k)
            for item, _ in (*info.senses, *info.actuates) if info else ():
                v.nodes.setdefault(item.qualified_key, item)
                v.signals.append((k, item.qualified_key))
        _add_instruments(topo, v)
        v.notes.append("Neighbours up to the first equipment or relief device on each route.")
    elif workflow == "isolate":
        res = isolation(topo, targets)
        cut = {b.valve.qualified_key for b in res["boundary"]}
        cut |= {r.qualified_key for r in (*res["relief"], *res["open_ends"])}
        _region(topo, v, targets, lambda r: r.qualified_key in cut)
        for b in res["boundary"]:
            _mark(v, b.valve, "close")
            for e in topo.adj.get(b.valve.qualified_key, ()):  # one step past each valve, for context
                _add(v, e)
        for key, mark in (("trapped", "trapped"), ("relief", "relief"), ("open_ends", "open")):
            for r in res[key]:
                _mark(v, r, mark)
        for ref in list(v.nodes.values()):
            if "valve" in topo.roles(ref) and ref.qualified_key not in cut and not_isolation(topo, ref):
                _mark(v, ref, "passed")
        close = ", ".join(f"{_tag(b.valve)} ({b.branch})" for b in res["boundary"])
        v.notes.append(f"Close: {close or 'nothing found'}")
        if res["trapped"] or res["open_ends"]:
            v.notes.append(f"Trapped: {_tags(res['trapped'])}; open ends: {_tags(res['open_ends'])}")
    elif workflow == "path":
        if len(targets) != 2:
            raise ValueError("view path takes exactly two items: A B.")
        a, b = targets
        if not (routes := paths(topo, a, b)):
            raise ValueError(f"No piping route from {_tag(a)} to {_tag(b)}.")
        flows = {"a->b": f"flow {_tag(a)} -> {_tag(b)}", "b->a": f"flow {_tag(b)} -> {_tag(a)}"}
        for i, r in enumerate(routes, 1):
            _show_route(v, r)
            named = [describe(topo, n) for n in r.nodes if object_tag(n.obj)]
            v.notes.append(f"{i}. {' -> '.join([_tag(a), *named, _tag(b)])}  [{flows.get(r.flow, '')}]")
    elif workflow == "downstream":
        for x in targets:
            res = downstream(topo, x)
            for r, _ in res["reached"]:
                _route_to(topo, v, x, r)
                _mark(v, r, "reached")
            for r in res["stopped_at"]:
                _route_to(topo, v, x, r)
                _mark(v, r, "stop")
            for r in res["against"]:
                _route_to(topo, v, x, r, None)
                _mark(v, r, "against")
            stopped = f"; stopped at {_tags(res['stopped_at'])}" if res["stopped_at"] else ""
            reached = _tags(r for r, _ in res["reached"])
            v.notes.append(f"{_tag(x)}: reaches {reached}; lines {', '.join(res['lines']) or '-'}{stopped}")
    elif workflow == "fail":
        r = fail_scenario(topo)
        v.notes.append("Loss of instrument air / power: actuated valves go to their fail positions.")
        for k in r["changed"]:
            if k in v.nodes:
                v.marks[k] = "failed"
                v.badges[k] = "→ " + ("closed" if r["failed"][k] else "open")
        rank = {"blocked": 0, "relieved": 1, "vented": 2}
        for s in r["sections"]:
            flag = "vented" if s["open"] else "relieved" if s["relief"] else "blocked"
            for k in (i.qualified_key for i in s["items"]):
                if k in v.nodes and rank.get(v.marks.get(k, ""), 9) > rank[flag]:
                    v.marks[k] = flag
            v.marks.update({x.qualified_key: "relief" for x in s["relief"] if x.qualified_key in v.nodes})
            v.notes.append(f"[{MARKS[flag][1]}] {_tags(s['items'])}; closed {_tags(s['closed_by_failure'])}")
    return v


# --- describing items -------------------------------------------------------------------------------------

_ROLE_KIND = {"check_valve": "check", "control_valve": "control", "mover": "pump"}
_ROLE_ORDER = ("relief", "check_valve", "control_valve", "valve", "mover", "exchanger", "vessel", "equipment")


def kind(topo: PlantTopology, ref: ItemRef) -> str:
    """The symbol an item is drawn with."""
    obj, roles = ref.obj, topo.roles(ref)
    if isinstance(obj, OpenEnd):
        return "end"
    if isinstance(obj, pc.PipeOffPageConnector):
        return "offpage"
    if roles & {"instrument", "loop"} or isinstance(obj, pc.ProcessSignalGeneratingFunction):
        return "instrument"
    role = next((r for r in _ROLE_ORDER if r in roles), "node")
    return _ROLE_KIND.get(role, role)


def badge(topo: PlantTopology, v: View, ref: ItemRef) -> str:
    """Valve state (NO, NC, CSO, FC ...), a relief device's set pressure, and the view's own badge."""
    roles = topo.roles(ref)
    bits = [valve_state(topo, ref)] if roles & {"valve", "relief"} else []
    if "relief" in roles:
        ov = topo.plant.override_for(ref)
        pset = fmt_quantity(getattr(ref.obj, "setPressureHigh", None))
        pset = pset or (ov.set_pressure.format() if ov and ov.set_pressure else None)
        bits.append(f"set {pset}" if pset else "")
    bits.append(v.badges.get(ref.qualified_key, ""))
    return " ".join(b for b in bits if b)


def _attr_text(val) -> str | None:
    if hasattr(val, "singleLanguageStrings"):
        return mls_text(val)
    if hasattr(val, "unit") and hasattr(val, "value"):
        return fmt_quantity(val)
    val = clean_value(val)
    if isinstance(val, (str, int, float)) and not isinstance(val, bool):
        return str(val)
    return str(val.value) if isinstance(getattr(val, "value", None), str) else None  # an enum


def item_info(topo: PlantTopology, v: View, ref: ItemRef) -> dict:
    """Inspector rows for one item: class, sheet, state, area, attributes, lines, instruments, notes."""
    plant, key = topo.plant, ref.qualified_key
    sheet = plant.sheet(ref.sheet_id)
    rows = [["class", type(ref.obj).__name__], ["sheet", f"{sheet.id} {sheet.drawing_number or ''}".strip()]]
    if key in v.marks:
        rows.append(["in this view", MARKS[v.marks[key]][1]])
    if b := badge(topo, v, ref):
        rows.append(["state", b])
    if area := v.areas.get(key):
        rows.append(["area", area])
    for name in type(ref.obj).model_fields:
        if name not in ("id", "uri") and (text := _attr_text(getattr(ref.obj, name, None))):
            rows.append([name, text])
    lines = {
        f"{e.line_number} {e.nominal_size or ''}".strip() for e in topo.adj.get(key, ()) if e.line_number
    }
    if lines:
        rows.append(["lines", ", ".join(sorted(lines))])
    if inst := topo.instruments_for_item.get(key):
        rows.append(["instruments", _tags(inst)])
    if ov := plant.override_for(ref):
        for k, val in ov.model_dump(exclude_defaults=True).items():
            rows.append([k, json.dumps(val) if isinstance(val, (dict, list)) else str(val)])
    rows += [[b.kind, b.text] for b in topo.notes_for_item.get(key, ())]
    return {"title": _tag(ref) or type(ref.obj).__name__, "key": key, "rows": rows}


# --- SVG helpers --------------------------------------------------------------------------------------------


def _esc(s: str) -> str:
    return html.escape(s, quote=True)


def _el(tag: str, inner: str | None = None, **attrs) -> str:
    """An SVG element; `class_` -> class, `data_key` -> data-key; floats to 2 places."""
    a = "".join(
        f' {k.rstrip("_").replace("_", "-")}="{f"{val:.2f}" if isinstance(val, float) else _esc(str(val))}"'
        for k, val in attrs.items()
        if val is not None
    )
    return f"<{tag}{a}/>" if inner is None else f"<{tag}{a}>{inner}</{tag}>"


def _rect(box: Box, pad: float = 0.0, **attrs) -> str:
    x0, y0, x1, y1 = box
    return _el("rect", **attrs, x=x0 - pad, y=y0 - pad, width=x1 - x0 + 2 * pad, height=y1 - y0 + 2 * pad)


STYLE = """
.pidview{--ink:#1f2937;--paper:#fff;--muted:#6b7280;--pipe:#4b5563;--halo:.14;
 font-family:ui-sans-serif,system-ui,-apple-system,'Segoe UI',sans-serif}
@media (prefers-color-scheme:dark){
 .pidview{--ink:#e5e7eb;--paper:#111827;--muted:#9ca3af;--pipe:#9ca3af;--halo:.24}}
.pidview .paper{fill:var(--paper)} .pidview .page{fill:var(--bg,var(--paper))}
.pidview .node,.pidview.drawing [data-key]{cursor:pointer}
.pidview.schematic text{fill:var(--ink)}
.pidview.schematic .s{fill:var(--paper);stroke:var(--ink);stroke-width:1.6}
.pidview.schematic .f{fill:var(--ink)}
.pidview.schematic .edge{fill:none;stroke:var(--pipe);stroke-width:1.6}
.pidview.schematic .offpage{stroke-dasharray:6 4}
.pidview.schematic .signal{fill:none;stroke:var(--muted);stroke-width:1;stroke-dasharray:3 3}
.pidview.schematic .tag{font-size:11px;font-weight:600;text-anchor:middle}
.pidview.schematic .itag{font-size:8px;text-anchor:middle}
.pidview.schematic .lnum{font-size:9px;fill:var(--muted);font-family:ui-monospace,Menlo,monospace}
.pidview.schematic .badge rect{fill:var(--paper);stroke:var(--muted);stroke-width:.8}
.pidview.schematic .badge text{font-size:9px}
.pidview.schematic .title{font-size:17px;font-weight:700}
.pidview.schematic .note{font-size:12px;fill:var(--muted)}
.pidview.schematic .legend text{font-size:11px}
.pidview.drawing .legend text,.pidview.drawing .title{fill:var(--ink)}
.pidview.drawing .badge rect,.pidview.drawing .pill rect{fill:#fff;fill-opacity:.88}
.pidview.drawing .badge text,.pidview.drawing .pill text{font-weight:600}
""" + "".join(
    f".pidview .m-{m} .halo{{stroke:{c};fill:{c};fill-opacity:var(--halo);stroke-width:2.5}}"
    f".pidview .e-{m}{{stroke:{c};stroke-width:3.5}}\n"
    for m, (c, _) in MARKS.items()
)


def _legend(marks: list[str], x: float, y: float, scale: float = 1.0) -> str:
    rows = [_el("rect", class_="paper", x=-8, y=-16, width=300, height=len(marks) * 20 + 22, rx=6,
                style="stroke:var(--muted);stroke-width:.8")]  # fmt: skip
    for i, m in enumerate(marks):
        c, label = MARKS[m]
        rows.append(_el("rect", x=0, y=i * 20 - 6, width=18, height=12, rx=3, fill=c, fill_opacity=".35",
                        stroke=c, stroke_width=2) + _el("text", _esc(label), x=26, y=i * 20 + 4))  # fmt: skip
    return _el(
        "g", "".join(rows), class_="legend", transform=f"translate({x:.2f},{y:.2f}) scale({scale:.3f})"
    )


def _svg_root(cls: str, viewbox: str, w: float, h: float, body: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" class="pidview {cls}" viewBox="{viewbox}" width="{w:.0f}" '
        f'height="{h:.0f}"><style>{STYLE}</style>\n{body}\n</svg>\n'
    )


# --- schematic: layout and SVG ------------------------------------------------------------------------------

DX, DY = 150, 130
# half width, half height, and the symbol's SVG centred on 0,0
_BOWTIE = '<path class="s" d="M-13,-8 L13,8 L13,-8 L-13,8 Z"/>'
SYMBOLS = {
    "vessel": (20, 30, '<rect class="s" x="-20" y="-30" width="40" height="60" rx="18"/>'),
    "pump": (20, 20, '<circle class="s" r="20"/><path class="s" d="M-7,-12 L13,0 L-7,12 Z"/>'),
    "exchanger": (20, 20, '<circle class="s" r="20"/><path class="s" d="M-20,0 L-10,-9 L0,9 L10,-9 L20,0"/>'),
    "equipment": (26, 20, '<rect class="s" x="-26" y="-20" width="52" height="40" rx="4"/>'),
    "valve": (13, 8, _BOWTIE),
    "check": (13, 8, _BOWTIE + '<path class="f" d="M-13,-8 L0,0 L-13,8 Z"/>'),
    "control": (13, 20, _BOWTIE + '<path class="s" d="M0,0 V-12 M-9,-12 A9,9 0 0 1 9,-12 Z"/>'),
    "relief": (
        13,
        22,
        '<path class="s" d="M-13,-8 L0,0 L-13,8 Z M-8,-13 L0,0 L8,-13 Z'
        ' M0,-13 l5,-2 l-10,-3 l10,-3 l-5,-2"/>',
    ),  # fmt: skip
    "offpage": (20, 11, '<path class="s" d="M-20,-11 H8 L20,0 L8,11 H-20 Z"/>'),
    "instrument": (16, 16, '<circle class="s" r="16"/>'),
    "end": (5, 5, '<circle class="s" r="5"/>'),
    "node": (3, 3, '<circle class="f" r="3"/>'),
}


def _flow(e: PipeEdge) -> tuple[str, str]:
    a, b = e.source.qualified_key, e.target.qualified_key
    return (b, a) if e.direction == "reverse" else (a, b)


def _layers(nodes: list[str], succ: dict[str, list[str]]) -> dict[str, int]:
    """Longest-path layers over the flow graph with the back edges of cycles dropped; a source is pulled up
    next to its first successor, so a supply sits beside what it feeds."""
    state: dict[str, int] = {}
    order: list[str] = []
    dag: dict[str, list[str]] = {n: [] for n in nodes}
    for root in nodes:
        if root in state:
            continue
        state[root], stack = 1, [(root, iter(succ.get(root, ())))]
        while stack:  # iterative DFS: 1 on the stack, 2 done
            u, it = stack[-1]
            if (w := next(it, None)) is None:
                state[u] = 2
                order.append(stack.pop()[0])
            elif state.get(w) != 1:
                dag[u].append(w)
                if w not in state:
                    state[w] = 1
                    stack.append((w, iter(succ.get(w, ()))))
    layer, has_pred = dict.fromkeys(nodes, 0), set()
    for u in reversed(order):
        for w in dag[u]:
            layer[w] = max(layer[w], layer[u] + 1)
            has_pred.add(w)
    for u in order:
        if u not in has_pred and dag[u]:
            layer[u] = min(layer[w] for w in dag[u]) - 1
    return layer


def _components(nodes: list[str], nbr: dict[str, set[str]]) -> list[list[str]]:
    """Connected groups in first-seen order, each in the nodes' own order: one BFS, O(N + E)."""
    comp_of: dict[str, int] = {}
    groups: list[list[str]] = []
    for root in nodes:
        if root in comp_of:
            continue
        comp_of[root], queue = len(groups), deque([root])
        while queue:
            for w in nbr[queue.popleft()]:
                if w not in comp_of:
                    comp_of[w] = len(groups)
                    queue.append(w)
        groups.append([])
    for n in nodes:
        groups[comp_of[n]].append(n)
    return groups


def layout(topo: PlantTopology, v: View) -> dict[str, tuple[float, float]]:
    """Each connected group laid out left to right in flow order (barycentre-ordered columns), groups
    stacked downwards; instruments sit above and right of the item they measure or act on."""
    insts = {k for k, r in v.nodes.items() if kind(topo, r) == "instrument"}
    nodes = [k for k in v.nodes if k not in insts]
    succ: dict[str, list[str]] = {}
    nbr: dict[str, set[str]] = {k: set() for k in nodes}
    for a, b in map(_flow, v.edges.values()):
        if a != b and a in nbr and b in nbr:
            succ.setdefault(a, []).append(b)
            nbr[a].add(b)
            nbr[b].add(a)
    pos: dict[str, tuple[float, float]] = {}
    top = 0.0
    for members in _components(nodes, nbr):
        layer = _layers(members, succ)
        lo = min(layer.values())
        cols: dict[int, list[str]] = {}
        for n in members:
            cols.setdefault(layer[n] - lo, []).append(n)
        rank = {n: float(i) for col in cols.values() for i, n in enumerate(col)}
        for sweep in range(4):  # down, up, down, up
            side = -1 if sweep % 2 == 0 else 1
            for c in sorted(cols, reverse=side > 0):
                for n in cols[c]:
                    if near := [rank[w] for w in nbr[n] if layer[w] - lo == c + side]:
                        rank[n] = sum(near) / len(near)
                cols[c].sort(key=rank.__getitem__)
                rank.update({n: float(i) for i, n in enumerate(cols[c])})
        height = max(map(len, cols.values()))
        for c, col in cols.items():
            for i, n in enumerate(col):
                pos[n] = (80 + c * DX, top + (i + (height - len(col)) / 2 + 0.5) * DY)
        top += height * DY
    partners: dict[str, list[str]] = {}  # instrument -> the items it signals to or from, sent first
    for a, b in v.signals:
        partners.setdefault(a, []).append(b)
    for a, b in v.signals:
        partners.setdefault(b, []).append(a)
    taken: set[tuple[int, int]] = set()
    for k in sorted(insts):
        owner = next((n for n in partners.get(k, ()) if n in pos), None)
        x, y = pos[owner] if owner else (80, -DY / 2)
        x, y = x + 38, y - 52
        while (round(x / 40), round(y / 40)) in taken:
            x += 40
        taken.add((round(x / 40), round(y / 40)))
        pos[k] = (x, y)
    return pos


def _edge_path(p1, p2, w1: float, w2: float) -> tuple[str, tuple[float, float]]:
    """An elbow from the right of one symbol to the left of the next; a loop underneath when it runs back."""
    (x1, y1), (x2, y2) = p1, p2
    if x2 - x1 > w1 + w2 + 10:
        mx = (x1 + w1 + x2 - w2) / 2
        return f"M{x1 + w1:.1f},{y1:.1f} H{mx:.1f} V{y2:.1f} H{x2 - w2:.1f}", (mx, (y1 + y2) / 2)
    yb = max(y1, y2) + DY * 0.42
    return f"M{x1:.1f},{y1:.1f} V{yb:.1f} H{x2:.1f} V{y2:.1f}", ((x1 + x2) / 2, yb)


def schematic_svg(topo: PlantTopology, v: View) -> str:
    """The view as a self-contained SVG: flow-ordered P&ID symbols, marks, badges, signals and a legend."""
    v.regions = []
    v.boxes = {}
    pos = layout(topo, v)
    kinds = {k: kind(topo, r) for k, r in v.nodes.items()}
    xs, ys = [p[0] for p in pos.values()] or [0], [p[1] for p in pos.values()] or [0]
    oy = 110 + 18 * len(v.notes) - min(ys)
    used = [m for m in MARKS if m in v.marks.values()]
    w, h = max(max(xs) + 160, 720), max(ys) + oy + 120 + 20 * len(used)
    out = [
        _el("rect", class_="paper", width=w, height=h),
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="9" markerHeight="9" '
        'markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" '
        'style="fill:var(--pipe)"/></marker></defs>',
        _el("text", _esc(v.title), class_="title", x=24, y=34),
        *(_el("text", _esc(n), class_="note", x=24, y=56 + 18 * i) for i, n in enumerate(v.notes)),
        f'<g transform="translate(0,{oy:.1f})">',
    ]
    labelled: set[str] = set()
    for e in v.edges.values():
        a, b = _flow(e)
        if a == b or a not in pos or b not in pos:
            continue
        d, (lx, ly) = _edge_path(pos[a], pos[b], SYMBOLS[kinds[a]][0], SYMBOLS[kinds[b]][0])
        mark = f" e-{v.marks[e.edge_id]}" if e.edge_id in v.marks else ""
        arrow = None if e.direction == "undirected" else "url(#arrow)"
        cls = f"edge{' offpage' if e.off_page else ''}{mark}"
        out.append(_el("path", class_=cls, d=d, marker_end=arrow, data_edge=e.edge_id))
        if e.line_number and e.line_number not in labelled:
            labelled.add(e.line_number)
            out.append(_el("text", _esc(e.line_number), class_="lnum", x=lx + 4, y=ly - 4))
    for a, b in v.signals:
        if a in pos and b in pos:
            out.append(
                _el("path", class_="signal", d="M{:.1f},{:.1f} L{:.1f},{:.1f}".format(*pos[a], *pos[b]))
            )
    for k, ref in v.nodes.items():
        hw, hh, sym = SYMBOLS[kinds[k]]
        mark, tag = v.marks.get(k), _tag(ref)
        parts = [_rect((-hw, -hh, hw, hh), 7, class_="halo", rx=10) if mark else "", sym]
        if kinds[k] == "instrument":
            letters, _, num = (tag or "?").partition("-")
            parts += [
                _el("text", _esc(letters), class_="itag", y=-1),
                _el("text", _esc(num), class_="itag", y=9),
            ]
        elif tag and kinds[k] != "node":
            parts.append(_el("text", _esc(tag), class_="tag", y=hh + 16))
        bd = badge(topo, v, ref)
        if not bd and not (topo.roles(ref) & {"valve", "relief"}):
            bd = v.area_codes.get(k, "")
        if bd and kinds[k] != "instrument":
            inner = _el("rect", width=6 * len(bd) + 8, height=14, rx=7) + _el("text", _esc(bd), x=4, y=10)
            parts.append(_el("g", inner, class_="badge", transform=f"translate({hw - 4},{-hh - 20})"))
        parts.append(_el("title", _esc(describe(topo, ref))))
        cls = f"node k-{kinds[k]}" + (f" m-{mark}" if mark else "")
        out.append(
            _el(
                "g",
                "".join(parts),
                class_=cls,
                data_key=k,
                transform="translate({:.1f},{:.1f})".format(*pos[k]),
            )
        )
    out.append("</g>")
    if used:
        out.append(_legend(used, 24, h - 20 * len(used) - 20))
    return _svg_root("schematic", f"0 0 {w:.0f} {h:.0f}", w, h, "\n".join(out))


# --- drawing: the sheet(s) as drawn, with layer classes, state badges and workflow marks --------------------

_INSTRUMENT_DRAWING_CLASSES: tuple[type, ...] = (
    pc.ProcessInstrumentationFunction,
    pc.ProcessSignalGeneratingFunction,
    pc.InstrumentationLoopFunction,
    pc.MeasuringSystem,
    pc.MeasuringElement,
    pc.Transmitter,
    pc.SignalOffPageConnector,
    pc.ActuatingFunction,
    pc.ActuatingSystem,
    pc.ActuatingElectricalFunction,
    pc.ActuatingElectricalSystem,
    pc.ControlledActuator,
    pc.Positioner,
    pc.OperatedValveReference,
)
_LINE_LABEL_GROUPS = frozenset({"pipingnetworksystemlabel", "pipingnetworksegmentlabel"})
_FALLBACK_LABEL_GROUPS = frozenset({"customlabel", "label"})
_NON_LINE_OWNERS = (pc.MetaData, pc.Note, pc.PlantArea)
_LINE_NUMBER_RE = re.compile(
    r'^(?:DN\s*\d+[\s-]+[A-Z0-9-]+|[A-Z][A-Z0-9]*-(?:\d+(?:/\d+)?"|\d+MM)-[A-Z0-9]+-\d+[A-Z]?)$'
)
_STATE_COLOURS = (
    (re.compile(r"\b(NC|LC|CSC)\b"), "#b91c1c"),
    (re.compile(r"\bset\b"), "#7c3aed"),
    (re.compile(r"\bthrottled\b"), "#1d4ed8"),
    (re.compile(r"\b(NO|LO|CSO)\b"), "#15803d"),
)
_STATE_LEGEND = (
    ("NO", "normally open"),
    ("NC", "normally closed (LO / LC: locked)"),
    ("throttled", "control or regulating valve"),
    ("FC / FO", "fails closed / open on loss of air or power"),
    ("set", "relief set pressure"),
)


def _state_colour(text: str) -> str:
    return next((c for pat, c in _STATE_COLOURS if pat.search(text)), "#374151")


def _text_width(text: str, size: float, bold: bool = False) -> float:
    """Rough sans-serif width in drawing units; `view.html` refines pill widths with `getBBox()` on load."""
    em = sum(0.3 if c in " ,.:;/()" else 0.67 if c.isupper() or c.isdigit() else 0.55 for c in text)
    return em * size * (1.05 if bold else 1.0)


def _badge_el(text: str, x: float, y: float, u: float, cls: str = "badge") -> etree._Element:
    """A compact state pill with its left edge at `x` and vertical centre at `y` (drawing units)."""
    fs, h, pad = 1.1 * u, 1.6 * u, 0.42 * u
    w = _text_width(text, fs, bold=True) + 2 * pad
    colour = _state_colour(text)
    g = etree.Element("g", {"class": cls, "transform": f"translate({x:.2f},{y - h / 2:.2f})"})
    etree.SubElement(
        g,
        "rect",
        width=f"{w:.2f}",
        height=f"{h:.2f}",
        rx=f"{h / 2:.2f}",
        stroke=colour,
        **{"stroke-width": f"{0.13 * u:.2f}"},
    )
    t = etree.SubElement(
        g,
        "text",
        x=f"{pad:.2f}",
        y=f"{h * 0.72:.2f}",
        fill=colour,
        **{"font-size": f"{fs:.2f}", "font-family": "Arial, sans-serif", "font-weight": "600"},
    )
    t.text = text
    return g


def _points(el) -> list[tuple[float, float]]:
    """Corner points of a graphic element in sheet coordinates (a shape usage's own transform applied)."""
    if isinstance(el, dg.ShapeUsage):
        r, sx, sy = math.radians(el.rotation or 0.0), el.scaleX or 1.0, el.scaleY or 1.0
        pts = [
            ((-x if el.isMirrored else x) * sx, y * sy)
            for p in el.shape.primitives or []
            for x, y in _points(p)
        ]
        c, s, o = math.cos(r), math.sin(r), el.position
        return [(o.x + x * c - y * s, o.y + x * s + y * c) for x, y in pts]
    if isinstance(el, (dg.Ellipse, dg.EllipseArc)):
        a = max(el.horizontalSemiAxis, el.verticalSemiAxis)
        return [(el.center.x - a, el.center.y - a), (el.center.x + a, el.center.y + a)]
    if isinstance(el, dg.ConnectorLine):
        ends = [n.position for n in (el.source, el.target) if n is not None and n.position is not None]
        return [(p.x, p.y) for p in [*ends[:1], *(el.innerPoints or []), *ends[1:]]]
    return [(p.x, p.y) for p in getattr(el, "points", None) or []]  # PolyLine, Polygon


def _geometry(diagram, sheet_id: str) -> tuple[dict[str, Box], dict[str, list]]:
    """For each object the diagram represents: its bounding box and its drawn lines. Labels and borders are
    left out, and so is a stray (0,0) point (an unplaced node), which would stretch a box to the corner."""
    pts: dict[str, list] = {}
    lines: dict[str, list] = {}

    def walk(group, owner: str | None) -> None:
        for g in getattr(group, "groups", None) or []:
            if isinstance(g, dg.RepresentationGroup):
                walk(g, f"{sheet_id}:{g.represents.id}" if g.represents is not None else owner)
            elif (
                isinstance(g, dg.RepresentationTypeGroup)
                and owner
                and not isinstance(g, (dg.Label, dg.Border))
            ):
                for el in g.elements or []:
                    p = [xy for xy in _points(el) if xy != (0.0, 0.0)]
                    pts.setdefault(owner, []).extend(p)
                    if isinstance(el, (dg.PolyLine, dg.ConnectorLine)) and len(p) > 1:
                        lines.setdefault(owner, []).append(p)

    walk(diagram, None)
    boxes = {k: (min(x for x, _ in p), min(y for _, y in p), max(x for x, _ in p), max(y for _, y in p))
             for k, p in pts.items() if p}  # fmt: skip
    return boxes, lines


def _represented_objects(diagram) -> dict[str, object]:
    """DEXPI id -> model object represented by each `RepresentationGroup` in `diagram`."""
    out: dict[str, object] = {}

    def walk(group) -> None:
        for g in getattr(group, "groups", None) or []:
            if isinstance(g, dg.RepresentationGroup):
                if g.represents is not None:
                    out[g.represents.id] = g.represents
                walk(g)

    walk(diagram)
    return out


def _own_texts(group: etree._Element) -> list[tuple[str, float, float, float, str]]:
    """Horizontal `<text>` elements owned directly by `group` (not inside nested representation groups)."""
    out: list[tuple[str, float, float, float, str]] = []
    for child in group:
        if child.tag == "g" and "representation-group" in (child.get("class") or "").split():
            continue
        if child.tag == "text":
            if not child.get("transform"):
                out.append(
                    (
                        (child.text or "").strip(),
                        float(child.get("x", 0)),
                        float(child.get("y", 0)),
                        float(child.get("font-size", 2.5)),
                        child.get("text-anchor", "middle"),
                    )
                )
        elif len(child):
            out.extend(_own_texts(child))
    return out


def _sheet_line_numbers(topo: PlantTopology, sheet: Sheet) -> list[str]:
    """Line and segment numbers known on `sheet`, longest first."""
    nums: set[str] = set()
    pm = sheet.plant_model
    for pns in (getattr(pm, "pipingNetworkSystems", None) or []) if pm else ():
        if ln := clean_value(getattr(pns, "lineNumber", None)):
            nums.add(ln)
        for seg in getattr(pns, "segments", None) or []:
            if sn := clean_value(getattr(seg, "segmentNumber", None)):
                nums.add(sn)
    for e in topo.pipe_edges:
        if e.sheet_id == sheet.id and e.line_number:
            nums.add(e.line_number)
    return sorted(nums, key=len, reverse=True)


def _is_line_text(text: str, sheet_lines: list[str]) -> bool:
    if not text:
        return False
    for ln in sheet_lines:
        if text == ln or re.search(rf"(?:^|[\s\-/]){re.escape(ln)}(?:$|[\s\-/])", text):
            return True
    return bool(_LINE_NUMBER_RE.match(text))


def _add_class(el: etree._Element, *names: str) -> None:
    cur = (el.get("class") or "").split()
    for name in names:
        if name and name not in cur:
            cur.append(name)
    el.set("class", " ".join(cur))


def _overlay_el(
    topo: PlantTopology, v: View, boxes: dict[str, Box], lines: dict[str, list], vb: Box
) -> tuple[etree._Element | None, set[str]]:
    """Halos, callout tags and route highlights over one sheet, in that sheet's own coordinates."""
    _, _, vw, vh = vb
    u = max(vw, vh) / 220
    out, shown = [], set()
    for key, mark in v.marks.items():
        if key not in v.edges:
            continue
        seg = v.edges[key].segment_ref  # a pipe edge is drawn as itself, or only as its whole segment
        for pl in lines.get(key) or (lines.get(seg.qualified_key, []) if seg else []):
            shown.add(mark)
            pts = " ".join(f"{x:.2f},{y:.2f}" for x, y in pl)
            style = f"fill:none;stroke-width:{u * 0.9:.2f};stroke-opacity:.6;stroke-linecap:round"
            out.append(_el("polyline", class_=f"e-{mark}", points=pts, style=style, data_edge=key))
    for key, mark in v.marks.items():
        if key not in boxes or key not in v.nodes:
            continue
        shown.add(mark)
        ref, box, p = v.nodes[key], boxes[key], u * 1.2
        label = " ".join(b for b in (_tag(ref), badge(topo, v, ref)) if b)
        style = f"font-weight:600;fill:{MARKS[mark][0]};paint-order:stroke;stroke:var(--paper);"
        style += f"stroke-width:{u * 0.6:.2f}"
        inner = _rect(box, p, class_="halo", rx=p, style=f"stroke-width:{u * 0.5:.2f}")
        inner += _el("text", _esc(label), x=box[2] + p, y=box[1] - p * 1.4, style=style)
        inner += _el("title", _esc(describe(topo, ref)))
        out.append(_el("g", inner, class_=f"node m-{mark}", data_key=key))
    if not out:
        return None, shown
    snippet = _el("g", "\n".join(out), class_="pv-overlay", style=f"font-size:{2.4 * u:.2f}px")
    return etree.fromstring(snippet.encode("utf-8")), shown


def _drawing_legend(
    used: list[str], has_badges: bool, width: float, x0: float, y0: float, u: float
) -> tuple[etree._Element | None, float]:
    """Legend strip below the drawing(s): workflow mark swatches and/or valve-state badge key."""
    if not used and not has_badges:
        return None, 0.0
    g = etree.Element("g", {"class": "legend", "transform": f"translate({x0:.2f},{y0:.2f})"})
    max_x = max(width - 4 * u, 40 * u)
    fs = 1.25 * u
    row_h = 2.6 * u
    cy = 1.6 * u
    if used:
        cx = 2 * u
        sw, sh = 3.2 * u, 1.8 * u
        for m in used:
            colour, label = MARKS[m]
            item_w = sw + 0.8 * u + _text_width(label, fs) + 3.2 * u
            if cx > 2 * u and cx + item_w > max_x:
                cx, cy = 2 * u, cy + row_h
            etree.SubElement(
                g,
                "rect",
                x=f"{cx:.2f}",
                y=f"{cy - sh * 0.72:.2f}",
                width=f"{sw:.2f}",
                height=f"{sh:.2f}",
                rx=f"{0.4 * u:.2f}",
                fill=colour,
                stroke=colour,
                **{"fill-opacity": "0.35", "stroke-width": f"{0.25 * u:.2f}"},
            )
            t = etree.SubElement(
                g,
                "text",
                x=f"{cx + sw + 0.8 * u:.2f}",
                y=f"{cy:.2f}",
                **{"font-size": f"{fs:.2f}", "font-family": "Arial, sans-serif"},
            )
            t.text = label
            cx += item_w
        cy += row_h + (0.8 * u if has_badges else 0.0)
    if has_badges:
        hd = etree.SubElement(
            g,
            "text",
            x=f"{2 * u:.2f}",
            y=f"{cy:.2f}",
            **{"font-size": f"{1.35 * u:.2f}", "font-family": "Arial, sans-serif", "font-weight": "700"},
        )
        hd.text = "Valve state badges:"
        cy += 2.4 * u
        cx = 2 * u
        pill_fs = 1.1 * u
        for label, meaning in _STATE_LEGEND:
            pw = _text_width(label, pill_fs, bold=True) + 0.84 * u
            item_w = pw + 1.1 * u + _text_width(meaning, fs) + 3.2 * u
            if cx > 2 * u and cx + item_w > max_x:
                cx, cy = 2 * u, cy + row_h
            g.append(_badge_el(label, cx, cy - 0.35 * u, u, cls="pill"))
            tx = cx + pw + 1.1 * u
            d = etree.SubElement(
                g,
                "text",
                x=f"{tx:.2f}",
                y=f"{cy:.2f}",
                **{"font-size": f"{fs:.2f}", "font-family": "Arial, sans-serif"},
            )
            d.text = meaning
            cx += item_w
        cy += 1.6 * u
    return g, cy + u


def _sheet_diagram(sheet: Sheet):
    diagram = sheet.model.diagram
    return diagram[0] if isinstance(diagram, list) and diagram else diagram


def _render_sheet(
    topo: PlantTopology, v: View, sheet: Sheet, *, prefix_ids: bool
) -> tuple[etree._Element, Box, dict[str, Box], set[str], bool]:
    """Render one DEXPI sheet as an `lxml` `<svg>` with layers, `data-key`, state badges and overlay."""
    diagram = _sheet_diagram(sheet)
    if not diagram:
        raise ValueError(f"Sheet {sheet.id} has no DEXPI Diagram geometry to draw: use the schematic view.")
    root = DrawDiagram(diagram, pretty=True).draw_svg(return_element=True)
    vb = tuple(float(n) for n in root.get("viewBox").split())
    _, _, vw, vh = vb
    u = max(vw, vh) / 220

    reps = _represented_objects(diagram)
    sheet_lines = _sheet_line_numbers(topo, sheet)
    labels: dict[str, list[tuple[str, float, float, float, str]]] = {}

    def walk(el: etree._Element, owner: object | None) -> None:
        if el.tag == "g":
            classes = (el.get("class") or "").split()
            gid = el.get("id")
            if prefix_ids and gid:
                el.set("id", f"{sheet.id}-{gid}")
            if "representation-group" in classes and gid:
                rep = reps.get(gid)
                owner = rep if rep is not None else owner
                key = f"{sheet.id}:{gid}"
                labels[key] = _own_texts(el)
                if isinstance(rep, pc.SignalConveyingFunction):
                    _add_class(el, "signal")
                elif isinstance(rep, _INSTRUMENT_DRAWING_CLASSES):
                    _add_class(el, "k-instrument")
                if key in v.nodes:
                    el.set("data-key", key)
            elif any(c in _LINE_LABEL_GROUPS for c in classes):
                _add_class(el, "lnum")
            elif any(c in _FALLBACK_LABEL_GROUPS for c in classes) and not isinstance(
                owner, _NON_LINE_OWNERS
            ):
                for t in el.iter("text"):
                    if _is_line_text((t.text or "").strip(), sheet_lines):
                        _add_class(t, "lnum")
        for child in el:
            walk(child, owner)

    walk(root, None)

    boxes, lines = _geometry(diagram, sheet.id)
    badges = etree.Element("g", {"class": "badges"})
    seen: set[str] = set()
    for role in ("valve", "relief"):
        for ref in topo.list_by_type(role, sheet_id=sheet.id):
            k = ref.qualified_key
            if k in seen or k not in v.nodes or k not in boxes:
                continue
            seen.add(k)
            if not (state := badge(topo, v, ref)):
                continue
            tag = object_tag(ref.obj)
            own = [lb for lb in labels.get(k, []) if tag and lb[0] == tag]
            if own:
                text, tx, ty, fs, anchor = own[0]
                tw = _text_width(text, fs)
                right = tx + tw if anchor == "start" else tx if anchor == "end" else tx + tw / 2
                badges.append(_badge_el(state, right + 0.42 * u, ty, u))
            elif k not in v.marks:
                _, y0, x1, _ = boxes[k]
                badges.append(_badge_el(state, x1 + 0.42 * u, y0 - 0.5 * u, u))
    has_badges = len(badges) > 0
    if has_badges:
        root.append(badges)

    overlay, shown = _overlay_el(topo, v, boxes, lines, vb)
    if overlay is not None:
        root.append(overlay)
    return root, vb, boxes, shown, has_badges


def _pick_sheet(topo: PlantTopology, v: View) -> Sheet:
    """The view's sheet, else the one holding most of the marked items (the items asked about count most)."""
    if v.sheet:
        return topo.plant.sheet(v.sheet)
    score: dict[str, int] = {}
    for k, m in v.marks.items():
        if ref := v.nodes.get(k) or (v.edges[k].source if k in v.edges else None):
            score[ref.sheet_id] = score.get(ref.sheet_id, 0) + (10 if m == "target" else 1)
    return topo.plant.sheet(max(score, key=score.__getitem__) if score else topo.plant.sheets[0].id)


def _pick_sheets(topo: PlantTopology, v: View, sheet_id: str | None = None) -> list[Sheet]:
    """One requested sheet, else every sheet with a diagram that the view touches (in sheet order)."""
    if sheet_id or v.sheet:
        return [topo.plant.sheet(sheet_id or v.sheet)]
    primary = _pick_sheet(topo, v)
    if not _sheet_diagram(primary):
        raise ValueError(f"Sheet {primary.id} has no DEXPI Diagram geometry to draw: use the schematic view.")
    touched = {r.sheet_id for r in v.nodes.values()}
    sheets = [s for s in topo.plant.sheets if _sheet_diagram(s) and (not touched or s.id in touched)]
    return sheets or [primary]


def drawing_svg(topo: PlantTopology, v: View, sheet_id: str | None = None) -> str:
    """The sheet(s)' DEXPI diagrams rendered by pyDEXPI with layer classes, state badges and workflow marks.
    When no sheet is specified on a multi-sheet plant, every drawn sheet the view touches is stacked."""
    v.regions = []
    v.boxes = {}
    sheets = _pick_sheets(topo, v, sheet_id)
    multi = len(sheets) > 1

    rendered = [_render_sheet(topo, v, s, prefix_ids=multi) for s in sheets]
    shown = set().union(*(s for _, _, _, s, _ in rendered))
    has_badges = any(hb for _, _, _, _, hb in rendered)
    used = [m for m in MARKS if m in shown]

    style_el = etree.Element("style")
    style_el.text = STYLE

    if not multi:
        sheet = sheets[0]
        root, (vx, vy, vw, vh), boxes, _, _ = rendered[0]
        u = max(vw, vh) / 220
        legend_el, legend_h = _drawing_legend(used, has_badges, vw, vx, vy + vh + u, u)
        footer_h = (legend_h + u if legend_el is not None else 0.0) + 3.2 * u
        total_h = vh + footer_h
        root.set("class", "pidview drawing")
        root.set("viewBox", f"{vx:.2f} {vy:.2f} {vw:.2f} {total_h:.2f}")
        root.set("width", f"{vw:.0f}")
        root.set("height", f"{total_h:.0f}")
        page_bg = etree.Element(
            "rect",
            {
                "class": "page",
                "x": f"{vx:.2f}",
                "y": f"{vy:.2f}",
                "width": f"{vw:.2f}",
                "height": f"{total_h:.2f}",
            },
        )
        root.insert(0, page_bg)
        root.insert(0, style_el)
        if legend_el is not None:
            root.append(legend_el)
        title_el = etree.Element(
            "text",
            {
                "class": "title",
                "x": f"{vx + 2 * u:.2f}",
                "y": f"{vy + total_h - 1.2 * u:.2f}",
                "font-size": f"{2.4 * u:.2f}",
            },
        )
        title_el.text = v.title
        root.append(title_el)
        v.regions = [{"id": sheet.id, "label": sheet.drawing_number or sheet.id, "box": [vx, vy, vw, vh]}]
        v.boxes = {k: list(b) for k, b in boxes.items() if k in v.nodes}
        out_root = root
    else:
        first_w, first_h = rendered[0][1][2], rendered[0][1][3]
        u = max(first_w, first_h) / 220
        gap = 6 * u
        y, width = 0.0, 0.0
        sheet_els: list[etree._Element] = []
        for sheet, (sroot, (vx, vy, vw, vh), boxes, _, _) in zip(sheets, rendered, strict=True):
            sroot.attrib.pop("xmlns", None)
            sroot.set("x", "0")
            sroot.set("y", f"{y:.2f}")
            sroot.set("width", f"{vw:.2f}")
            sroot.set("height", f"{vh:.2f}")
            sroot.set("class", "sheet")
            sroot.set("data-sheet", sheet.id)
            sheet_els.append(sroot)
            v.regions.append(
                {"id": sheet.id, "label": sheet.drawing_number or sheet.id, "box": [0.0, y, vw, vh]}
            )
            for k, b in boxes.items():
                if k in v.nodes:
                    v.boxes[k] = [b[0] - vx, b[1] - vy + y, b[2] - vx, b[3] - vy + y]
            y += vh + gap
            width = max(width, vw)
        height = y - gap
        legend_el, legend_h = _drawing_legend(used, has_badges, width, 0.0, height + u, u)
        footer_h = (legend_h + u if legend_el is not None else 0.0) + 3.2 * u
        total_h = height + footer_h
        out_root = etree.Element(
            "svg",
            {
                "xmlns": "http://www.w3.org/2000/svg",
                "class": "pidview drawing",
                "viewBox": f"0 0 {width:.2f} {total_h:.2f}",
                "width": f"{width:.0f}",
                "height": f"{total_h:.0f}",
            },
        )
        out_root.append(style_el)
        etree.SubElement(
            out_root,
            "rect",
            {"class": "page", "x": "0", "y": "0", "width": f"{width:.2f}", "height": f"{total_h:.2f}"},
        )
        for sroot in sheet_els:
            out_root.append(sroot)
        if legend_el is not None:
            out_root.append(legend_el)
        title_el = etree.SubElement(
            out_root,
            "text",
            {
                "class": "title",
                "x": f"{2 * u:.2f}",
                "y": f"{total_h - 1.2 * u:.2f}",
                "font-size": f"{2.4 * u:.2f}",
            },
        )
        title_el.text = v.title

    shown_ids = {s.id for s in sheets}
    if multi:
        v.notes.append(
            f"Sheets {', '.join(s.id for s in sheets)} as drawn (their DEXPI diagrams, rendered by pyDEXPI)."
        )
    else:
        v.notes.append(f"Sheet {sheets[0].id} as drawn (its DEXPI diagram, rendered by pyDEXPI).")
    elsewhere = [r for k, r in v.nodes.items() if k in v.marks and r.sheet_id not in shown_ids]
    if elsewhere:
        v.notes.append("Marked on other sheets: " + ", ".join(f"{_tag(r)} ({r.sheet_id})" for r in elsewhere))
    if missing := [
        r for k, r in v.nodes.items() if k in v.marks and r.sheet_id in shown_ids and k not in v.boxes
    ]:
        v.notes.append(f"Marked but not drawn on this sheet: {_tags(missing)}")
    return etree.tostring(out_root, encoding="unicode")


# --- Mermaid, HTML, and writing ---------------------------------------------------------------------------

_MMD = {"vessel": '[("{}")]', "offpage": '>"{}"]', "equipment": '["{}"]'}
_MMD.update(dict.fromkeys(("valve", "check", "control", "relief"), '{{{{"{}"}}}}'))


def mermaid(topo: PlantTopology, v: View) -> str:
    """A `flowchart LR` to paste into Markdown: shapes by kind, line numbers on links, marks as classes."""
    ids = {k: f"n{i}" for i, k in enumerate(v.nodes)}
    out = ["---", f"title: {json.dumps(v.title)}", "---", "flowchart LR"]  # a JSON string is YAML too
    for k, ref in v.nodes.items():
        kd = kind(topo, ref)
        name = _tag(ref) or ("·" if kd == "node" else type(ref.obj).__name__)
        label = "<br/>".join(b for b in (name, badge(topo, v, ref)) if b).replace('"', "#quot;")
        out.append(f"  {ids[k]}" + _MMD.get(kd, '(("{}"))').format(label))
    links: list[tuple[str, str | None]] = []
    for e in v.edges.values():
        a, b = _flow(e)
        arrow = "-.->" if e.off_page else "-->" if e.direction != "undirected" else "---"
        lab = f'|"{e.line_number.replace(chr(34), "#quot;")}"|' if e.line_number else ""
        links.append((f"{ids[a]} {arrow}{lab} {ids[b]}", v.marks.get(e.edge_id)))
    links += [(f"{ids[a]} -.- {ids[b]}", None) for a, b in v.signals if a in ids and b in ids]
    out += [f"  {line}" for line, _ in links]
    out += [f"  linkStyle {i} stroke:{MARKS[m][0]},stroke-width:3px" for i, (_, m) in enumerate(links) if m]
    for m in dict.fromkeys(v.marks.values()):
        if members := [ids[k] for k, mm in v.marks.items() if mm == m and k in ids]:
            out += [
                f"  classDef {m} stroke:{MARKS[m][0]},stroke-width:3px",
                f"  class {','.join(members)} {m}",
            ]
    return "\n".join(out + [f"%% {n}" for n in v.notes]) + "\n"


def html_page(topo: PlantTopology, v: View, svg: str) -> str:
    """The SVG in a self-contained page (`view.html`): pan and zoom, layers, sheet buttons and inspector."""
    info = {k: item_info(topo, v, r) for k, r in v.nodes.items()}
    partners: dict[str, str] = {}
    for link in topo.plant.off_page_links:
        a, b = link.source.qualified_key, link.target.qualified_key
        if a in v.nodes and b in v.nodes and a in v.boxes and b in v.boxes:
            partners[a], partners[b] = b, a
    payload = {
        "title": v.title,
        "notes": v.notes,
        "items": info,
        "sheets": v.regions,
        "boxes": v.boxes,
        "partners": partners,
    }
    # no "<" in the script element, so nothing in the data can end it or open a comment there
    data = json.dumps(payload).replace("<", "\\u003c")
    page = Path(__file__).with_name("view.html").read_text(encoding="utf-8")
    fill = {"TITLE": _esc(v.title), "DATA": data, "SVG": svg}
    return re.sub(r"\{\{(TITLE|DATA|SVG)\}\}", lambda m: fill[m[1]], page)  # one pass: none refilled


def render(topo: PlantTopology, v: View, fmt: str, mode: str = "auto") -> str:
    """`fmt`: svg, html or mmd. `mode`: auto (the drawing if the sheet has a diagram), schematic, drawing."""
    if mode not in MODES:
        raise ValueError(f"Unknown mode {mode!r}: use auto, schematic or drawing.")
    if fmt == "mmd":
        if mode == "drawing":
            raise ValueError("Mermaid output is schematic only: use .svg or .html for --mode drawing.")
        return mermaid(topo, v)
    if mode == "drawing" or (mode == "auto" and _sheet_diagram(_pick_sheet(topo, v))):
        svg = drawing_svg(topo, v)  # raises for --mode drawing on a sheet with no Diagram geometry
    else:
        svg = schematic_svg(topo, v)
    return html_page(topo, v, svg) if fmt == "html" else svg


def write_view(
    topo: PlantTopology, workflow: str, refs: list[str], output: str | None = None, *, sheet=None, mode="auto"
) -> str:
    """Build and render a view and write it to `output` (format from the extension), returning the path; with
    no output, return the Mermaid text."""
    if output is None:
        return render(topo, build_view(topo, workflow, refs, sheet_id=sheet), "mmd", mode)
    out = Path(output)
    if out.suffix.lower() not in (".svg", ".html", ".mmd"):
        raise ValueError(f"Unsupported view extension {out.suffix!r}: use .svg, .html or .mmd.")
    v = build_view(topo, workflow, refs, sheet_id=sheet)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(topo, v, out.suffix.lower()[1:], mode), encoding="utf-8")
    return str(out)
