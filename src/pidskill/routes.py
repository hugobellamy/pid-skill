"""Routes through the piping: between two items (`pid path`), along one line (`pid line`), and back to every
item that can feed another (`pid sources`). Each walks the whole plant, across sheets, and says for every
valve on the way its drawn normal position (overlay) and lock."""

from __future__ import annotations

import heapq
import re
from dataclasses import dataclass, field, replace
from itertools import islice

import networkx as nx
from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.neighbours import (
    DISCHARGE,
    SUCTION,
    VENT_DRAIN,
    counts,
    describe,
    line_key,
    nozzle_side,
    owner_of,
    short_class,
)
from pidskill.plant import ItemRef
from pidskill.roles import EXCHANGER_CLASSES, MOVER_CLASSES, is_multiport_valve
from pidskill.states import is_closed
from pidskill.topology import OpenEnd, PipeEdge, PlantTopology
from pidskill.values import object_tag

PASS_THROUGH = (*MOVER_CLASSES, *EXCHANGER_CLASSES, pc.Filter)

# --- path between two items -------------------------------------------------------------------------------


@dataclass
class Route:
    nodes: list[ItemRef]
    edges: list[PipeEdge]
    start_nozzle: str | None = None
    end_nozzle: str | None = None
    flow: str = ""  # "a->b", "b->a", or ""


def _stop(topo: PlantTopology, ref: ItemRef) -> bool:
    roles = topo.roles(ref)
    return (
        isinstance(ref.obj, OpenEnd)
        or "equipment" in roles
        or "relief" in roles
        or is_multiport_valve(ref.obj)
    )


def paths(topo: PlantTopology, a: ItemRef, b: ItemRef, max_paths: int = 8) -> list[Route]:
    """The shortest simple routes from a to b through piping (not through other equipment or relief
    devices), at most max_paths. Each pipe is a node of the search graph too, so parallel pipes are
    separate routes."""
    a_key = a.qualified_key
    b_keys = set(topo.own_keys(b))
    refs: dict[str, ItemRef] = {}
    pipes: dict[str, PipeEdge] = {}
    g = nx.DiGraph()
    todo: list[ItemRef] = []

    def link(node: tuple[str, str], key: str) -> None:
        for e in topo.adj.get(key, ()):
            o = e.other(key)
            ok = o.qualified_key
            if ok == a_key:
                continue
            pipes[e.edge_id] = e
            g.add_edge(node, ("pipe", e.edge_id))
            g.add_edge(("pipe", e.edge_id), ("item", ok))
            if ok not in refs:
                refs[ok] = o
                todo.append(o)

    for key in topo.own_keys(a):
        g.add_edge(("", "a"), ("from", key))
        link(("from", key), key)
    while todo:
        cur = todo.pop()
        key = cur.qualified_key
        if key in b_keys:
            g.add_edge(("item", key), ("", "b"))
        elif owner_of(topo, cur)[0].qualified_key == key and not _stop(topo, cur):
            link(("item", key), key)
    if ("", "b") not in g:
        return []
    out: list[Route] = []
    for p in islice(nx.shortest_simple_paths(g, ("", "a"), ("", "b")), max_paths):
        edges = [pipes[n[1]] for n in p[2:-1:2]]
        nodes = [refs[n[1]] for n in p[3:-1:2]]
        r = Route(nodes[:-1], edges, edges[0].nozzle_at(p[1][1]) or owner_of(topo, nodes[0])[1])
        r.end_nozzle = edges[-1].nozzle_at(nodes[-1].qualified_key) or owner_of(topo, nodes[-1])[1]
        r.flow = _flow_hint(topo, a, b, r, p[1][1])
        out.append(r)
    out.sort(key=lambda r: (r.flow != "a->b", len(r.nodes)))
    return out


