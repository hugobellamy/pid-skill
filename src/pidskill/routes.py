"""Routes through the piping: between two items (`pid path`), along one line (`pid line`), back to every
item that can feed another (`pid sources`), forward from an item's discharge or a supply's outlets
(`pid downstream`), and the sections a loss of instrument air or power closes in (`pid fail`). Each walks
the whole plant, across sheets, and says for every valve on the way its drawn normal position (overlay)
and lock."""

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
from pidskill.roles import DRIVER_CLASSES, EXCHANGER_CLASSES, MOVER_CLASSES, is_multiport_valve
from pidskill.states import fail_code, is_closed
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


# --- downstream with valves in their normal positions ---------------------------------------------------


def downstream(topo: PlantTopology, x: ItemRef, limit: int = 400) -> dict:
    """From x's discharge/outlet nozzles (all its nozzles but suction/inlet when none is named so), through
    valves that are normally open or of unknown position, not into relief devices, to the first equipment:
    the lines on the paths to it, the equipment reached, and the normally closed valves that stopped a branch.
    A branch that ends at another pump's or compressor's discharge is flow against that machine's check valve:
    it is reported apart and its lines are not counted."""
    start = x.qualified_key
    own = [(k, topo.nozzle_owner[k][1]) for k in topo.nozzles_of.get(start, ())]
    edges0 = [(k, e) for k, _ in own for e in topo.adj.get(k, ())] + [
        (start, e) for e in topo.adj.get(start, ())
    ]
    named_out = [
        (k, e) for k, e in edges0 if (e.nozzle_at(k) or "") and DISCHARGE.match(e.nozzle_at(k) or "")
    ]
    directed_out = [(k, e) for k, e in edges0 if e.direction_from(k) == "->"]
    not_in = [(k, e) for k, e in edges0 if not SUCTION.match(e.nozzle_at(k) or "")]
    firsts = named_out or directed_out or not_in
    res = {
        "lines": [],
        "reached": [],
        "stopped_at": [],
        "against": [],
        "from": sorted({e.nozzle_at(k) or "?" for k, e in firsts}),
    }
    seen = {start, *(k for k, _ in own)}
    parent: dict[str, tuple[str | None, PipeEdge]] = {}
    frontier: list[tuple[ItemRef, PipeEdge, str | None]] = [(e.other(k), e, None) for k, e in firsts]
    ends: list[str] = []
    n = 0
    while frontier and n < limit:
        cur, via, par = frontier.pop(0)
        n += 1
        ck = cur.qualified_key
        if ck in seen:
            continue
        seen.add(ck)
        parent[ck] = (par, via)
        owner, nz = owner_of(topo, cur)
        roles = topo.roles(cur)
        if owner.qualified_key != ck or "equipment" in roles:
            if owner.qualified_key == start:
                continue
            nzname = nz or via.nozzle_at(ck) or ""
            if isinstance(owner.obj, MOVER_CLASSES) and DISCHARGE.match(nzname):
                if all(r.qualified_key != owner.qualified_key for r in res["against"]):
                    res["against"].append(owner)
                continue
            if all(r.qualified_key != owner.qualified_key for r, _ in res["reached"]):
                res["reached"].append((owner, nz))
            ends.append(ck)
            continue
        if "relief" in roles or isinstance(cur.obj, OpenEnd):
            continue
        if roles & {"valve"} and is_closed(topo, cur):
            res["stopped_at"].append(cur)
            continue
        for e in topo.adj.get(ck, ()):
            o = e.other(ck)
            if o.qualified_key not in seen:
                frontier.append((o, e, ck))
    for end in ends:  # the lines on the path back from each forward end
        k: str | None = end
        while k is not None and k in parent:
            par, edge = parent[k]
            ln = line_key(edge.line_number)
            if ln and ln not in res["lines"]:
                res["lines"].append(ln)
            k = par
    return res


def format_downstream(topo: PlantTopology, queries: list[str]) -> str:
    blocks = []
    for q in queries:
        x = topo.plant.resolve_one(q)
        r = downstream(topo, x)
        xt = object_tag(x.obj) or x.object_id
        out = [
            f"=== downstream of {xt} (from nozzle(s) {', '.join(r['from'])}; valves in normal positions) ==="
        ]
        out.append("  reaches: " + (", ".join(describe(topo, o, nz) for o, nz in r["reached"]) or "nothing"))
        out.append("  lines on the way: " + (", ".join(r["lines"]) or "-"))
        if r["stopped_at"]:
            out.append(
                "  stopped at normally closed: " + ", ".join(describe(topo, v) for v in r["stopped_at"])
            )
        if r["against"]:
            out.append(
                "  not followed (against the check valve at another machine's discharge): "
                + ", ".join(object_tag(m.obj) or m.object_id for m in r["against"])
            )
        blocks.append("\n".join(out))
    blocks.append(
        "Relief, drain and vent branches are not followed past their relief device; a standby pump whose "
        "discharge valve is normally closed reaches nothing."
    )
    return "\n\n".join(blocks)


