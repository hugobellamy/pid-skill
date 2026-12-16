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
    badges: dict[str, str] = field(default_factory=dict)  # extra badge text by item key
    sheet: str | None = None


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
                v.badges.update({r.qualified_key: _area_code(area) for r in members})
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
    """The inspector panel's rows for one item: class, sheet, state, attributes, lines, instruments, notes."""
    plant, key = topo.plant, ref.qualified_key
    sheet = plant.sheet(ref.sheet_id)
    rows = [["class", type(ref.obj).__name__], ["sheet", f"{sheet.id} {sheet.drawing_number or ''}".strip()]]
    if key in v.marks:
        rows.append(["in this view", MARKS[v.marks[key]][1]])
    if b := badge(topo, v, ref):
        rows.append(["state", b])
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
.pidview .paper{fill:var(--paper)} .pidview text{fill:var(--ink)} .pidview .node{cursor:pointer}
.pidview .s{fill:var(--paper);stroke:var(--ink);stroke-width:1.6} .pidview .f{fill:var(--ink)}
.pidview .edge{fill:none;stroke:var(--pipe);stroke-width:1.6} .pidview .offpage{stroke-dasharray:6 4}
.pidview .signal{fill:none;stroke:var(--muted);stroke-width:1;stroke-dasharray:3 3}
.pidview .tag{font-size:11px;font-weight:600;text-anchor:middle}
.pidview .itag{font-size:8px;text-anchor:middle}
.pidview .lnum{font-size:9px;fill:var(--muted);font-family:ui-monospace,Menlo,monospace}
.pidview .badge rect{fill:var(--paper);stroke:var(--muted);stroke-width:.8}
.pidview .badge text{font-size:9px}
.pidview .title{font-size:17px;font-weight:700} .pidview .note{font-size:12px;fill:var(--muted)}
.pidview .legend text{font-size:11px}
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
        if (bd := badge(topo, v, ref)) and kinds[k] != "instrument":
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


# --- drawing: the sheet as drawn, with the view's items marked ----------------------------------------------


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


def _overlay(topo: PlantTopology, v: View, boxes: dict[str, Box], lines: dict[str, list], vb: Box) -> str:
    """Halos, callout tags, route highlights and a legend over a drawing, in the drawing's own coordinates."""
    vx, vy, vw, vh = vb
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
    if used := [m for m in MARKS if m in shown]:
        out.append(_legend(used, vx + 3 * u, vy + 6 * u, u / 4.5))
    title_style = f"font-size:{3 * u:.2f}px"
    out.append(_el("text", _esc(v.title), class_="title", x=vx + 3 * u, y=vy + vh - 2 * u, style=title_style))
    return _el("g", "\n".join(out), class_="pv-overlay", style=f"font-size:{2.4 * u:.2f}px")


def _pick_sheet(topo: PlantTopology, v: View) -> Sheet:
    """The view's sheet, else the one holding most of the marked items (the items asked about count most)."""
    if v.sheet:
        return topo.plant.sheet(v.sheet)
    score: dict[str, int] = {}
    for k, m in v.marks.items():
        if ref := v.nodes.get(k) or (v.edges[k].source if k in v.edges else None):
            score[ref.sheet_id] = score.get(ref.sheet_id, 0) + (10 if m == "target" else 1)
    return topo.plant.sheet(max(score, key=score.__getitem__) if score else topo.plant.sheets[0].id)


def drawing_svg(topo: PlantTopology, v: View, sheet_id: str | None = None) -> str:
    """The sheet's DEXPI diagram rendered by pyDEXPI, with the view's items marked on top. pyDEXPI draws each
    object as `<g id="DEXPI id">` in the diagram's own (Y-down) coordinates, so boxes from the model line up;
    each one in the view gets a `data-key` so the HTML inspector works on drawings too."""
    sheet = topo.plant.sheet(sheet_id) if sheet_id else _pick_sheet(topo, v)
    diagram = sheet.model.diagram
    diagram = diagram[0] if isinstance(diagram, list) and diagram else diagram
    if not diagram:
        raise ValueError(f"Sheet {sheet.id} has no DEXPI Diagram geometry to draw: use the schematic view.")
    svg = DrawDiagram(diagram, pretty=True).draw_svg(return_element=False)
    svg = re.sub(r"^<\?xml[^>]*\?>\s*", "", svg).replace("<svg ", '<svg class="pidview drawing" ', 1)
    vb = tuple(float(n) for n in re.search(r'viewBox="([^"]+)"', svg)[1].split())
    boxes, lines = _geometry(diagram, sheet.id)

    def key_attr(m: re.Match) -> str:
        key = f"{sheet.id}:{m[1]}"
        return m[0] + (f' data-key="{_esc(key)}"' if key in v.nodes else "")

    svg = re.sub(r'<g id="([^"]+)" class="representation-group"', key_attr, svg)
    v.notes.append(f"Sheet {sheet.id} as drawn (its DEXPI diagram, rendered by pyDEXPI).")
    elsewhere = [r for k, r in v.nodes.items() if k in v.marks and r.sheet_id != sheet.id]
    if elsewhere:
        v.notes.append("Marked on other sheets: " + ", ".join(f"{_tag(r)} ({r.sheet_id})" for r in elsewhere))
    if missing := [
        r for k, r in v.nodes.items() if k in v.marks and r.sheet_id == sheet.id and k not in boxes
    ]:
        v.notes.append(f"Marked but not drawn on this sheet: {_tags(missing)}")
    overlay = f"<style>{STYLE}</style>" + _overlay(topo, v, boxes, lines, vb)
    return svg.replace("</svg>", overlay + "</svg>")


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
    """The SVG in a self-contained page (`view.html`): pan and zoom, layers, and an inspector per item."""
    info = {k: item_info(topo, v, r) for k, r in v.nodes.items()}
    # no "<" in the script element, so nothing in the data can end it or open a comment there
    data = json.dumps({"title": v.title, "notes": v.notes, "items": info}).replace("<", "\\u003c")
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
    if mode == "drawing" or (mode == "auto" and _pick_sheet(topo, v).model.diagram):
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
