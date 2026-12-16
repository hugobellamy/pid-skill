"""Compact, agent-friendly plain-text formatters for P&ID queries."""

from __future__ import annotations

import re
from collections import Counter
from enum import Enum
from pathlib import Path

from pydexpi.loaders.error_registry import ErrorLevels
from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.pydexpi_classes import PhysicalQuantity, PyDexpiBaseModel
from pydexpi.toolkits import base_model_utils as bmu
from pydexpi.toolkits.display_name import humanize_class_name
from pydexpi.validation import validate as dexpi_validate

from pidskill.neighbours import VENT_DRAIN, describe, first_tagged, flow_side, short_class
from pidskill.overlay import overlay_keys, validate_overlay_file
from pidskill.plant import AmbiguousReferenceError, ItemRef, Plant, PlantLookupError, Sheet
from pidskill.roles import KNOWN_ROLES, held_class
from pidskill.states import valve_state
from pidskill.topology import OpenEnd, PipeEdge, PlantTopology, ReachHit, TripEntry
from pidskill.values import clean_value, fmt_quantity, mls_text, object_tag

_OFF_PAGE = (pc.PipeOffPageConnector, pc.SignalOffPageConnector)
_HIDDEN = (pc.Nozzle, pc.PipingNode, pc.Chamber)


def _cap(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3].rstrip() + "..."


def _class_name(ref: ItemRef) -> str:
    """`globe valve`, or the class it was drawn as when DEXPI has none."""
    held = held_class(ref.obj)
    return held.replace("_", " ") if held else humanize_class_name(ref.dexpi_type).lower()


def _label(ref: ItemRef) -> str:
    """`[S1] T-101 (Tank)`: sheet (multi-sheet plants only), tag or id, and class."""
    prefix = f"[{ref.sheet_id}] " if ref.multi_sheet else ""
    return f"{prefix}{ref.tag or ref.object_id} ({humanize_class_name(ref.dexpi_type)})"


def layers_line(plant: Plant) -> str:
    """Which of the two levels the plant has: 1 DEXPI sheets, 2 the `plant.pid.json` overlay."""
    return "Layers: 1 DEXPI" + (f", 2 {plant.overlay_path.name}" if plant.overlay_path else "")


def documents_dir(plant: Plant) -> Path | None:
    """The `documents/` folder of the plant's issue: in the plant folder, or beside it."""
    for d in (plant.root / "documents", plant.root.parent / "documents"):
        if d.is_dir():
            return d
    return None


def documents_line(plant: Plant) -> str | None:
    """`Documents (2): datasheet.pdf (12 KB), ...`: the files beside the plant, with sizes, and how to read
    them."""
    d = documents_dir(plant)
    files = sorted(q for q in d.rglob("*") if q.is_file() and not q.name.startswith(".")) if d else []
    if not files:
        return None
    shown = [f"{q.relative_to(d)} ({max(1, round(q.stat().st_size / 1024))} KB)" for q in files[:12]]
    more = f", +{len(files) - 12} more" if len(files) > 12 else ""
    return (
        f"Documents ({len(files)}): {', '.join(shown)}{more}\n"
        "  Query with pid doc PATH FILE --find WORD (not cat)"
    )


_SUFFIX = re.compile(r"^(.*\d)([A-Z])$")


def _merge_suffixes(devs: list[tuple[str, str]]) -> list[str]:
    """`PSV-113A 10`, `PSV-113B 10` -> `PSV-113A/B 10`: twins with the same value in one entry."""
    out: list[tuple[str, list[str], str]] = []
    for tag, val in devs:
        m = _SUFFIX.match(tag)
        if m and out and out[-1][0] == m.group(1) and out[-1][2] == val and out[-1][1]:
            out[-1][1].append(m.group(2))
        elif m:
            out.append((m.group(1), [m.group(2)], val))
        else:
            out.append((tag, [], val))
    return [f"{base}{'/'.join(sfx)}" + (f" {val}" if val else "") for base, sfx, val in out]


def _off_page_summary(plant: Plant) -> str | None:
    if not (plant.off_page_links or plant.unmatched_off_page):
        return None
    ext = sum(1 for u in plant.unmatched_off_page if u.reason == "external")
    bad = len(plant.unmatched_off_page) - ext
    return f"Off-page links: {len(plant.off_page_links)} stitched, {ext} external boundary" + (
        f", {bad} UNMATCHED" if bad else ""
    )


