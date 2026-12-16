"""Pressure windows per protected item: operating < high alarm < high-high trip < relief set <= design."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.compare import col_unit, pick, read_table
from pidskill.isolation import not_isolation
from pidskill.plant import ItemRef
from pidskill.relief import (
    is_secondary_chamber,
    is_thermal_relief,
    protected_side,
    relief_sides,
    secondary_chambers,
)
from pidskill.states import is_closed, valve_state
from pidskill.topology import InstrumentInfo, PlantTopology
from pidskill.values import clean_value, design_pressures, fmt_quantity, object_tag, pressure_barg

_SET_COLS = ("set_pressure", "set_pressure_barg", "set_point_pressure")
_DESIGN_COLS = ("design_pressure", "design_pressure_barg", "pdes")


def _fuzzy(cols: list[str], key: str, *words: tuple[str, ...], avoid: str = "") -> str | None:
    """The first column (not the key) holding every word of one of *words*, and not *avoid*."""
    for col in cols:
        if col != key and not (avoid and avoid in col) and any(all(w in col for w in ws) for ws in words):
            return col
    return None


def _kind(tag: str) -> str | None:
    letters = tag.split("-")[0].upper()
    if not letters.startswith("P") or letters.startswith(("PI", "PT", "PG", "PC", "PV", "PE", "PDI", "PDT")):
        return None
    if "L" in letters[1:] and "H" not in letters[1:]:
        return None
    if letters.endswith("HH") or letters in ("PSH", "PZH", "PZSH"):
        return "trip"
    if letters.endswith("H"):
        return "alarm"
    return None


@dataclass
class Window:
    item: ItemRef
    operating: float | None = None
    design: float | None = None
    alarms: list[tuple[str, float | None]] = field(default_factory=list)
    trips: list[tuple[str, float | None]] = field(default_factory=list)
    reliefs: list[tuple[str, float | None]] = field(default_factory=list)  # on the item's process chamber
    thermal: list[tuple[str, float | None]] = field(default_factory=list)  # TSVs: listed apart
    other_chamber: list[tuple[str, str, float | None]] = field(default_factory=list)  # (tag, chamber, set)
    apart: list[str] = field(default_factory=list)  # only through a control, check or normally-closed valve
    notes: list[str] = field(default_factory=list)


def _secondary_chambers(obj) -> dict[str, float | None]:
    """The item's chambers that are not its process side, by name, with their upper design pressure (barg);
    only when the item has a process chamber too."""
    return {
        clean_value(getattr(ch, "subTagName", None)) or ch.id: pressure_barg(
            fmt_quantity(getattr(ch, "upperLimitDesignPressure", None))
        )
        for ch in secondary_chambers(obj)
    }


def _process_design(obj) -> float | None:
    """The highest upper design pressure over the item's process chambers (all chambers but jackets, annuli,
    coils), or the item's own."""
    secondary = _secondary_chambers(obj)
    vals = [
        pressure_barg(fmt_quantity(getattr(ch, "upperLimitDesignPressure", None)))
        for ch in getattr(obj, "chambers", None) or []
        if (clean_value(getattr(ch, "subTagName", None)) or ch.id) not in secondary
    ]
    vals = [v for v in vals if v is not None]
    if vals:
        return max(vals)
    dps = design_pressures(obj)
    return max(dps) if dps else None


def _lists(paths: list[Path]) -> tuple[dict, dict, dict]:
    """equipment: tag -> (operating, design); instruments: tag -> set point; relief: tag -> set pressure."""
    eq: dict[str, tuple[float | None, float | None]] = {}
    inst: dict[str, float | None] = {}
    rel: dict[str, float | None] = {}
    for p in paths:
        rows = read_table(p)
        cols = sorted({c for r in rows for c in r})
        key = pick(cols, ("tag", "item", "item_tag"))
        if not key:
            continue
        set_col = pick(cols, _SET_COLS) or _fuzzy(
            cols,
            key,
            ("set", "press"),
            ("set", "barg"),
            ("set", "stamp"),
            ("set", "kpa"),
            ("set", "psi"),
            avoid="point",
        )
        dp_col = pick(cols, _DESIGN_COLS) or _fuzzy(cols, key, ("design", "press"))
        op_col = pick(cols, ("operating_pressure", "op_pressure", "operating_pressure_barg"))
        sp_col = pick(cols, ("setpoint", "set_point", "trip_setpoint", "alarm_setpoint"))
        for r in rows:
            t = r.get(key)
            if not t:
                continue
            if set_col and (r.get(set_col) or "protects" in cols):
                rel[t] = pressure_barg(r.get(set_col), col_unit(set_col))
            elif dp_col or op_col:
                eq[t] = (
                    pressure_barg(r.get(op_col)) if op_col else None,
                    pressure_barg(r.get(dp_col), col_unit(dp_col)) if dp_col else None,
                )
            elif sp_col:
                inst[t] = pressure_barg(r.get(sp_col), default_unit="?")
    return eq, inst, rel


