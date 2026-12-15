"""Compact, agent-friendly plain-text formatters for P&ID queries."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.toolkits.display_name import humanize_class_name

from pidskill.plant import ItemRef, Plant
from pidskill.roles import KNOWN_ROLES, held_class
from pidskill.states import valve_state
from pidskill.topology import PlantTopology
from pidskill.values import fmt_quantity, mls_text, object_tag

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
    """`Documents (2): datasheet.pdf (12 KB), ...`: the files beside the plant, with sizes."""
    d = documents_dir(plant)
    files = sorted(q for q in d.rglob("*") if q.is_file() and not q.name.startswith(".")) if d else []
    if not files:
        return None
    shown = [f"{q.relative_to(d)} ({max(1, round(q.stat().st_size / 1024))} KB)" for q in files[:12]]
    more = f", +{len(files) - 12} more" if len(files) > 12 else ""
    return f"Documents ({len(files)}): {', '.join(shown)}{more}"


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
