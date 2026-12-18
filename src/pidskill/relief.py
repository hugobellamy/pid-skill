"""Relief devices (`pid relief`): what each protects, by chamber, its inlet path, and where it discharges."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.isolation import BLIND_CLASSES, not_isolation
from pidskill.neighbours import describe, line_key, owner_of
from pidskill.plant import ItemRef
from pidskill.states import is_closed, secured_open
from pidskill.topology import OpenEnd, PipeEdge, PlantTopology
from pidskill.values import clean_value, design_pressures, fmt_quantity, mls_text, object_tag

_DISCHARGE_CLASSES = (pc.Funnel, pc.Silencer, pc.WasteGasEmitter)
# a chamber that is not the process side: a jacket, vacuum annulus or outer vessel, a heating or cooling coil
SECONDARY_WORDS = re.compile(r"JACKET|ANNUL|VACUUM|OUTER|COIL|HEATING|COOLING|TEMPERING|INSULATION", re.I)
# nozzle tags on such a chamber when none is drawn: AN1 (annulus), VJ1 (vacuum jacket), JK1 (jacket)
_SECONDARY_NOZZLE = {"AN": "annulus", "VJ": "vacuum jacket", "JK": "jacket"}
_SECONDARY_NOZZLE_TAG = re.compile(r"^(AN|VJ|JK)\d*[A-Z]?$", re.I)


def nozzle_chamber(nozzle: str | None) -> str | None:
    """The secondary chamber a nozzle's tag names when the drawing gives the nozzle no chamber: `AN1` ->
    `annulus (nozzle AN1)`, `Jacket inlet` -> itself; None for a process nozzle."""
    if not nozzle:
        return None
    m = _SECONDARY_NOZZLE_TAG.match(nozzle.strip())
    if m:
        return f"{_SECONDARY_NOZZLE[m.group(1).upper()]} (nozzle {nozzle})"
    return nozzle if SECONDARY_WORDS.search(nozzle) else None


def _chamber_words(ch) -> str:
    fn = getattr(ch, "chamberFunction", None)
    return " ".join(
        x
        for x in (
            clean_value(getattr(ch, "subTagName", None)) or ch.id,
            fn.value if fn is not None else None,
            mls_text(getattr(ch, "chamberDescription", None)),
        )
        if x
    )


def secondary_chambers(obj) -> list:
    """The item's drawn chambers that are not its process side (jacket, annulus, outer vessel, coil), only
    when it has a process chamber too."""
    chambers = getattr(obj, "chambers", None) or []
    out = [ch for ch in chambers if SECONDARY_WORDS.search(_chamber_words(ch))]
    return out if len(out) < len(chambers) else []


def is_secondary_chamber(obj, chamber: str | None) -> bool:
    """Whether `chamber` (as `relief_sides` names it) is one of the item's non-process chambers: a drawn one
    (`secondary_chambers`), or one named from its nozzle (`nozzle_chamber`)."""
    if not chamber:
        return False

    def name(ch) -> str:
        return clean_value(getattr(ch, "subTagName", None)) or ch.id

    if chamber in {name(ch) for ch in getattr(obj, "chambers", None) or []}:
        return any(name(ch) == chamber for ch in secondary_chambers(obj))
    return bool(SECONDARY_WORDS.search(chamber))


@dataclass
class ReliefSide:
    reaches: list[ItemRef] = field(default_factory=list)  # equipment on this side, nearest first
    paths: dict[str, list[ItemRef]] = field(default_factory=dict)  # valves/blinds on the way to each
    ends: list[str] = field(default_factory=list)  # open ends, vents, stacks, boundaries
    lines: list[str] = field(default_factory=list)
    chambers: dict[str, str | None] = field(default_factory=dict)  # the chamber reached on each item

    @property
    def valves(self) -> list[ItemRef]:
        return self.paths.get(self.reaches[0].qualified_key, []) if self.reaches else self.end_valves

    end_valves: list[ItemRef] = field(default_factory=list)

    @property
    def is_discharge(self) -> bool:
        return not self.reaches or any("FL" in e or "flare" in e.lower() for e in self.ends)


def relief_sides(topo: PlantTopology, relief: ItemRef, limit: int = 80) -> list[ReliefSide]:
    """The two sides of a relief device: the equipment each reaches (nearest first, with the valves and blinds
    on the shortest way to it) and its ends (vents, stacks, boundaries)."""
    sides = []
    for e in topo.adj.get(relief.qualified_key, ()):
        side = ReliefSide()
        start = e.other(relief.qualified_key)
        seen = {relief.qualified_key, start.qualified_key}
        frontier: list[tuple[ItemRef, PipeEdge, list[ItemRef]]] = [(start, e, [])]
        n = 0
        while frontier and n < limit:
            cur, via, path = frontier.pop(0)
            n += 1
            ln = line_key(via.line_number)
            if ln and ln not in side.lines:
                side.lines.append(ln)
            owner, _ = owner_of(topo, cur)
            roles = topo.roles(cur)
            if owner.qualified_key != cur.qualified_key or "equipment" in roles:
                if isinstance(owner.obj, _DISCHARGE_CLASSES) or "flare" in roles:
                    side.ends.append(describe(topo, owner))
                    side.end_valves = side.end_valves or path
                elif owner.qualified_key not in side.paths:
                    side.reaches.append(owner)
                    side.paths[owner.qualified_key] = path
                    own = topo.nozzle_owner.get(cur.qualified_key)
                    side.chambers[owner.qualified_key] = (
                        (own[2] if own else None)
                        or via.chamber_at(cur.qualified_key)
                        or nozzle_chamber((own[1] if own else None) or via.nozzle_at(cur.qualified_key))
                    )
                continue
            if isinstance(cur.obj, (OpenEnd, *_DISCHARGE_CLASSES)):
                side.ends.append(describe(topo, cur))
                side.end_valves = side.end_valves or path
                continue
            if "relief" in roles:
                continue
            if roles & {"valve"} or isinstance(cur.obj, BLIND_CLASSES):
                path = [*path, cur]
            nxt = [
                x
                for x in topo.adj.get(cur.qualified_key, ())
                if x.other(cur.qualified_key).qualified_key not in seen
            ]
            if not nxt and isinstance(cur.obj, pc.PipeOffPageConnector):
                side.ends.append(describe(topo, cur))
                side.end_valves = side.end_valves or path
            for x in nxt:
                seen.add(x.other(cur.qualified_key).qualified_key)
                frontier.append((x.other(cur.qualified_key), x, path))
        sides.append(side)
    return sides


_THERMAL_PREFIX = re.compile(r"^(?:TSV|TRV|TPSV|TRSV|TR)$")


def is_thermal_relief(topo: PlantTopology, ref: ItemRef) -> bool:
    """A thermal relief valve (TSV, TRV): it protects blocked-in liquid against expansion, not an item's
    pressure window. By its tag's letter code, or an overlay service naming it thermal."""
    if _THERMAL_PREFIX.match((object_tag(ref.obj) or "").split("-")[0].upper()):
        return True
    ov = topo.plant.override_for(ref)
    return bool(ov and ov.service and "thermal" in ov.service.lower())