def _watchers(
    topo: PlantTopology, item: ItemRef, pressure: list[tuple[str, InstrumentInfo, str]]
) -> list[ItemRef]:
    """Instruments drawn on the item, and the alarm/trip functions of their loops (same loop or number).
    *pressure*: every pressure instrument (tag starting P) as (key, info, number)."""
    direct = list(topo.instruments_for_item.get(item.qualified_key, ()))
    keys = {r.qualified_key for r in direct}
    # alarm and trip functions numbered like a pressure instrument on the item (PT-110 -> PAH-110)
    numbers = {
        (object_tag(r.obj) or "").split("-", 1)[-1]
        for r in direct
        if (object_tag(r.obj) or "").startswith("P")
    }
    loops = {
        topo.instruments[r.qualified_key].loop_number
        for r in direct
        if r.qualified_key in topo.instruments and (object_tag(r.obj) or "").startswith("P")
    }
    loops.discard(None)
    for k, info, number in pressure:
        if k in keys:
            continue
        if info.loop_number in loops or number in numbers:
            direct.append(info.ref)
            keys.add(k)
    return direct


def windows(topo: PlantTopology, lists: list[Path]) -> list[Window]:
    eq, inst, rel = _lists(lists)
    by_item: dict[str, Window] = {}
    for d in topo.list_by_type("relief"):
        prot, _ = protected_side(relief_sides(topo, d))
        if not prot or not prot.reaches:
            continue
        item = prot.reaches[0]
        w = by_item.setdefault(item.qualified_key, Window(item))
        dtag = object_tag(d.obj) or d.object_id
        drawn = pressure_barg(fmt_quantity(clean_value(getattr(d.obj, "setPressureHigh", None))))
        sp = rel[dtag] if rel.get(dtag) is not None else drawn  # a blank cell keeps the drawn set pressure
        chamber = prot.chambers.get(item.qualified_key)
        passed = [
            object_tag(v.obj) or v.object_id
            if not_isolation(topo, v)
            else f"{object_tag(v.obj) or v.object_id} ({valve_state(topo, v)})"
            for v in prot.valves
            if not_isolation(topo, v) or is_closed(topo, v)
        ]
        if passed:  # it protects that valve's other side, or stands by behind a closed valve
            w.apart.append(f"{dtag} via {', '.join(passed)}")
            continue
        if is_thermal_relief(topo, d):
            w.thermal.append((dtag, sp))
        elif is_secondary_chamber(item.obj, chamber):
            w.other_chamber.append((dtag, chamber, sp))
        else:
            w.reliefs.append((dtag, sp))
        if dtag in rel and drawn is not None and rel[dtag] is not None and abs(rel[dtag] - drawn) > 1e-3:
            w.notes.append(f"{dtag}: list {rel[dtag]:g} barg, drawn {drawn:g} barg")
        if isinstance(d.obj, pc.RuptureDisc):
            w.notes.append(f"{dtag} is a bursting disc")
    pressure = [
        (k, info, tag.split("-", 1)[-1])
        for k, info in topo.instruments.items()
        if (tag := object_tag(info.ref.obj) or "").startswith("P")
    ]
    for w in by_item.values():
        tag = object_tag(w.item.obj) or ""
        op, des = eq.get(tag, (None, None))
        w.operating, w.design = op, des if des is not None else _process_design(w.item.obj)
        seen = set()
        for r in _watchers(topo, w.item, pressure):
            t = object_tag(r.obj) or ""
            k = _kind(t)
            if not k or t in seen:
                continue
            seen.add(t)
            (w.alarms if k == "alarm" else w.trips).append((t, inst.get(t)))
    return list(by_item.values())


def _has_window(w: Window) -> bool:
    """Not an item reached only by thermal reliefs or by devices on another of its chambers."""
    return bool(w.reliefs or w.alarms or w.trips or not (w.thermal or w.other_chamber or w.apart))