def consumers(topo: PlantTopology, starts: list[ItemRef], limit: int = 20000) -> dict[str, dict]:
    """Forward from the given supplies (equipment outlets, off-page connectors, any items) through valves
    whatever their position, never against a drawn flow direction and never past a relief device, to the first
    equipment item on each route (a consumer: the route stops there). For each consumer: whether some route
    reaches it without passing a check valve, and the check valves on the routes that do pass one."""
    start_keys = set()
    queue: list[tuple[str, bool, tuple[str, ...]]] = []
    for x in starts:
        own = list(topo.nozzles_of.get(x.qualified_key, ()))
        start_keys |= {x.qualified_key, *own}
        # lines may end on a nozzle node or on the item itself: start from both, never from an inlet
        for k in [k for k in own if nozzle_side(topo.nozzle_owner[k][1]) != "up"] + [x.qualified_key]:
            queue.append((k, False, ()))
    found: dict[str, dict] = {}
    seen: set[tuple[str, bool]] = set()
    n = 0
    while queue and n < limit:
        key, passed_check, checks = queue.pop(0)
        n += 1
        if (key, passed_check) in seen:
            continue
        seen.add((key, passed_check))
        for e in topo.adj.get(key, ()):
            if e.direction_from(key) == "<-":
                continue  # against the drawn flow
            if key in start_keys and nozzle_side(e.nozzle_at(key)) == "up":
                continue  # a supply's own inlet
            o = e.other(key)
            ok = o.qualified_key
            if ok in start_keys:
                continue
            owner, nz = owner_of(topo, o)
            roles = topo.roles(o)
            if owner.qualified_key != ok or "equipment" in roles:
                if owner.qualified_key in start_keys:
                    continue
                if nozzle_side(nz or e.nozzle_at(ok)) == "down" and e.direction == "undirected":
                    continue  # met another item at its outlet: flow does not go in there
                rec = found.setdefault(owner.qualified_key, {"ref": owner, "open": False, "checks": set()})
                if passed_check:
                    rec["checks"] |= set(checks)
                else:
                    rec["open"] = True
                continue
            if "relief" in roles or isinstance(o.obj, OpenEnd):
                continue
            pc_ = passed_check
            ch = checks
            if "check_valve" in roles:
                pc_ = True
                ch = checks + ((object_tag(o.obj) or o.object_id),)
            queue.append((ok, pc_, ch))
    return found


def format_consumers(topo: PlantTopology, queries: list[str]) -> str:
    starts = [topo.plant.resolve_one(q) for q in queries]
    names = ", ".join(object_tag(x.obj) or short_class(x) for x in starts)
    found = consumers(topo, starts)
    if not found:
        return f"Nothing reached downstream of {names} (valves whatever their position)."
    rows = sorted(found.values(), key=lambda r: object_tag(r["ref"].obj) or "")
    out = [
        f"=== equipment reached downstream of {names} ({len(rows)}): through valves whatever their position, "
        "in the drawn flow direction, the first equipment on each route ===",
    ]
    for r in rows:
        ref = r["ref"]
        state = (
            "a route with NO check valve"
            if r["open"]
            else "every route through a check valve: " + ", ".join(sorted(r["checks"]))
        )
        name = object_tag(ref.obj) or ref.object_id
        out.append(f"  {name} ({short_class(ref)}) [{ref.sheet_id}]: {state}")
    no_check = [object_tag(r["ref"].obj) or "?" for r in rows if r["open"]]
    out.append("  reached by a route with no check valve: " + (", ".join(no_check) or "none"))
    out.append(
        "  Where the drawing gives no flow direction a route may also run back up a process line: check any "
        "item that is not plausibly a user with `pid path`."
    )
    return "\n".join(out)


# --- utility failure: valves to their fail positions -------------------------------------------------------


def valve_states(topo: PlantTopology, failed: bool) -> dict[str, bool]:
    """qualified key -> closed?, for every valve: its normal position, or with `failed` its fail position."""
    out = {}
    for s in topo.plant.sheets:
        for obj in s.objects():
            ref = topo.plant.make_ref(s.id, obj)
            if not topo.roles(ref) & {"valve"} or "relief" in topo.roles(ref):
                continue
            closed = is_closed(topo, ref)
            if failed:
                code = fail_code(topo, ref)
                if code == "FC":
                    closed = True
                elif code == "FO":
                    closed = False
            out[ref.qualified_key] = closed
    return out