def _flow_hint(topo: PlantTopology, a: ItemRef, b: ItemRef, r: Route, start: str | None = None) -> str:
    """From nozzle names of movers at either end (D/OUT = discharge, S/IN = suction), and from directed
    segments or off-page connectors on the route. `start`: the key the route leaves a by (a or its nozzle)."""
    votes = 0
    if isinstance(a.obj, MOVER_CLASSES) and r.start_nozzle:
        votes += 1 if DISCHARGE.match(r.start_nozzle) else -1 if SUCTION.match(r.start_nozzle) else 0
    if isinstance(b.obj, MOVER_CLASSES) and r.end_nozzle:
        votes += 1 if SUCTION.match(r.end_nozzle) else -1 if DISCHARGE.match(r.end_nozzle) else 0
    prev = start or a.qualified_key
    for e, n in zip(r.edges, [*r.nodes, b], strict=False):
        d = (
            e.direction_from(prev)
            if e.source.qualified_key == prev or e.target.qualified_key == prev
            else "--"
        )
        votes += 1 if d == "->" else -1 if d == "<-" else 0
        prev = n.qualified_key
    return "a->b" if votes > 0 else "b->a" if votes < 0 else ""


def format_path(topo: PlantTopology, a_q: str, b_q: str) -> str:
    a, b = topo.plant.resolve_one(a_q), topo.plant.resolve_one(b_q)
    routes = paths(topo, a, b)
    an, bn = object_tag(a.obj) or a.object_id, object_tag(b.obj) or b.object_id
    if not routes:
        return f"No piping route from {an} to {bn} (routes stop at other equipment and relief devices)."
    out = [f"Routes from {an} to {bn} ({len(routes)}; through piping only, not through other equipment):"]
    for i, r in enumerate(routes, 1):
        items = [describe(topo, n) for n in r.nodes if counts(topo, n)]
        lines = list(dict.fromkeys(e.line_number for e in r.edges if e.line_number))
        sheets = list(dict.fromkeys(n.sheet_id for n in [a, *r.nodes, b]))
        flow = {
            "a->b": f"flow {an} -> {bn}",
            "b->a": f"flow {bn} -> {an} (listed against the flow)",
            "": "flow direction not drawn",
        }[r.flow]
        out.append(
            f"{i}. {an}.{r.start_nozzle or '?'} -> "
            + " -> ".join(items or ["(no tagged items)"])
            + f" -> {bn}.{r.end_nozzle or '?'}"
        )
        out.append(f"   {flow}; lines {', '.join(lines) or '-'}; sheets {', '.join(sheets)}")
        closed = [describe(topo, n) for n in r.nodes if is_closed(topo, n)]
        if closed:
            out.append(f"   normally closed on this route: {', '.join(closed)}")
    out.append("Tagged items only, in route order; tees, nozzles and connectors left out.")
    return "\n".join(out)


def _fluid(e: PipeEdge) -> str:
    """The fluid a line carries: its fluid code, else its line number's service prefix."""
    return e.fluid or ((e.line_number or "").split("-")[0] or e.edge_id)


def line_edges(topo: PlantTopology, number: str) -> list[PipeEdge]:
    return [e for e in topo.pipe_edges if e.line_number and line_key(e.line_number) == number]


def find_line(topo: PlantTopology, q: str) -> str | None:
    nums = {line_key(e.line_number) for e in topo.pipe_edges if e.line_number}
    if q in nums:
        return q
    hits = [n for n in nums if n and (n.lower() == q.lower() or n.endswith(q) or q in n)]
    return hits[0] if len(hits) == 1 else None


def format_line(topo: PlantTopology, queries: list[str]) -> str:
    blocks = []
    for q in queries:
        num = find_line(topo, q)
        if num is None:
            nums = sorted(
                {line_key(e.line_number) for e in topo.pipe_edges if e.line_number and q in e.line_number}
            )
            blocks.append(
                f"No single line matching {q!r}" + (f"; candidates: {', '.join(nums[:10])}" if nums else "")
            )
            continue
        blocks.append(_format_one_line(topo, num))
    return "\n\n".join(blocks)