def _min(vals: list[tuple[str, float | None]]) -> tuple[str, float] | None:
    have = [(t, v) for t, v in vals if v is not None]
    return min(have, key=lambda x: x[1]) if have else None


def _fmt(v: float | None) -> str:
    return "?" if v is None else f"{v:g}"


def format_window(topo: PlantTopology, lists: list[str]) -> str:
    every = windows(topo, [Path(p) for p in lists])
    ws = [w for w in every if _has_window(w)]
    out = [
        f"Pressure windows of the {len(ws)} items a relief device protects (barg; lowest alarm, trip, set):"
    ]
    bad = []
    for w in sorted(ws, key=lambda w: object_tag(w.item.obj) or ""):
        tag = object_tag(w.item.obj) or w.item.object_id
        a, t, r = _min(w.alarms), _min(w.trips), _min(w.reliefs)
        chain = [
            ("operating", w.operating),
            ("alarm", a[1] if a else None),
            ("trip", t[1] if t else None),
            ("relief", r[1] if r else None),
            ("design", w.design),
        ]
        known = [(n, v) for n, v in chain if v is not None]
        broken = []
        for (n1, v1), (n2, v2) in zip(known, known[1:], strict=False):
            if n1 == "relief" and n2 == "design":
                continue  # every device is checked against design below, not only the lowest
            if (n2 == "design" and v1 > v2 + 1e-9) or (n2 != "design" and v1 >= v2 - 1e-9):
                broken.append(f"{n1} {v1:g} {'>' if n2 == 'design' else '>='} {n2} {v2:g}")
        if w.design is not None:
            broken += [
                f"relief {x} {v:g} > design {w.design:g}" for x, v in w.reliefs if v and v > w.design + 1e-9
            ]
        sec = _secondary_chambers(w.item.obj)
        for x, ch, v in w.other_chamber:
            if v is not None and sec.get(ch) is not None and v > sec[ch] + 1e-9:
                broken.append(f"relief {x} {v:g} > {ch} design {sec[ch]:g}")
        out.append(
            f"  {tag} [{w.item.sheet_id}]: operating {_fmt(w.operating)} < alarm "
            f"{_fmt(a[1] if a else None)}{f' ({a[0]})' if a else ''} < trip {_fmt(t[1] if t else None)}"
            f"{f' ({t[0]})' if t else ''} < relief {_fmt(r[1] if r else None)}{f' ({r[0]})' if r else ''}"
            f" <= design {_fmt(w.design)}" + (f"  -> OUT OF ORDER: {'; '.join(broken)}" if broken else "")
        )
        detail = []
        if w.alarms or w.trips:
            detail.append("alarms/trips: " + ", ".join(f"{x}={_fmt(v)}" for x, v in w.alarms + w.trips))
        if w.reliefs:
            detail.append("relief: " + ", ".join(f"{x}={_fmt(v)}" for x, v in w.reliefs))
        if w.thermal:
            detail.append(
                "thermal relief (apart: blocked-in liquid, not the window): "
                + ", ".join(f"{x}={_fmt(v)}" for x, v in w.thermal)
            )
        if w.other_chamber:
            detail.append(
                "other chamber (context): "
                + ", ".join(f"{x} on {ch}={_fmt(v)}" for x, ch, v in w.other_chamber)
            )
        if w.apart:
            detail.append(
                "apart (context: only through a control, check or normally-closed valve): "
                + ", ".join(w.apart)
            )
        detail += w.notes
        out.append("      " + "; ".join(detail))
        if broken:
            bad.append(tag if (w.alarms or w.trips) else f"{tag} (no alarm)")
        if not w.alarms and not w.trips:
            out[-2] += "  (no high pressure alarm or trip drawn on it)"
    apart = [w for w in every if not _has_window(w)]
    if apart:
        out.append(
            "No process window (only thermal reliefs, devices on another chamber, or devices behind a "
            "control, check or normally-closed valve; context): "
            + ", ".join(
                f"{object_tag(w.item.obj) or w.item.object_id} ("
                + ", ".join(
                    [x for x, _ in w.thermal] + [f"{x} on {ch}" for x, ch, _ in w.other_chamber] + w.apart
                )
                + ")"
                for w in sorted(apart, key=lambda w: object_tag(w.item.obj) or "")
            )
        )
    out.append(
        f"Out of order: {', '.join(bad) or 'none'}. '?' = no value in the drawings or the lists given "
        "(pass the equipment, instrument and relief lists with --lists)."
    )
    return "\n".join(out)