def format_info(topo: PlantTopology) -> str:
    """Overview of the plant: sheets, counts, equipment, relief, fluids, off-page links, interlocks, areas."""
    plant = topo.plant
    lines = [f"Plant: {plant.name}", layers_line(plant), f"Sheets ({len(plant.sheets)}):"]
    for s in plant.sheets:
        title = f" — {_cap(s.title, 80)}" if s.title else ""
        rev = f" rev {s.revision}" if s.revision else ""
        lines.append(f"  {s.id} [{s.drawing_number}]{title}{rev}")

    eq = topo.list_by_type("equipment")
    valves = topo.list_by_type("valve")
    relief = topo.list_by_type("relief")
    insts = topo.list_by_type("instrument")
    loops = topo.list_by_type("loop")
    lines.append(
        f"Counts: {len(eq)} equipment, {len(valves)} valves ({len(relief)} relief), "
        f"{len(insts)} instruments ({len(loops)} loops), "
        f"{sum(1 for e in topo.pipe_edges if not e.off_page)} pipe connections"
    )
    fluids = sorted({e.fluid for e in topo.pipe_edges if e.fluid})
    if fluids:
        lines.append(f"Fluids: {', '.join(fluids)}")
    piping_classes = sorted({e.piping_class for e in topo.pipe_edges if e.piping_class})
    if piping_classes:
        lines.append(f"Piping classes: {', '.join(piping_classes)}")

    if eq:
        lines.append("Equipment:")
        for r in eq:
            desc = mls_text(getattr(r.obj, "equipmentDescription", None))
            lines.append(f"  {_label(r)}" + (f" — {_cap(desc, 60)}" if desc else ""))

    if relief:
        lines.append("Relief devices (set pressure, barg unless stated):")
        by_sheet: dict[str, list[tuple[str, str]]] = {}
        for r in relief:
            pset = fmt_quantity(getattr(r.obj, "setPressureHigh", None)) or ""
            by_sheet.setdefault(r.sheet_id, []).append((r.tag or r.object_id, pset.removesuffix(" barg")))
        lines += [f"  {sid}: " + ", ".join(_merge_suffixes(devs)) for sid, devs in by_sheet.items()]

    off_page = _off_page_summary(plant)
    if off_page:
        lines.append(off_page)

    ov = plant.overlay
    if ov and ov.interlocks:
        lines.append(f"Interlocks ({len(ov.interlocks)}): " + ", ".join(il.id for il in ov.interlocks))
    if ov and ov.modes:
        lines.append(
            f"Modes ({len(ov.modes)}): "
            + ", ".join(m.id + (f" ({m.name})" if m.name else "") for m in ov.modes)
        )

    areas = topo.plant_areas()
    if areas:
        lines.append(
            f"Plant areas ({len(areas)}): " + ", ".join(f"{a.name} ({len(a.members)} items)" for a in areas)
        )

    docs = documents_line(plant)
    if docs:
        lines.append(docs)
    return "\n".join(lines)


_SHEET_REF = re.compile(r"\b(?:SHEET|SHT|DWG|PID|P&ID)\s*(?:NO\.?\s*)?([A-Z0-9-]*\d+)\b", re.I)


def _offpage_bits(plant: Plant, r: ItemRef) -> list[str]:
    """Where a connector continues (its stitched partner) and whether the sheet its text names is that one."""
    partners = plant.partners(r)
    if not partners:
        um = next((u for u in plant.unmatched_off_page if u.ref.qualified_key == r.qualified_key), None)
        if um and um.reason != "external":
            return [f"UNMATCHED ({um.reason.replace('_', ' ')})"]
        return ["no continuation (boundary)"]
    p = partners[0]
    ps = plant.sheet(p.sheet_id)
    bits = [f"continues on {p.sheet_id} ({ps.drawing_number})"]
    texts = (r.tag, mls_text(getattr(r.obj, "pipeConnectorDescription", None)))
    for m in _SHEET_REF.finditer(" ".join(t for t in texts if t)):
        named = m.group(1)
        num, pnum = re.search(r"(\d+)$", named), re.search(r"(\d+)$", ps.drawing_number)
        same = named.lower() in {p.sheet_id.lower(), ps.drawing_number.lower()} or (
            num and pnum and int(num.group(1)) == int(pnum.group(1))
        )
        if not same:
            bits.append(f"WRONG SHEET: text names {m.group(0)}")
    return bits


def _state(topo: PlantTopology, r: ItemRef) -> str | None:
    """The valve state codes, without default enum noise (`NoFailAction`, ...)."""
    codes = [c for c in valve_state(topo, r).split(", ") if c and not (c[:2].lower() == "no" and c != "NO")]
    return ", ".join(codes) or None


def _list_line(topo: PlantTopology, r: ItemRef, dup_tags: set[str]) -> str:
    """`FV-101 [S1] globe valve: FC` (the key after a tag that is used more than once)."""
    tag = r.tag
    name = (f"{tag} [{r.key}]" if tag in dup_tags else tag) if tag else r.key
    extras: list[str] = []
    desc = mls_text(getattr(r.obj, "equipmentDescription", None))
    if desc:
        extras.append(_cap(desc, 60))
    if topo.roles(r) & {"valve", "relief"} or isinstance(r.obj, pc.PipingComponent):
        st = _state(topo, r)
        if st:
            extras.append(st)
    pset = fmt_quantity(getattr(r.obj, "setPressureHigh", None))
    if pset:
        extras.append(f"set={pset}")
    if isinstance(r.obj, _OFF_PAGE):
        extras.extend(_offpage_bits(topo.plant, r))
    return f"  {name} [{r.sheet_id}] {_class_name(r)}" + (f": {', '.join(extras)}" if extras else "")


