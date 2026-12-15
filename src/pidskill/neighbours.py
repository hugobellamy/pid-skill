"""An item's neighbours in the piping: how it is named on a route, which item owns a nozzle, the flow side a
nozzle's name gives, and the first tagged item on each branch (for about, routes, isolation and relief)."""

from __future__ import annotations

import re

from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.toolkits.display_name import humanize_class_name

from pidskill.plant import ItemRef
from pidskill.states import valve_state
from pidskill.topology import OpenEnd, PipeEdge, PlantTopology
from pidskill.values import clean_value, object_tag

SUCTION = re.compile(r"^(S|SU|SUC|SUCT|SUCTION|IN|INL|INLET|I)\d*[A-Z]?$", re.I)
DISCHARGE = re.compile(r"^(D|DI|DIS|DISCH|DISCHARGE|OUT|OUTLET|O)\d*[A-Z]?$", re.I)


def short_class(ref: ItemRef) -> str:
    """`gate valve` for a GateValve."""
    return humanize_class_name(ref.dexpi_type).lower()


def describe(topo: PlantTopology, ref: ItemRef, nozzle: str | None = None) -> str:
    """`HV-101 (gate valve, NC)`; equipment with the nozzle; a connector by its text and its other sheet."""
    if isinstance(ref.obj, OpenEnd):
        return "(open end)"
    if isinstance(ref.obj, pc.PipeOffPageConnector):
        txt = clean_value(ref.obj.pipeConnectorNumber) or ref.object_id
        return f"[{ref.sheet_id}] off-page '{txt}'"
    tag = object_tag(ref.obj)
    name = f"{tag}" if tag else f"{short_class(ref)} ({ref.object_id})"
    if nozzle:
        name += f".{nozzle}"
    roles = topo.roles(ref)
    extra = [short_class(ref)] if tag else []
    if roles & {"valve", "relief"} or isinstance(ref.obj, pc.PipingComponent):
        st = valve_state(topo, ref)
        if st:
            extra.append(st)
    return f"{name} ({', '.join(extra)})" if extra else name


def counts(topo: PlantTopology, ref: ItemRef) -> bool:
    """An item worth naming on a route: tagged piping items and equipment; not tees, nodes or connectors."""
    if isinstance(ref.obj, (pc.PipeOffPageConnector, OpenEnd, pc.PipeTee)):
        return False
    if topo.nozzle_owner.get(ref.qualified_key):
        return False
    return bool(object_tag(ref.obj)) or isinstance(ref.obj, pc.PipingComponent)


def owner_of(topo: PlantTopology, ref: ItemRef) -> tuple[ItemRef, str | None]:
    own = topo.nozzle_owner.get(ref.qualified_key)
    return (own[0], own[1]) if own else (ref, None)


def line_key(num: str | None) -> str | None:
    return num.split(" ")[0] if num else None


# a side or stream letter and I/O: HI/HO (hot), CI/CO, SI/SO (shell or solids), FI (feed), LO (liquid),
# GO (gas)
IN_LIKE = re.compile(r"^([HCSFLGRBW])(I|IN|INL|INLET)\d*[A-Z]?$", re.I)
OUT_LIKE = re.compile(r"^([HCSFLGRBW])(O|OU|OUT|OUTLET)\d*[A-Z]?$", re.I)
VENT_DRAIN = re.compile(r"^(V|VT|VNT|VENT|DR|DRN|DRAIN|BD|BLOWDOWN|RV|PSV|SV)\d*[A-Z]?$", re.I)


def nozzle_side(nozzle: str | None) -> str | None:
    """'up' for an inlet nozzle (flow enters the item there), 'down' for an outlet; None if the name says
    nothing. Vents, drains and relief nozzles are outlets."""
    if not nozzle:
        return None
    if OUT_LIKE.match(nozzle):
        return "down"
    if IN_LIKE.match(nozzle):
        return "up"
    if SUCTION.match(nozzle):
        return "up"
    if DISCHARGE.match(nozzle) or VENT_DRAIN.match(nozzle):
        return "down"
    return None