def protected_side(sides: list[ReliefSide]) -> tuple[ReliefSide | None, ReliefSide | None]:
    prot = [s for s in sides if not s.is_discharge]
    dis = [s for s in sides if s.is_discharge]
    if len(prot) == 1:
        return prot[0], (dis[0] if dis else None)
    if len(prot) > 1:  # both sides reach equipment: the one reaching fewer items is likely the protected one
        prot.sort(key=lambda s: len(s.reaches))
        return prot[0], prot[1]
    return None, (dis[0] if dis else None)


def format_relief(topo: PlantTopology, queries: list[str]) -> str:
    devices = topo.list_by_type("relief")
    wanted: list[ItemRef] = []
    targets: list[ItemRef] = []
    for q in queries:
        r = topo.plant.resolve_one(q)
        (wanted if "relief" in topo.roles(r) else targets).append(r)
    rows = []
    for d in devices:
        if wanted and d.qualified_key not in {w.qualified_key for w in wanted} and not targets:
            continue
        prot, dis = protected_side(relief_sides(topo, d))
        if targets and not (
            prot and prot.reaches and any(prot.reaches[0].qualified_key == t.qualified_key for t in targets)
        ):
            if not any(d.qualified_key == w.qualified_key for w in wanted):
                continue
        rows.append((d, prot, dis))
    if targets:  # devices on the item itself first; those reaching it only through a valve apart

        def through_control(x) -> bool:  # a control, check or normally-closed valve between: not direct
            return bool(x[1] and any(not_isolation(topo, v) or is_closed(topo, v) for v in x[1].valves))

        direct = [x for x in rows if not through_control(x)]
        indirect = [x for x in rows if through_control(x)]
        rows = direct + indirect
        n_direct = len(direct)
    else:
        n_direct = len(rows)
    if not rows:
        return "No relief devices found" + (f" for {', '.join(queries)}" if queries else "") + "."
    out = [
        f"Relief devices ({n_direct}): what each protects (its inlet side), the valves and blinds in that "
        "path, and where it discharges:"
    ]
    for i, (d, prot, dis) in enumerate(rows):
        if targets and i == n_direct:
            out.append(
                f"Apart ({len(rows) - n_direct}; context, not answer items): devices that reach it only "
                "through a control valve, regulator, check valve or normally-closed valve (NC, LC, CSC). "
                "They protect that valve's other side or stand by; count them only if asked for every device "
                "that could relieve it:"
            )
        sp = clean_value(getattr(d.obj, "setPressureHigh", None))
        ov = topo.plant.override_for(d)
        set_txt = fmt_quantity(sp) or (
            ov.set_pressure.format() if ov and ov.set_pressure else "no set pressure"
        )
        thermal = is_thermal_relief(topo, d)
        out.append(
            f"  {describe(topo, d)} set {set_txt} [{d.sheet_id}]" + (" (thermal relief)" if thermal else "")
        )
        # a thermal relief on piping between two process items: it protects the piping it sits on, and the
        # item on its far side is no discharge destination unless the drawing shows one
        between = thermal and prot is not None and dis is not None and not dis.is_discharge
        if between:
            near = ", ".join(object_tag(x.obj) or x.object_id for x in (prot.reaches[:1] + dis.reaches[:1]))
            out.append(
                f"      protects: the piping it sits on ({', '.join(prot.lines[:3]) or 'no line number'}); "
                f"nearest equipment either side: {near}"
            )
            out.append(
                "      discharges to: not drawn (atmosphere, a drain or back into the line: check the sheet)"
            )
            continue
        if prot:
            items = []
            for x in prot.reaches[:3]:
                dps = design_pressures(x.obj)
                ch = prot.chambers.get(x.qualified_key)
                multi = len(getattr(x.obj, "chambers", None) or []) > 1
                on = f" on chamber {ch}" if ch and (multi or is_secondary_chamber(x.obj, ch)) else ""
                items.append(
                    f"{object_tag(x.obj) or x.object_id}{on}"
                    + (f" (design {'/'.join(f'{p:g}' for p in dps)} barg)" if dps else "")
                )
            more = (
                f" (further on: {', '.join(object_tag(x.obj) or '?' for x in prot.reaches[3:6])})"
                if len(prot.reaches) > 3
                else ""
            )
            out.append(f"      protects (nearest first): {', '.join(items) or '-'}{more}")
            if prot.valves:
                bad = [v for v in prot.valves if not secured_open(topo, v)]
                out.append(
                    f"      inlet path to {object_tag(prot.reaches[0].obj)}: "
                    + ", ".join(describe(topo, v) for v in prot.valves)
                    + (
                        f"; could isolate the relief (not locked or car-sealed open): "
                        f"{', '.join(object_tag(v.obj) or v.object_id for v in bad)}"
                        if bad
                        else "; all secured open"
                    )
                )
            else:
                out.append("      inlet path: no valve")
        if dis:
            tail = dis.ends or [object_tag(x.obj) or x.object_id for x in dis.reaches]
            vtxt = f" via {', '.join(describe(topo, v) for v in dis.valves)}" if dis.valves else ""
            out.append(f"      discharges to: {', '.join(tail[:3]) or '?'}{vtxt}")
    if targets:
        covered = {p.reaches[0].qualified_key for _, p, _ in rows if p and p.reaches}
        bare = [object_tag(t.obj) for t in targets if t.qualified_key not in covered]
        if bare:
            out.append(f"No relief device found on: {', '.join(t or '?' for t in bare)}")
    return "\n".join(out)