def _format_one_line(topo: PlantTopology, num: str) -> str:
    edges = line_edges(topo, num)
    # continuations across sheets: stitched links between connectors that both touch this line
    touch = {k for e in edges for k in (e.source.qualified_key, e.target.qualified_key)}
    edges += [
        e
        for e in topo.pipe_edges
        if e.off_page and e.source.qualified_key in touch and e.target.qualified_key in touch
    ]
    adj: dict[str, list[PipeEdge]] = {}
    refs: dict[str, ItemRef] = {}
    for e in edges:
        for r in (e.source, e.target):
            adj.setdefault(r.qualified_key, []).append(e)
            refs[r.qualified_key] = r
    ends = [k for k, es in adj.items() if len(es) == 1] or list(adj)[:1]
    # walk from an end, depth first, so a straight line comes out in order
    order: list[str] = []
    seen: set[str] = set()
    for start in ends:
        if start in seen:
            continue
        stack = [start]
        while stack:
            k = stack.pop()
            if k in seen:
                continue
            seen.add(k)
            order.append(k)
            stack.extend(e.other(k).qualified_key for e in adj[k] if e.other(k).qualified_key not in seen)
    e0 = edges[0]
    sheets = sorted({e.sheet_id for e in edges if not e.off_page})
    size = e0.nominal_size or next((p for p in num.split("-") if '"' in p or "DN" in p.upper()), "?")
    out = [
        f"=== line {num} === size {size}, class {e0.piping_class or '?'}"
        + (f", fluid {e0.fluid}" if e0.fluid else "")
        + f"; sheets {', '.join(sheets)}"
    ]
    items, valves = [], []
    for k in order:
        r = refs[k]
        if counts(topo, r) and "equipment" not in topo.roles(r):
            items.append(describe(topo, r))
            if topo.roles(r) & {"valve", "relief"}:
                valves.append(r)
    out.append("  in line (from one end): " + (" -> ".join(items) if items else "(no tagged items)"))
    end_txt = []
    for k in ends:
        r = refs[k]
        owner, nz = owner_of(topo, r)
        if isinstance(r.obj, pc.PipeOffPageConnector):
            partner = topo.plant.partners(r)
            txt = describe(topo, r)
            if partner:
                pk = partner[0].qualified_key
                cont = sorted(
                    {line_key(e.line_number) for e in topo.adj.get(pk, ()) if e.line_number} - {None}
                )
                same = num in cont
                txt += f" -> continues on {partner[0].sheet_id}" + (
                    " as this same line"
                    if same
                    else f" as {', '.join(cont)} (another line number: not part of this line)"
                    if cont
                    else ""
                )
            end_txt.append(txt)
        else:
            end_txt.append(describe(topo, owner, nz))
    out.append("  ends: " + "; ".join(end_txt))
    branches = set()
    for k in order:
        if "equipment" in topo.roles(refs[k]) or topo.nozzle_owner.get(k):
            continue
        for e in topo.adj.get(k, ()):
            ln = line_key(e.line_number)
            if ln and ln != num:
                branches.add(ln)
    if branches:
        out.append("  other lines joining it: " + ", ".join(sorted(branches)))
    if valves:
        closed = [object_tag(v.obj) or v.object_id for v in valves if is_closed(topo, v)]
        locked = [
            object_tag(v.obj) or v.object_id
            for v in valves
            if (ov := topo.plant.override_for(v)) and ov.locked_state
        ]
        out.append(
            f"  valves: {len(valves)}; normally closed: {', '.join(closed) or 'none'}; "
            f"locked or car-sealed: {', '.join(locked) or 'none'}"
        )
    return "\n".join(out)


# --- sources: what can feed an item ----------------------------------------------------------------------


@dataclass(order=True)
class _State:
    closed: int
    hops: int
    key: str = field(compare=False)
    via: tuple[str, ...] = field(compare=False, default=())
    through: tuple[str, ...] = field(compare=False, default=())
    lines: tuple[str, ...] = field(compare=False, default=())
    closed_valves: tuple[str, ...] = field(compare=False, default=())


def _add(lines: tuple[str, ...], number: str | None) -> tuple[str, ...]:
    ln = line_key(number)
    return lines + (ln,) if ln and ln not in lines else lines


def _keep(found: dict, key: str, cand: _State) -> None:
    prev = found.get(key)
    if prev is None or cand < prev:
        found[key] = cand