def sections(topo: PlantTopology, closed: dict[str, bool]) -> dict[str, int]:
    """Connected piping sections: closed valves and relief devices cut; an item joins its own connections
    (per chamber where the drawing gives one; an exchanger with no chambers drawn keeps each side apart)."""
    parent: dict[str, str] = {}

    def find(a: str) -> str:
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    def node(ref: ItemRef, edge: PipeEdge) -> str | None:
        k = ref.qualified_key
        if closed.get(k) or "relief" in topo.roles(ref):
            return None  # a cut: each side keeps its own end of it
        owner, _ = owner_of(topo, ref)
        ch = edge.chamber_at(k)
        if owner.qualified_key != k or "equipment" in topo.roles(ref):
            if ch:
                return f"{owner.qualified_key}#{ch}"
            if isinstance(owner.obj, (*EXCHANGER_CLASSES, *DRIVER_CLASSES)):
                # no chambers drawn: the side by the fluid its line carries (fluid code, or the line number's
                # service prefix), so a coil's inlet and outlet stay together and the two sides stay apart
                fluid = edge.fluid or ((edge.line_number or "").split("-")[0] or edge.edge_id)
                return f"{owner.qualified_key}#{fluid}"
            return owner.qualified_key
        return k

    for e in topo.pipe_edges:
        a, b = node(e.source, e), node(e.target, e)
        ea, eb = f"edge:{e.edge_id}:a", f"edge:{e.edge_id}:b"
        union(ea, eb)
        if a:
            union(ea, a)
        if b:
            union(eb, b)
    return {k: find(k) for k in list(parent)}


def fail_scenario(topo: PlantTopology) -> dict:
    normal, failed = valve_states(topo, False), valve_states(topo, True)
    changed = {k for k in failed if failed[k] != normal[k]}
    sec = sections(topo, failed)
    members: dict[str, set[str]] = {}
    for k, root in sec.items():
        members.setdefault(root, set()).add(k)
    # what touches each section: items (by their node key prefix) and cut valves/relief at its edges
    touch: dict[str, dict] = {}
    for e in topo.pipe_edges:
        for end in (e.source, e.target):
            side = "a" if end is e.source else "b"
            root = sec.get(f"edge:{e.edge_id}:{side}")
            if root is None:
                continue
            t = touch.setdefault(root, {"items": {}, "cuts": {}, "relief": {}, "open": False})
            k = end.qualified_key
            owner, _ = owner_of(topo, end)
            if "relief" in topo.roles(end):
                t["relief"][k] = end
            elif failed.get(k):
                t["cuts"][k] = end
            elif owner.qualified_key != k or "equipment" in topo.roles(end):
                t["items"][owner.qualified_key] = owner
            if (
                isinstance(end.obj, OpenEnd)
                or isinstance(end.obj, (pc.Funnel, pc.Silencer, pc.WasteGasEmitter))
                or (
                    isinstance(end.obj, pc.PipeOffPageConnector)
                    and not any(x.off_page for x in topo.adj.get(k, ()))
                )
            ):
                t["open"] = True
    out = []
    for t in touch.values():
        newly = [v for k, v in t["cuts"].items() if k in changed]
        if not newly or not t["items"]:
            continue
        items = list(t["items"].values())
        out.append(
            {
                "closed_by_failure": newly,
                "other_closed": [v for k, v in t["cuts"].items() if k not in changed],
                "items": items,
                "pressure": [x for x in items if isinstance(x.obj, MOVER_CLASSES)],
                "heat": [x for x in items if isinstance(x.obj, EXCHANGER_CLASSES)],
                "relief": list(t["relief"].values()),
                "open": t["open"],
            }
        )
    return {"changed": sorted(changed), "sections": out, "failed": failed}


def format_fail(topo: PlantTopology) -> str:
    r = fail_scenario(topo)

    def tags(refs) -> str:
        return ", ".join(sorted({object_tag(x.obj) or x.object_id for x in refs})) or "none"

    moves = []
    for k in r["changed"]:
        ref = topo.plant.get_by_qualified(*k.split(":", 1))
        if ref is not None:
            moves.append(
                f"{object_tag(ref.obj) or ref.object_id} -> {'closed' if r['failed'][k] else 'open'}"
            )
    out = [
        "Loss of instrument air / power: every actuated valve goes to its drawn fail position (FC closed, "
        "FO open, FL stays).",
        f"Valves that change position ({len(moves)}): " + (", ".join(sorted(moves)) or "none"),
        "Sections a valve closing on failure now bounds (items inside; what can raise pressure or "
        "temperature; relief on the section):",
    ]
    rows = sorted(r["sections"], key=lambda s: (bool(s["relief"]) or s["open"], tags(s["items"])))
    for s in rows:
        flag = (
            "open to atmosphere/boundary"
            if s["open"]
            else ("relieved" if s["relief"] else "BLOCKED IN, NO RELIEF")
        )
        out.append(f"  [{flag}] {tags(s['items'])}")
        out.append(
            f"      closed by the failure: {tags(s['closed_by_failure'])}"
            + (f"; also closed: {tags(s['other_closed'])}" if s["other_closed"] else "")
        )
        if s["pressure"] or s["heat"]:
            out.append(
                f"      pressure sources: {tags(s['pressure']) if s['pressure'] else 'none'}; "
                f"heat sources: {tags(s['heat']) if s['heat'] else 'none'}"
            )
        if s["relief"]:
            out.append(f"      relief: {', '.join(describe(topo, v) for v in s['relief'])}")
    out.append(
        "Pumps and compressors stop on a power loss but not on an air loss; exchangers stay hot while their "
        "heating side has heat. An exchanger with no chambers drawn is split into sides by its lines' fluid."
    )
    return "\n".join(out)
