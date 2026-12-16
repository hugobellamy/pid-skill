"""Isolation (`pid isolate`): boundary valves, trapped equipment, a permit plan's leak paths, and blinds."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.neighbours import describe, owner_of
from pidskill.plant import ItemRef
from pidskill.roles import CONTROL_PREFIX
from pidskill.states import is_closed
from pidskill.topology import OpenEnd, PlantTopology
from pidskill.values import clean_value, object_tag

BLIND_CLASSES = (pc.BlindFlange, pc.LineBlind)
_OPEN_CLASSES = (
    (pc.Funnel, pc.Silencer, pc.WasteGasEmitter, pc.Flare)
    if hasattr(pc, "Flare")
    else (pc.Funnel, pc.Silencer, pc.WasteGasEmitter)
)


def not_isolation(topo: PlantTopology, ref: ItemRef) -> str | None:
    """Why a valve is no isolation point: a check valve, or a control valve or regulator (by its tag's letter
    code, e.g. FV, PCV, LCV, or by being a bare operated valve without a block-valve class)."""
    roles = topo.roles(ref)
    if "check_valve" in roles:
        return "check valve"
    tag = object_tag(ref.obj) or ""
    prefix = tag.split("-")[0].upper()
    if CONTROL_PREFIX.match(prefix):
        return "control valve or regulator"
    if type(ref.obj) is pc.OperatedValve and not prefix.startswith(
        ("HV", "XV", "ZV", "SDV", "ESD", "BDV", "MOV")
    ):
        return "control valve or regulator"
    return None


@dataclass
class Boundary:
    valve: ItemRef
    branch: str  # process, drain, vent, capped, open end, instrument, dead end
    passed: list[str] = field(default_factory=list)  # control/check valves passed on the way
    beyond: str = ""


_DRAIN_WORDS = re.compile(r"\b(DRAIN|DRAINS|SUMP|SEWER|OILY WATER|CLOSED DRAIN|OPEN DRAIN|BLOWDOWN PIT)\b")
_VENT_WORDS = re.compile(r"\b(VENT|VENTS|FLARE|ATMOSPHERE|ATM|SCRUBBER|STACK|VENT HEADER)\b")


def _branch_kind(topo: PlantTopology, valve: ItemRef, came: str, limit: int = 8) -> tuple[str, str]:
    """What lies beyond a boundary valve: a drain (funnel, a drain or sump connection), a vent (silencer,
    stack, flare, a vent or flare connection), capped (a blind), an open end, an instrument connection, or a
    process connection (equipment or a long run)."""
    seen = {valve.qualified_key, came}
    frontier = [valve.qualified_key]
    for _ in range(limit):
        nxt = []
        for k in frontier:
            for e in topo.adj.get(k, ()):
                o = e.other(k)
                ok = o.qualified_key
                if ok in seen:
                    continue
                seen.add(ok)
                owner, _ = owner_of(topo, o)
                if isinstance(o.obj, BLIND_CLASSES):
                    return "capped", describe(topo, o)
                if isinstance(o.obj, pc.Funnel):
                    return "drain", describe(topo, o)
                if isinstance(o.obj, (pc.Silencer, pc.WasteGasEmitter)) or "flare" in topo.roles(o):
                    return "vent", describe(topo, o)
                if isinstance(o.obj, OpenEnd):
                    return "open end", ""
                if owner.qualified_key != ok or "equipment" in topo.roles(o):
                    return "process", describe(topo, owner)
                if isinstance(o.obj, pc.PipeOffPageConnector):
                    text = (clean_value(o.obj.pipeConnectorNumber) or "").upper()
                    if _DRAIN_WORDS.search(text):
                        return "drain", describe(topo, o)
                    if _VENT_WORDS.search(text):
                        return "vent", describe(topo, o)
                    if not any(x.off_page for x in topo.adj.get(ok, ())):
                        return "process", describe(topo, o)
                nxt.append(ok)
        frontier = nxt
        if not frontier:
            # a dead end with nothing on it: an instrument connection (root valve) or a capped stub
            tag = object_tag(valve.obj) or ""
            if tag.upper().startswith(("IV", "RV-", "ISV")) or topo.instruments_for_item.get(
                valve.qualified_key
            ):
                return "instrument", ""
            return "dead end", ""
    return "process", ""


def isolation(topo: PlantTopology, targets: list[ItemRef], close: set[str] | None = None) -> dict:
    """Walk out from the targets to the valves that bound them. Check valves and control valves are passed
    (they are no isolation); with `close` (a proposed plan, by qualified key) only the listed valves bound the
    section. `unused`: the listed keys the section never reaches."""
    keys = {t.qualified_key for t in targets}
    keys |= {k for t in targets for k in topo.nozzles_of.get(t.qualified_key, ())}
    res: dict = {
        "boundary": [],
        "leaks": [],
        "proposed_no_isolation": [],
        "trapped": [],
        "relief": [],
        "open_ends": [],
        "unused": [],
    }
    seen = set(keys)
    queue: list[tuple[str, list[str]]] = [(k, []) for k in keys]
    hit_close: set[str] = set()
    while queue:
        key, passed = queue.pop(0)
        for e in topo.adj.get(key, ()):
            o = e.other(key)
            ok = o.qualified_key
            if ok in seen:
                continue
            seen.add(ok)
            tag = object_tag(o.obj) or ""
            roles = topo.roles(o)
            owner, _nz = owner_of(topo, o)
            if "relief" in roles:
                res["relief"].append(o)
                continue
            if roles & {"valve"}:
                why = not_isolation(topo, o)
                listed = close is not None and ok in close
                if listed:
                    hit_close.add(ok)
                if why:
                    if listed:
                        res["proposed_no_isolation"].append((o, why))
                    queue.append((ok, [*passed, f"{tag} ({why})"]))
                    continue
                kind, beyond = _branch_kind(topo, o, key)
                side = "boundary" if close is None or listed else "leaks"
                res[side].append(Boundary(o, kind, passed, beyond))
                continue
            if owner.qualified_key != ok or ("equipment" in roles and ok not in keys):
                if owner.qualified_key not in keys and all(
                    t.qualified_key != owner.qualified_key for t in res["trapped"]
                ):
                    res["trapped"].append(owner)
                # carry on through the trapped item's other connections
                for k2 in topo.nozzles_of.get(owner.qualified_key, ()):
                    if k2 not in seen:
                        seen.add(k2)
                        queue.append((k2, passed))
                if owner.qualified_key not in seen:
                    seen.add(owner.qualified_key)
                    queue.append((owner.qualified_key, passed))
                continue
            if isinstance(o.obj, (OpenEnd, *_OPEN_CLASSES, *BLIND_CLASSES)) or (
                isinstance(o.obj, pc.PipeOffPageConnector) and len(topo.adj.get(ok, ())) <= 1
            ):
                res["open_ends"].append(o)
                continue
            queue.append((ok, passed))
    if close is not None:
        res["unused"] = sorted(close - hit_close)
    return res


def blinds(topo: PlantTopology, targets: list[ItemRef]) -> list[tuple[str, ItemRef | None, list[ItemRef]]]:
    """Positive isolation: on each connection out of the targets, the nearest blind or spade, passing valves.
    Returns (first item on the connection, the blind or None, the valves passed to it: none without one)."""
    keys = {t.qualified_key for t in targets}
    keys |= {k for t in targets for k in topo.nozzles_of.get(t.qualified_key, ())}
    out = []
    for k in sorted(keys):
        for e in topo.adj.get(k, ()):
            o = e.other(k)
            if o.qualified_key in keys or isinstance(o.obj, pc.ProcessInstrumentationFunction):
                continue
            seen = set(keys) | {o.qualified_key}
            frontier = [(o, [])]
            found: ItemRef | None = None
            valves: list[ItemRef] = []
            first = describe(topo, o)
            while frontier and found is None:
                cur, vs = frontier.pop(0)
                if isinstance(cur.obj, BLIND_CLASSES) or "spectacle" in type(cur.obj).__name__.lower():
                    found, valves = cur, vs
                    break
                owner, _ = owner_of(topo, cur)
                if owner.qualified_key != cur.qualified_key or "equipment" in topo.roles(cur):
                    continue
                nvs = [*vs, cur] if topo.roles(cur) & {"valve"} else vs
                for e2 in topo.adj.get(cur.qualified_key, ()):
                    o2 = e2.other(cur.qualified_key)
                    if o2.qualified_key not in seen:
                        seen.add(o2.qualified_key)
                        frontier.append((o2, nvs))
            out.append((first, found, valves))
    return out


def format_isolation(
    topo: PlantTopology, queries: list[str], close: list[str] | None = None, positive: bool = False
) -> str:
    targets = [topo.plant.resolve_one(q) for q in queries]
    names = ", ".join(object_tag(t.obj) or t.object_id for t in targets)
    if positive:
        out = [f"Positive isolation of {names}: the nearest blind on each connection (valves passed):"]
        for first, blind, valves in blinds(topo, targets):
            vtxt = ", ".join(describe(topo, v) for v in valves) or "none"
            if blind is None:
                out.append(f"  connection via {first}: NO BLIND before other equipment or the end")
            else:
                st = "already closed" if is_closed(topo, blind) else "to be turned/closed"
                out.append(
                    f"  connection via {first}: {describe(topo, blind)} -> {st}; valves passed: {vtxt}"
                )
        out.append(
            "A blind drawn normally closed (NC/LC/CSC) is already closed; one drawn open must be turned."
        )
        return "\n".join(out)
    plan = {c: topo.plant.resolve_one(c) for c in close or ()}  # typos raise; S1:V-101, v-101, ids all work
    res = isolation(topo, targets, {r.qualified_key for r in plan.values()} if close else None)
    out = [
        f"Isolate {names}" + (f" with the proposed valves closed: {', '.join(close)}" if close else "") + ":"
    ]

    def bline(b: Boundary) -> str:
        via = f"; passing {', '.join(b.passed)}" if b.passed else ""
        beyond = f"; beyond it: {b.beyond}" if b.beyond else ""
        return f"  {describe(topo, b.valve)} [{b.branch}{beyond}{via}]"

    title = (
        "Proposed valves that bound the section" if close else "Close (the nearest block valve on each route)"
    )
    out.append(f"{title} ({len(res['boundary'])}):")
    out += [bline(b) for b in res["boundary"]]
    if res["proposed_no_isolation"]:
        out.append("Proposed valves that are no isolation (fluid passes them):")
        for v, why in res["proposed_no_isolation"]:
            vtag = object_tag(v.obj)
            nxt = [
                b for b in res["boundary"] + res["leaks"] if any(p.split(" (")[0] == vtag for p in b.passed)
            ]
            behind = (
                f"; the block valve behind it: {', '.join(object_tag(b.valve.obj) or '' for b in nxt)}"
                if nxt
                else ""
            )
            out.append(f"  {describe(topo, v)}: {why}{behind}")
    if close is not None:
        out.append(
            f"Leak paths: block valves NOT in the plan that the section still reaches ({len(res['leaks'])}):"
        )
        order = {
            "process": 0,
            "drain": 1,
            "vent": 1,
            "open end": 1,
            "capped": 2,
            "dead end": 2,
            "instrument": 3,
        }
        out += [bline(b) for b in sorted(res["leaks"], key=lambda b: order.get(b.branch, 9))] or ["  none"]
        if res["unused"]:
            unused = [q for q, r in plan.items() if r.qualified_key in res["unused"]]
            out.append(
                f"Proposed valves the section never reaches: {', '.join(unused)} (not a boundary of "
                "this section, and not a 'no isolation' valve either: just not needed)"
            )
    if res["trapped"]:
        out.append("Blocked in with the target: " + ", ".join(describe(topo, t) for t in res["trapped"]))
    if res["relief"]:
        out.append(
            "Relief devices inside the section: " + ", ".join(describe(topo, r) for r in res["relief"])
        )
    if res["open_ends"]:
        out.append(
            "Reached with no valve between (open ends, funnels, vents, blinds, boundaries): "
            + ", ".join(describe(topo, r) for r in res["open_ends"])
        )
    out.append(
        "Check and control valves (FV, PCV, LCV...) are passed: they are no isolation. Branch kinds: drain"
        " (funnel, drain or sump), vent (silencer, stack, flare, vent), capped (a blind), open end."
    )
    return "\n".join(out)