def branch_side(topo: PlantTopology, ref: ItemRef, key: str, e0: PipeEdge, limit: int = 300) -> str | None:
    """Which way the flow goes on the branch that leaves `ref` (at node `key`) through edge `e0`: 'down' if
    it flows away from ref, 'up' if it flows into ref, None if the drawing does not say. Evidence, nearest
    first: a drawn flow direction on a line, an equipment nozzle reached (a discharge/outlet means flow comes
    from there, a suction/inlet that it goes there), or an off-page connector (flow in / flow out)."""
    d = e0.direction_from(key)
    if d == "->":
        return "down"
    if d == "<-":
        return "up"
    own = set(topo.nozzles_of.get(ref.qualified_key, ()))
    seen = {ref.qualified_key, key, *own}
    frontier: list[tuple[ItemRef, PipeEdge]] = [(e0.other(key), e0)]
    n = 0
    while frontier and n < limit:
        cur, via = frontier.pop(0)
        n += 1
        ck = cur.qualified_key
        if ck in seen:
            continue
        seen.add(ck)
        owner, nz = owner_of(topo, cur)
        if owner.qualified_key != ck or "equipment" in topo.roles(cur):
            # reaching another item's outlet: flow comes from there into ref; its inlet: flow goes there
            return {"down": "up", "up": "down"}.get(nozzle_side(nz or via.nozzle_at(ck)) or "")
        # the first connector met on the way out decides: flow enters the sheet there, or leaves it
        if isinstance(cur.obj, pc.FlowInPipeOffPageConnector):
            return "up"
        if isinstance(cur.obj, pc.FlowOutPipeOffPageConnector):
            return "down"
        for e in topo.adj.get(ck, ()):
            nxt = e.other(ck)
            if nxt.qualified_key in seen:
                continue
            dd = e.direction_from(ck)
            if dd == "->":
                return "down"
            if dd == "<-":
                return "up"
            frontier.append((nxt, e))
    return None


def first_tagged(
    topo: PlantTopology, ref: ItemRef, sides: dict[str, str | None] | None = None
) -> dict[str | None, list[ItemRef]]:
    """For each nozzle of `ref` (or its own connections), the first tagged item on every branch: walks
    through tees, reducers, spec breaks, off-page links, untagged items; not instrument root valves.
    With `sides`, records for each item found the flow side of its branch ('up', 'down' or None)."""
    starts: list[tuple[str | None, str]] = []
    own_nozzles = [(topo.nozzle_owner[k][1], k) for k in topo.nozzles_of.get(ref.qualified_key, ())]
    for nz, k in own_nozzles:
        starts.append((nz, k))
    starts.append((None, ref.qualified_key))
    out: dict[str | None, list[ItemRef]] = {}
    branch_sides: list[tuple[str | None, list[str]]] = []
    for nz, key in starts:
        found: list[ItemRef] = []
        seen = {key, ref.qualified_key, *(k for _, k in own_nozzles)}
        for e0 in topo.adj.get(key, ()):
            nz0 = nz if nz is not None else e0.nozzle_at(key)
            side = None
            if sides is not None:
                side = nozzle_side(nz0)
                if side is None and isinstance(ref.obj, pc.PipeOffPageConnector) and e0.off_page:
                    # across the link: the far side is where a flow-out connector's line goes on to
                    side = "down" if isinstance(ref.obj, pc.FlowOutPipeOffPageConnector) else "up"
                elif side is None and isinstance(ref.obj, pc.PipeOffPageConnector):
                    side = "up" if isinstance(ref.obj, pc.FlowOutPipeOffPageConnector) else "down"
                if side is None:
                    side = branch_side(topo, ref, key, e0)
            frontier = [e0.other(key)]
            while frontier:
                cur = frontier.pop()
                ck = cur.qualified_key
                if ck in seen:
                    continue
                seen.add(ck)
                owner, _ = owner_of(topo, cur)
                tag = object_tag(owner.obj) if owner.qualified_key != ck else object_tag(cur.obj)
                if isinstance(cur.obj, pc.PipeTee) or (not tag and not isinstance(cur.obj, OpenEnd)):
                    frontier += [e.other(ck) for e in topo.adj.get(ck, ())]
                    continue
                if isinstance(cur.obj, (pc.PipeOffPageConnector,)) or "spec_break" in topo.roles(cur):
                    frontier += [e.other(ck) for e in topo.adj.get(ck, ())]
                    continue
                if tag and tag.upper().startswith(("IV-", "ISV-")):
                    continue
                if isinstance(cur.obj, OpenEnd):
                    continue
                hit = owner if owner.qualified_key != ck else cur
                if all(h.qualified_key != hit.qualified_key for h in found):
                    found.append(hit)
                    if sides is not None and hit.qualified_key not in sides:
                        sides[hit.qualified_key] = side
            if sides is not None:
                branch_sides.append((side, [h.qualified_key for h in found]))
            out.setdefault(nz0, [])
            out[nz0] += [h for h in found if h not in out[nz0]]
            found = []
    # an in-line item with two ends: when the drawing gives the flow at one end, the other end is the other
    # side
    if sides is not None and not own_nozzles and len(branch_sides) == 2:
        (s1, k1), (s2, k2) = branch_sides
        flip = {"up": "down", "down": "up"}
        if s1 and not s2:
            sides.update({k: flip[s1] for k in k2 if sides.get(k) is None})
        elif s2 and not s1:
            sides.update({k: flip[s2] for k in k1 if sides.get(k) is None})
    return out


def flow_side(nozzle: str | None) -> str:
    if not nozzle:
        return ""
    if OUT_LIKE.match(nozzle):
        return "downstream (outlet)"
    if IN_LIKE.match(nozzle):
        return "upstream (inlet)"
    if SUCTION.match(nozzle):
        return "upstream (suction/inlet)"
    if DISCHARGE.match(nozzle):
        return "downstream (discharge/outlet)"
    return ""