def sources(topo: PlantTopology, x: ItemRef, through: bool = True) -> dict[str, _State]:
    """Every item (equipment, or a plant boundary) that can feed x through piping, passing valves whatever
    their position and (with `through`) pumps, compressors, fans, exchangers and filters; for each, the route
    with the fewest normally closed valves. Only routes that can carry flow into x where the drawing says: no
    line against its drawn flow direction, no item entered at its inlet (it is downstream), machines and
    exchangers crossed from outlet to inlet only, and none of x's own outlets as a start. An unlinked
    off-page connector is a plant boundary: a source unless it is drawn as flow out."""
    start = x.qualified_key
    x_nozzles = [*topo.nozzles_of.get(start, ()), start]
    starts = [k for k in x_nozzles if k == start or nozzle_side(topo.nozzle_owner[k][1]) != "down"]
    heap: list[_State] = [_State(0, 0, k) for k in starts]
    best: dict[str, int] = {}
    found: dict[str, _State] = {}
    while heap:
        st = heapq.heappop(heap)
        if best.get(st.key, 1 << 30) <= st.closed or st.hops > 400:
            continue
        best[st.key] = st.closed
        for e in topo.adj.get(st.key, ()):
            o = e.other(st.key)
            ok = o.qualified_key
            if ok in x_nozzles:
                continue
            if e.direction_from(st.key) == "->":
                continue  # the drawn flow goes away from x here
            owner, nz = owner_of(topo, o)
            if owner.qualified_key != ok and nozzle_side(nz) == "up":
                continue  # reached another item's inlet: it is downstream of x
            here = replace(st, key=ok, lines=_add(st.lines, e.line_number))
            if owner.qualified_key != ok:  # reached a nozzle of an item
                if owner.qualified_key == start:
                    continue
                tag = object_tag(owner.obj) or owner.object_id
                if through and isinstance(owner.obj, PASS_THROUGH):
                    ch = e.chamber_at(ok)
                    for k2 in topo.nozzles_of.get(owner.qualified_key, ()):
                        own = topo.nozzle_owner[k2]
                        if (
                            k2 != ok
                            and (ch is None or own[2] is None or own[2] == ch)
                            and nozzle_side(own[1]) != "down"
                        ):
                            step = replace(
                                here, hops=st.hops + 1, key=k2, through=(*st.through, f"{tag}.{nz}->{own[1]}")
                            )
                            heapq.heappush(heap, step)
                    continue
                _keep(found, owner.qualified_key, here)
                continue
            roles = topo.roles(o)
            if "relief" in roles or isinstance(o.obj, OpenEnd):
                continue
            if isinstance(o.obj, pc.PipeOffPageConnector) and not topo.plant.partners(o):
                # a plant boundary: a flow-out connector takes fluid away from x, any other one brings it in
                if not isinstance(o.obj, pc.FlowOutPipeOffPageConnector):
                    _keep(found, ok, here)
                continue
            if through and "equipment" in roles and isinstance(o.obj, EXCHANGER_CLASSES):
                # an exchanger whose lines end on the item itself: carry on along the same side (same chamber,
                # else nozzles named alike (R1/R2 against H1/H2), else lines of the same fluid), leaving by an
                # inlet or an unnamed connection, never by an outlet
                nz_in, ch_in = e.nozzle_at(ok), e.chamber_at(ok)
                if nozzle_side(nz_in) == "up":
                    continue  # entered at its inlet: downstream of x
                fam = re.sub(r"\d+$", "", nz_in or "")
                tag = object_tag(o.obj) or o.object_id
                for e2 in topo.adj.get(ok, ()):
                    o2 = e2.other(ok)
                    if (
                        e2.edge_id == e.edge_id
                        or o2.qualified_key in x_nozzles
                        or e2.direction_from(ok) == "->"
                    ):
                        continue
                    nz2, ch2 = e2.nozzle_at(ok), e2.chamber_at(ok)
                    if nozzle_side(nz2) == "down" or (nz2 and VENT_DRAIN.match(nz2)):
                        continue
                    if ch_in and ch2:
                        same = ch_in == ch2
                    elif nz_in and nz2:
                        same = re.sub(r"\d+$", "", nz2) == fam and fam != ""
                    else:
                        same = _fluid(e2) == _fluid(e)
                    if not same:
                        continue
                    lines2 = _add(here.lines, e2.line_number)
                    step = replace(
                        here, hops=st.hops + 2, key=o2.qualified_key, through=(*st.through, tag), lines=lines2
                    )
                    heapq.heappush(heap, step)
                continue
            if "equipment" in roles and through and isinstance(o.obj, (*MOVER_CLASSES, pc.Filter)):
                # drawn without nozzles: carry on through its other connections (not through an exchanger:
                # without chambers its two sides cannot be told apart)
                tag = object_tag(o.obj) or o.object_id
                for e2 in topo.adj.get(ok, ()):
                    if e2.edge_id == e.edge_id:
                        continue
                    o2 = e2.other(ok)
                    if o2.qualified_key in x_nozzles:
                        continue
                    lines2 = _add(here.lines, e2.line_number)
                    step = replace(
                        here, hops=st.hops + 2, key=o2.qualified_key, through=(*st.through, tag), lines=lines2
                    )
                    heapq.heappush(heap, step)
                continue
            if "equipment" in roles and owner.qualified_key != start:
                if nozzle_side(e.nozzle_at(ok)) == "up":
                    continue  # entered at its inlet: downstream of x
                _keep(found, ok, here)
                continue
            c = is_closed(topo, o)
            name = object_tag(o.obj) or ""
            via = st.via + ((name,) if name and counts(topo, o) else ())
            valves = st.closed_valves + ((name,) if c else ())
            heapq.heappush(
                heap,
                replace(here, closed=st.closed + int(c), hops=st.hops + 1, via=via, closed_valves=valves),
            )
    return found