def format_list(topo: PlantTopology, type_name: str | None, sheet_id: str | None = None) -> str:
    """List items of a given role or DEXPI class, or the roles present if *type_name* is None."""
    plant = topo.plant
    sheets = [plant.sheet(sheet_id)] if sheet_id else plant.sheets
    if not type_name:
        counts: Counter[str] = Counter()
        for s in sheets:
            for obj in s.objects():
                if not isinstance(obj, _HIDDEN):
                    counts.update(topo.roles(plant.make_ref(s.id, obj)))
        lines = ["Roles (pass any role or DEXPI class name, e.g. BallValve, HeatExchanger):"]
        lines += [f"  {role:18s} {counts[role]}" for role in KNOWN_ROLES if counts[role]]
        return "\n".join(lines)

    matches = topo.list_by_type(type_name, sheet_id=sheet_id)
    if not matches:
        return f"No items matching {type_name!r}."
    tag_counts = Counter(
        object_tag(o) for s in plant.sheets for o in s.objects() if not isinstance(o, _HIDDEN)
    )
    dup_tags = {t for t, n in tag_counts.items() if t and n > 1}
    lines = [f"{type_name} ({len(matches)}; NO/NC normal, LO/LC/CSO/CSC locked or sealed, FC/FO/FL fail):"]
    lines += [_list_line(topo, r, dup_tags) for r in matches]
    if any(isinstance(r.obj, _OFF_PAGE) for r in matches):
        summary = _off_page_summary(plant)
        if summary:
            lines.append(summary)
        wrong = sum(1 for line in lines if "WRONG SHEET" in line)
        lines.append(f"Off-page references naming a sheet other than the continuation's: {wrong}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------------------------------------
# about / brief
# ----------------------------------------------------------------------------------------------------------

MAX_REACH = 5  # reach hits `about` shows (equipment and relief first); `--reach` shows up to MAX_REACH_FULL
MAX_REACH_FULL = 40
MAX_VIA = 8

# Data attributes printed elsewhere (tag parts, description, connector text, instrument function fields).
_SKIP_ATTRS = frozenset(
    {
        "id",
        "tagName",
        "tagNamePrefix",
        "tagNameSequenceNumber",
        "tagNameSuffix",
        "subTagName",
        "pipingComponentName",
        "pipingComponentNumber",
        "equipmentDescription",
        "pipeConnectorNumber",
        "pipeConnectorDescription",
        "signalConnectorNumber",
        "signalConnectorDescription",
        "processInstrumentationFunctionCategory",
        "processInstrumentationFunctions",
        "processInstrumentationFunctionNumber",
        "positionNumber",
    }
)


def _short(topo: PlantTopology, r: ItemRef) -> str:
    """`S2:V-201` (sheet-qualified in a multi-sheet plant), or its key when untagged."""
    if not r.tag:
        return r.key
    return f"{r.sheet_id}:{r.tag}" if r.multi_sheet else r.tag


def _attributes(obj: PyDexpiBaseModel) -> list[str]:
    """`name=value` for each DEXPI data attribute set, without an enum's default `No...` value."""
    pairs: list[str] = []
    for name, raw in bmu.get_data_attributes(obj).items():
        if name in _SKIP_ATTRS:
            continue
        if isinstance(raw, Enum) and re.match(r"Non?[A-Z]", str(raw.value)):
            continue  # NoFailAction, NonGmpRelevantFunction: noise
        val = clean_value(raw)
        if val is None:
            continue
        if isinstance(val, PhysicalQuantity):
            text = fmt_quantity(val)
        elif isinstance(val, pc.MultiLanguageString):
            text = mls_text(val)
        elif isinstance(val, Enum):
            text = str(val.value)
        else:
            text = str(val)
        if text:
            pairs.append(f"{name}={text}")
    return pairs


def _chambers(obj: PyDexpiBaseModel) -> list[str]:
    """One line per chamber: function and design limits."""
    lines: list[str] = []
    for ch in getattr(obj, "chambers", None) or []:
        parts: list[str] = []
        if (fn := clean_value(getattr(ch, "chamberFunction", None))) is not None:
            parts.append(str(getattr(fn, "value", fn)))
        for label, lo, hi in (
            ("Pdes", "lowerLimitDesignPressure", "upperLimitDesignPressure"),
            ("Tdes", "lowerLimitDesignTemperature", "upperLimitDesignTemperature"),
        ):
            a, b = fmt_quantity(getattr(ch, lo, None)), fmt_quantity(getattr(ch, hi, None))
            if a or b:
                parts.append(f"{label}={a or '?'}..{b or '?'}")
        if mat := clean_value(getattr(ch, "materialOfConstructionCode", None)):
            parts.append(f"mat={mat}")
        name = clean_value(getattr(ch, "subTagName", None)) or ch.id
        lines.append(f"  chamber {name}: {', '.join(parts) or '(no data)'}")
    return lines


def _override_bits(plant: Plant, ref: ItemRef) -> list[str]:
    """The overlay's values for an item."""
    ov = plant.override_for(ref)
    if ov is None:
        return []
    bits: list[str] = []
    for label, val in (
        ("normal", ov.normal_position),
        ("locked", ov.locked_state),
        ("fail", ov.fail_position),
        ("pos_ind", ov.position_indication),
        ("Pdes", ov.design_pressure),
        ("Tdes", ov.design_temperature),
        ("Pop", ov.operating_pressure),
        ("Top", ov.operating_temperature),
        ("Pset", ov.set_pressure),
        ("setpoint", ov.setpoint),
        ("trip_high", ov.trip.high if ov.trip else None),
        ("trip_low", ov.trip.low if ov.trip else None),
        ("mat", ov.material),
        ("fluid", ov.fluid),
        ("service", ov.service),
    ):
        if val is not None:
            bits.append(f"{label}={fmt_quantity(val)}")
    if ov.ipl is not None:
        bits.append("IPL" if ov.ipl else "not IPL")
    if ov.contents:
        bits.append(
            "contents=" + "+".join(c.name + (f" {c.fraction:g}" if c.fraction else "") for c in ov.contents)
        )
    if ov.hazards:
        bits.append(f"hazards={','.join(ov.hazards)}")
    bits += [f"{k}={v}" for k, v in ov.extra.items()]
    return bits


def _edge_summary(e: PipeEdge) -> str:
    bits = [e.line_number, e.nominal_size, e.piping_class]
    bits += [
        f"{k}={v}"
        for k, v in (("fluid", e.fluid), ("Pop", e.operating_pressure), ("Pdes", e.design_pressure))
        if v
    ]
    return " ".join(b for b in bits if b) or "pipe"


def _lines_line(topo: PlantTopology, ref: ItemRef) -> str | None:
    """`lines: .N1(shell) L-201 3" CS-150; .N3 ...`: each distinct line, with the nozzles on it."""
    on: dict[str, list[str]] = {}
    for k in topo.own_keys(ref):
        for e in topo.adj.get(k, ()):
            owner = topo.nozzle_owner.get(k)
            nz = owner[1] if owner else e.nozzle_at(k)
            ch = owner[2] if owner else e.chamber_at(k)
            nz_s = f".{nz}" + (f"({ch})" if ch else "") if nz else ""
            txt = f"off-page to {_short(topo, e.other(k))}" if e.off_page else _edge_summary(e)
            nzs = on.setdefault(txt, [])
            if nz_s and nz_s not in nzs:
                nzs.append(nz_s)
    if not on:
        return None
    return "  lines: " + "; ".join(" ".join([", ".join(n), t]).strip() for t, n in on.items())


def _next_tagged(topo: PlantTopology, ref: ItemRef) -> list[str]:
    """The first tagged item on each branch, per nozzle, split upstream/downstream where the flow is known."""
    sides: dict[str, str | None] = {}
    nb = first_tagged(topo, ref, sides)
    if not any(nb.values()):
        return []
    out = ["  next tagged items (through tees, reducers, spec breaks; not instrument root valves):"]
    word = {"up": "upstream (flow into it)", "down": "downstream (flow out of it)"}
    for nz, items in nb.items():
        if not items:
            continue
        groups: dict[str | None, list[ItemRef]] = {}
        for x in items:
            groups.setdefault(sides.get(x.qualified_key), []).append(x)
        head = f".{nz}" if nz else "(connections)"
        named = flow_side(nz)
        if named or len(groups) == 1:
            s = next(iter(groups))
            side = named or (word[s] if s else "")
            if not named and nz and s == "down" and VENT_DRAIN.match(nz):
                side = "downstream (vent/drain/relief outlet)"
            out.append(
                f"    {head}{' ' + side if side else ''}: " + ", ".join(describe(topo, x) for x in items)
            )
            continue
        for s in ("up", "down", None):
            if s in groups:
                side = word[s] if s else "(flow direction not drawn)"
                out.append(f"    {head} {side}: " + ", ".join(describe(topo, x) for x in groups[s]))
    return out


def _continuation(topo: PlantTopology, ref: ItemRef) -> list[str]:
    """For an off-page connector: the sheet and connector it continues at, the line there, and the first
    tagged item on that sheet; or why it has no continuation."""
    plant = topo.plant
    partners = plant.partners(ref)
    if not partners:
        um = next((u for u in plant.unmatched_off_page if u.ref.qualified_key == ref.qualified_key), None)
        if um and um.reason != "external":
            return [f"  continuation: UNMATCHED ({um.reason.replace('_', ' ')})"]
        drawing = f" (names drawing {um.referenced_drawing})" if um and um.referenced_drawing else ""
        return [f"  continuation: none (boundary connector){drawing}"]
    out: list[str] = []
    way = "continues on" if isinstance(ref.obj, pc.FlowOutPipeOffPageConnector) else "comes from"
    for p in partners:
        link = next(
            lk
            for lk in plant.off_page_links
            if {lk.source.qualified_key, lk.target.qualified_key} == {ref.qualified_key, p.qualified_key}
        )
        ps = plant.sheet(p.sheet_id)
        lns = sorted(
            {e.line_number for e in topo.adj.get(p.qualified_key, ()) if not e.off_page and e.line_number}
        )
        far = [x for x in first_tagged(topo, p).get(None, []) if x.sheet_id == p.sheet_id]
        out.append(
            f"  continuation: {way} {p.sheet_id} ({ps.drawing_number}) at {describe(topo, p)}"
            f" [linked by {link.origin}]; line there: {', '.join(lns) or '(no line number)'}"
            + (f"; first tagged item there: {', '.join(describe(topo, x) for x in far)}" if far else "")
        )
    out += [f"  {b}" for b in _offpage_bits(plant, ref) if b.startswith("WRONG SHEET")]
    return out


def _reach_hit(topo: PlantTopology, hit: ReachHit) -> str:
    arrow = {"out": "->", "in": "<-", "undirected": "--"}[hit.direction]

    def port(nz: str | None, ch: str | None) -> str:
        return f".{nz}" + (f"({ch})" if ch else "") if nz else ""

    vias = [_short(topo, v) for v in hit.via]
    if len(vias) > MAX_VIA:
        vias = [*vias[:3], f"... {len(vias) - 6} more", *vias[-3:]]
    lns = list(hit.line_numbers)
    if len(lns) > 5:
        lns = [*lns[:2], "...", *lns[-2:]]
    target = "open end" if isinstance(hit.target.obj, OpenEnd) else _label(hit.target)
    start = port(hit.start_nozzle, hit.start_chamber)
    return (
        f"    {start + ' ' if start else ''}{arrow} {target}{port(hit.target_nozzle, hit.target_chamber)}"
        + (f" via {', '.join(vias)}" if vias else "")
        + (f" [{', '.join(lns)}]" if lns else "")
        + (" (cross-sheet)" if hit.crossed_sheets else "")
    )


def _reach_lines(topo: PlantTopology, ref: ItemRef, full: bool) -> list[str]:
    hits = topo.reach(ref)
    if not hits:
        return []
    cap = MAX_REACH_FULL if full else MAX_REACH
    shown = hits
    if len(hits) > cap:
        shown = sorted(hits, key=lambda h: (not topo.roles(h.target) & {"equipment", "relief"}, len(h.via)))[
            :cap
        ]
    out = ["  reaches:", *(_reach_hit(topo, h) for h in shown)]
    if len(hits) > len(shown):
        more = "" if full else "; --reach for more"
        out.append(
            f"    ... {len(hits) - len(shown)} more reached (equipment and relief first, nearest first){more}"
        )
    return out


def _instrument_lines(topo: PlantTopology, ref: ItemRef) -> list[str]:
    out: list[str] = []
    if act := topo.actuated_valves.get(ref.qualified_key):
        bits = [f"by {_short(topo, act.system)}"]
        bits.append("controlled_by=" + (", ".join(_short(topo, c) for c in act.controlled_by) or "unlinked"))
        bits += [f"{k}={v}" for k, v in (("fail", act.fail_action), ("actuator", act.actuator_type)) if v]
        if act.positioner:
            bits.append(f"positioner={act.positioner}")
        out.append(f"  actuation: {', '.join(bits)}")
    if inst := topo.instruments.get(ref.qualified_key):
        if inst.loop_number:
            out.append(f"  loop: {inst.loop_number}")
        for label, pairs in (
            ("senses", [(r, f".{nz}" if nz else "") for r, nz in inst.senses]),
            ("actuates", [(r, f" ({fail})" if fail else "") for r, fail in inst.actuates]),
            ("signals_to", [(r, f" [{ps}]" if ps else "") for r, ps, _ in inst.signals_to]),
            ("signals_from", [(r, f" [{ps}]" if ps else "") for r, ps, _ in inst.signals_from]),
        ):
            if pairs:
                out.append(f"  {label}: " + ", ".join(_short(topo, r) + x for r, x in pairs))
    if attached := topo.instruments_for(ref):
        out.append("  instruments: " + ", ".join(_label(i) for i in attached))
    return out


def _overlay_lines(topo: PlantTopology, ref: ItemRef) -> list[str]:
    plant = topo.plant
    ov = plant.overlay
    if ov is None:
        return []

    def names(key: str) -> bool:
        m = plant.resolve_key_one(key)
        return m is not None and m.qualified_key == ref.qualified_key

    def label(key: str) -> str:
        m = plant.resolve_key_one(key)
        return _short(topo, m) if m else key

    out: list[str] = []
    ils = [
        il
        for il in ov.interlocks
        if any(names(k) for k in [*(t.ref for t in il.triggers), *(a.target for a in il.actions)])
    ]
    if ils:
        out.append("  interlocks: " + ", ".join(il.id + (f" ({il.name})" if il.name else "") for il in ils))
    rels = [f"{r.kind} {label(r.to_ref)}" for r in ov.relations if names(r.from_ref)]
    rels += [
        f"{label(r.from_ref)} {r.kind} it" for r in ov.relations if names(r.to_ref) and r.kind != "measures"
    ]
    if rels:
        out.append("  relations: " + "; ".join(rels))
    modes = [f"{m.id}={pos}" for m in ov.modes for k, pos in m.valve_positions.items() if names(k)]
    if modes:
        out.append("  modes: " + ", ".join(modes))
    return out


def _about_one(topo: PlantTopology, ref: ItemRef, reach: bool) -> str:
    plant = topo.plant
    lines = [f"=== {_label(ref)} [id={ref.key}] ==="]
    if roles := sorted(topo.roles(ref)):
        lines.append(f"  roles: {', '.join(roles)}")
    held = held_class(ref.obj)
    if held:
        lines.append(
            f"  drawn as {held.replace('_', ' ')}; DEXPI has no class for it ({short_class(ref)} here)"
        )
    desc = mls_text(getattr(ref.obj, "equipmentDescription", None)) or mls_text(
        getattr(ref.obj, "pipeConnectorDescription", None)
    )
    if desc:
        lines.append(f"  description: {desc}")
    if (topo.roles(ref) & {"valve", "relief"}) and (st := _state(topo, ref)):
        lines.append(f"  state: {st}")
    if attrs := _attributes(ref.obj):
        lines.append(f"  attributes: {', '.join(attrs)}")
    lines += _chambers(ref.obj)
    if bits := _override_bits(plant, ref):
        lines.append(f"  overlay: {', '.join(bits)}")
    if (ln := _lines_line(topo, ref)) is not None:
        lines.append(ln)
    lines += _next_tagged(topo, ref)
    if isinstance(ref.obj, pc.PipeOffPageConnector):
        lines += _continuation(topo, ref)
    lines += _reach_lines(topo, ref, reach)
    lines += _instrument_lines(topo, ref)
    lines += _overlay_lines(topo, ref)
    areas = [
        a.name for a in topo.plant_areas() if any(m.qualified_key == ref.qualified_key for m in a.members)
    ]
    if areas:
        lines.append(f"  plant area: {', '.join(areas)}")
    ov = plant.override_for(ref)
    notes = [b.text for b in topo.notes_for_item.get(ref.qualified_key, ()) if b.kind == "note"]
    notes += ov.notes if ov else []
    if notes:
        lines.append("  notes:")
        lines += [f"    - {n}" for n in dict.fromkeys(notes)]
    return "\n".join(lines)


def _search(topo: PlantTopology, query: str) -> str:
    """No tag or id named: items, then sheet text, holding every word of *query*."""
    items = topo.find_by_words(query)
    texts = topo.search_text(query.split())
    if not items and not texts:
        return f"No item or text matching {query!r}."
    out = [f"=== Search {query!r} (not a tag or id) ==="]
    if items:
        more = f", +{len(items) - 20} more" if len(items) > 20 else ""
        out.append("  matching items: " + ", ".join(_label(r) for r in items[:20]) + more)
    if texts:
        out.append("  matching text:")
        out += [f"    [{b.sheet_id}/{b.kind}] {b.text}" for b in texts[:10]]
    return "\n".join(out)


def format_about(topo: PlantTopology, refs: list[str], *, reach: bool = False) -> str:
    """Everything about each item named, in one compact block per item; words that name no item are
    searched for. `reach` lists up to MAX_REACH_FULL items reached (else MAX_REACH)."""
    blocks: list[str] = []
    for q in refs:
        try:
            blocks.append(_about_one(topo, topo.plant.resolve_one(q), reach))
        except AmbiguousReferenceError as exc:
            if len({(m.sheet_id, m.tag) for m in exc.matches}) == 1 and len(exc.matches) <= 4:
                # one tag on one sheet held by several objects (an instrument's loop and functions)
                blocks += [_about_one(topo, m, reach) for m in exc.matches]
            else:
                blocks.append(str(exc))
        except PlantLookupError:
            blocks.append(_search(topo, q))
    return "\n\n".join(blocks)


def format_brief(topo: PlantTopology, refs: list[str]) -> str:
    """One line per reference: drawn or `NOT ON THE DRAWINGS`, its class, and the sheet(s) it is on."""
    plant = topo.plant
    out: list[str] = []
    for q in refs:
        found = plant.resolve(q)
        if not found:
            out.append(f"{q}: NOT ON THE DRAWINGS")
            continue
        r = found[0]
        where = ", ".join(
            dict.fromkeys(f"{m.sheet_id} ({plant.sheet(m.sheet_id).drawing_number})" for m in found[:4])
        )
        out.append(f"{q}: drawn, {_class_name(r)}; {where}")
    return "\n".join(out)


def _sheet_header(s: Sheet) -> str:
    """`## S1 [PID-001] — Feed Storage and Pumping rev A`."""
    title = f" — {_cap(s.title, 80)}" if s.title else ""
    rev = f" rev {s.revision}" if s.revision else ""
    return f"## {s.id} [{s.drawing_number}]{title}{rev}"


def _sheet_lines(topo: PlantTopology, sheet_id: str, order: dict[str, int]) -> list[str]:
    """`L-101 (DN 50, CS-150, WATER): T-101, V-101, P-101`: each line number's tagged items."""
    by_line: dict[str, tuple[list[str], dict[str, ItemRef]]] = {}
    for e in topo.pipe_edges:
        if e.sheet_id != sheet_id or e.off_page:
            continue
        meta, items = by_line.setdefault(e.line_number or "(no line number)", ([], {}))
        for x in (e.nominal_size, e.piping_class, e.fluid):
            if x and x not in meta:
                meta.append(x)
        for r in (e.source, e.target):
            if r.tag and not isinstance(r.obj, (OpenEnd, *_HIDDEN)):
                items.setdefault(r.qualified_key, r)
    out: list[str] = []
    for num, (meta, items) in sorted(by_line.items()):
        refs = sorted(items.values(), key=lambda r: order.get(r.qualified_key, len(order)))
        meta_s = f" ({', '.join(meta)})" if meta else ""
        out.append(f"  {num}{meta_s}: " + ", ".join(r.tag or r.key for r in refs))
    return out


def _read_instrument(topo: PlantTopology, r: ItemRef) -> str:
    """`LICSA-101 (loop L-101): senses T-101.N3; actuates FV-101 (FC)`."""
    info = topo.instruments.get(r.qualified_key)
    loop = f" (loop {info.loop_number})" if info and info.loop_number else ""
    bits: list[str] = []
    if info and info.senses:
        bits.append(
            "senses " + ", ".join(_short(topo, x) + (f".{nz}" if nz else "") for x, nz in info.senses)
        )
    if info and info.actuates:
        bits.append(
            "actuates " + ", ".join(_short(topo, x) + (f" ({f})" if f else "") for x, f in info.actuates)
        )
    if safety := clean_value(getattr(r.obj, "safetyRelevanceClass", None)):
        bits.append(str(safety.value if isinstance(safety, Enum) else safety))
    return f"  {r.tag or r.key}{loop}" + (f": {'; '.join(bits)}" if bits else "")


def _read_off_page(topo: PlantTopology, sheet_ids: set[str]) -> list[str]:
    plant = topo.plant
    out: list[str] = []
    for link in plant.off_page_links:
        if {link.source.sheet_id, link.target.sheet_id} & sheet_ids:
            arrow = {"forward": "->", "reverse": "<-"}.get(link.direction, "--")
            out.append(f"  {_short(topo, link.source)} {arrow} {_short(topo, link.target)} ({link.kind})")
    for u in plant.unmatched_off_page:
        if u.ref.sheet_id in sheet_ids:
            why = "boundary" if u.reason == "external" else f"UNMATCHED ({u.reason.replace('_', ' ')})"
            desc = mls_text(getattr(u.ref.obj, "pipeConnectorDescription", None))
            out.append(f"  {_short(topo, u.ref)}: {why}" + (f" — {desc}" if desc else ""))
    return ["## Off-page links", *out] if out else []


def format_read(topo: PlantTopology, *, sheet_id: str | None = None) -> str:
    """Whole-sheet (or whole-plant) digest: items in reading order, lines, instruments, notes, off-page."""
    plant = topo.plant
    sheets = [plant.sheet(sheet_id)] if sheet_id else plant.sheets
    sections: list[str] = []
    for s in sheets:
        drawn = topo.reading_order(s.id)
        order = {r.qualified_key: i for i, r in enumerate(drawn)}
        lines = [_sheet_header(s)]
        if drawn:
            lines.append("Drawn (top-left to bottom-right):")
            for r in drawn:
                desc = mls_text(getattr(r.obj, "equipmentDescription", None))
                extras = [_cap(desc, 60)] if desc else []
                if topo.roles(r) & {"valve", "relief"} and (st := _state(topo, r)):
                    extras.append(st)
                if pset := fmt_quantity(getattr(r.obj, "setPressureHigh", None)):
                    extras.append(f"set={pset}")
                lines.append(f"  {r.tag} {_class_name(r)}" + (f": {', '.join(extras)}" if extras else ""))
        if piping := _sheet_lines(topo, s.id, order):
            lines += ["Lines:", *piping]
        insts = sorted(
            topo.list_by_type("instrument", sheet_id=s.id),
            key=lambda r: order.get(r.qualified_key, len(order)),
        )
        if insts:
            lines += ["Instruments:", *(_read_instrument(topo, r) for r in insts)]
        notes = [b.text for b in topo.text_blocks if b.sheet_id == s.id and b.kind == "note"]
        if notes:
            lines += ["Notes:", *(f"  {n}" for n in notes)]
        sections.append("\n".join(lines))
    if off := _read_off_page(topo, {s.id for s in sheets}):
        sections.append("\n".join(off))
    return "\n\n".join(sections)


_TITLE_FIELDS = (
    "projectName",
    "drawingNumber",
    "drawingName",
    "revisionNumber",
    "sheetNumber",
    "totalNumberOfSheets",
    "designerName",
    "approverName",
)


def _title_block(s: Sheet) -> str | None:
    """`[S1/title-block] projectName=..., drawingNumber=PID-001, ...` from the sheet's `MetaData`."""
    md = s.plant_model.metaData if s.plant_model else None
    bits = [f"{f}={v}" for f in _TITLE_FIELDS if md and (v := clean_value(getattr(md, f, None))) is not None]
    return f"[{s.id}/title-block] " + ", ".join(bits) if bits else None


def format_text(
    topo: PlantTopology,
    *,
    find: list[str] | None = None,
    near: str | None = None,
    sheet_id: str | None = None,
) -> str:
    """Sheet notes, title block, and labels; `find` keeps text holding every word, `near` text tied to
    or naming one item, `sheet_id` (id or drawing number) one sheet."""
    plant = topo.plant
    sheets = [plant.sheet(sheet_id)] if sheet_id else plant.sheets
    needles = [w.lower() for w in find or [] if w.strip()]
    lines: list[str] = []
    titled: set[str] = set()  # sheets whose MetaData line is printed: their drawn title block repeats it
    for s in sheets:
        tb = _title_block(s)
        if tb and not near and all(n in tb.lower() for n in needles):
            lines.append(tb)
            titled.add(s.id)
    blocks = topo.search_text(find or [], sheet_id=sheet_id)
    if near:
        target = plant.resolve_one(near)
        tag = (target.tag or "").lower()
        blocks = [
            b
            for b in blocks
            if any(r.qualified_key == target.qualified_key for r in b.refs) or (tag and tag in b.text.lower())
        ]
    seen: set[tuple[str, str, str]] = set()
    for b in blocks:
        owners = [r for r in b.refs if not isinstance(r.obj, (pc.MetaData, pc.PlantModel))]
        if len(owners) == 1 and b.kind == "label" and b.text == owners[0].tag:
            continue  # a tag drawn beside its own symbol says nothing more
        if any(isinstance(r.obj, pc.MetaData) for r in b.refs):
            if b.sheet_id in titled:
                continue
            kind = "title-block"
        else:
            kind = b.kind
        if (b.sheet_id, kind, b.text) in seen:
            continue
        seen.add((b.sheet_id, kind, b.text))
        owner_s = " -> " + ", ".join(_short(topo, r) for r in owners) if owners else ""
        lines.append(f"[{b.sheet_id}/{kind}] {b.text}{owner_s}")
    return "\n".join(lines) if lines else "No matching sheet text."


def _trip_meta(t: TripEntry) -> str:
    """` (loop=L-101, SIL 2, setpoint=10% level, active in hand)`."""
    bits = [
        x
        for x in (
            t.loop and f"loop={t.loop}",
            t.safety_class,
            t.voting and f"voting={t.voting}",
            t.location,
            t.setpoint and f"setpoint={t.setpoint}",
            t.reset and f"reset={t.reset}",
            "IPL" if t.ipl else None,
        )
        if x
    ]
    if t.active_in_hand is not None:
        bits.append("active in hand" if t.active_in_hand else "bypassed in hand")
    return f" ({', '.join(bits)})" if bits else ""


def _trip_block(title: str, entries: list[TripEntry], watch: str, act: str) -> list[str]:
    out = [f"{title} ({len(entries)}):"]
    for t in entries:
        out.append(f"  {t.tag}{_trip_meta(t)}")
        out += [f"    {label}: {', '.join(xs)}" for label, xs in ((watch, t.senses), (act, t.actuates)) if xs]
        if t.notes:
            out.append(f"    note: {t.notes}")
    return out


def format_trips(topo: PlantTopology) -> str:
    """Switching and safety instruments, actuated valves with their fail actions, and overlay interlocks."""
    entries = topo.trips()
    dexpi = [t for t in entries if t.source == "dexpi"]
    overlay = [t for t in entries if t.source == "overlay"]
    actuated = list(topo.actuated_valves.values())
    if not (entries or actuated):
        return "No trips, switching instruments, actuated valves, or interlocks found."
    lines = _trip_block("Instruments", dexpi, "watches", "acts on") if dexpi else []
    if actuated:
        lines.append(f"Actuated valves ({len(actuated)}):")
        for a in actuated:
            bits = [f"fail={a.fail_action or 'unknown'}"]
            bits += [
                f"{k}={v}" for k, v in (("actuator", a.actuator_type), ("positioner", a.positioner)) if v
            ]
            bits.append("by " + (", ".join(_short(topo, c) for c in a.controlled_by) or "unlinked"))
            lines.append(f"  {_short(topo, a.valve)} {_class_name(a.valve)}: {', '.join(bits)}")
    if overlay:
        lines += _trip_block("Interlocks, plant.pid.json", overlay, "trigger", "action")
    return "\n".join(lines)


def format_validate(plant: Plant) -> tuple[str, int]:
    """Check a plant: (text, exit code), exit 1 on any error.

    Errors: mandatory pyDEXPI rules, anything the loader dropped or warned about, a `plant.pid.json`
    that breaks its schema or uses a key naming no object (or several), and off-page connectors left
    unmatched other than `external` ones. Warnings: non-mandatory pyDEXPI rules.
    """
    errors: list[str] = []
    warnings: list[str] = []
    for s in plant.sheets:
        for entry in s.load_errors:
            if entry.level != ErrorLevels.INFO:
                where = (
                    f" (line {entry.line})" if entry.line else (f" ({entry.xpath})" if entry.xpath else "")
                )
                errors.append(f"[{s.id}/dropped] {s.path.name}: {entry.message}{where}")
        errors.extend(f"[{s.id}/dropped] {s.path.name}: {msg}" for msg in s.load_log)
        for iss in dexpi_validate(s.model):
            lvl = iss.level_of_recommendation.value
            ids = f" ({', '.join(iss.affected_component_ids[:5])})" if iss.affected_component_ids else ""
            msg = f"{iss.applied_rule_id}: {iss.short_description}{ids}"
            if lvl.upper() == "MANDATORY":
                errors.append(f"[{s.id}/dexpi] {msg}")
            else:
                warnings.append(f"[{s.id}/dexpi {lvl}] {msg}")

    if plant.overlay_path:
        errors.extend(f"[overlay] {err}" for err in validate_overlay_file(plant.overlay_path))
    if plant.overlay:
        for where, key in overlay_keys(plant.overlay):
            if plant.resolve_key_one(key) is None:
                n = len(plant.resolve_key(key))
                problem = f"names {n} objects; qualify it as SHEET:ID" if n else "names no object"
                errors.append(f"[overlay/key] {where}: {key!r} {problem}")

    for u in plant.unmatched_off_page:
        if u.reason != "external":
            errors.append(
                f"[{u.ref.sheet_id}/off-page] {u.ref.key} ({u.connector_number or '?'}) -> "
                f"{u.referenced_drawing}:{u.referenced_connector} ({u.reason})"
            )

    if not errors and not warnings:
        return f"OK: {plant.name} ({len(plant.sheets)} sheet(s), 0 validation issues).", 0
    summary = f"Validation: {len(errors)} error(s), {len(warnings)} warning(s)."
    return "\n".join([summary, *errors, *warnings]), (1 if errors else 0)