def format_sources(topo: PlantTopology, queries: list[str], through: bool = True) -> str:
    blocks = []
    for q in queries:
        x = topo.plant.resolve_one(q)
        xt = object_tag(x.obj) or x.object_id
        found = sources(topo, x, through)
        if not found:
            blocks.append(
                f"=== {xt}: nothing can send fluid into it through piping (routes against a drawn flow "
                "direction or into another item's inlet left out) ==="
            )
            continue
        out = [
            f"=== items that can send fluid into {xt} through piping ({len(found)}) ===",
            "  passing valves whatever their position"
            + (" and through pumps, compressors, fans, exchangers and filters" if through else "")
            + "; first other item on each route; the route with the fewest normally closed valves; routes"
            " against a drawn flow direction, or into another item's inlet, left out:",
        ]
        rows = []
        for k, st in found.items():
            ref = topo.plant.get_by_qualified(*k.split(":", 1))
            if ref is None:
                continue
            tag = object_tag(ref.obj) or ref.object_id
            rows.append((st.closed, tag, ref, st))
        for closed, tag, ref, st in sorted(rows, key=lambda r: (r[0] > 0, r[1])):
            state = (
                "open route"
                if closed == 0
                else f"only through {closed} closed valve(s): " + ", ".join(st.closed_valves)
            )
            svc = sorted({ln.split("-")[0] for ln in st.lines if ln and "-" in ln})
            src_svc = st.lines[-1].split("-")[0] if st.lines and "-" in st.lines[-1] else None
            out.append(
                f"  {tag} ({short_class(ref)}) [{ref.sheet_id}]: {state}"
                + (f"; its own line's service: {src_svc}" if src_svc else "")
                + (f" (services on the route: {', '.join(svc)})" if len(svc) > 1 else "")
            )
            if st.through:
                out.append(f"      through {', '.join(st.through)}")
            out.append(f"      lines {', '.join(st.lines[:8])}{' ...' if len(st.lines) > 8 else ''}")
        out.append(
            "  Line numbers start with the service code: leave out sources whose own line is a utility,"
            " drain, vent or flare service when the question excludes them (the plant's line list or design"
            " basis names the codes)."
        )
        blocks.append("\n".join(out))
    return "\n\n".join(blocks)
