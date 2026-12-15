"""Plant topology over pyDEXPI: piping, nozzles and chambers, positions, roles, reach, instrumentation, trips,
and sheet text.

Built in one O(N) pass per sheet, with off-page connectors joined across sheets by `Plant.off_page_links`.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any

from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.core import diagram
from pydexpi.pydexpi_classes.pydexpi_classes import PyDexpiBaseModel

from pidskill.plant import ItemRef, Plant, Sheet
from pidskill.roles import is_multiport_valve, matches_type, roles_of
from pidskill.values import clean_value, fmt_quantity, mls_text, object_tag


class OpenEnd(PyDexpiBaseModel):
    """Synthetic placeholder for an unconnected end of a DEXPI `Pipe` (`sourceItem`/`targetItem` is None)."""


@dataclass(frozen=True)
class PipeEdge:
    """One piping connection (or off-page link between connectors) in the plant topology."""

    edge_id: str
    source: ItemRef
    target: ItemRef
    sheet_id: str
    line_number: str | None = None
    segment_id: str | None = None
    segment_ref: ItemRef | None = None
    nominal_size: str | None = None
    piping_class: str | None = None
    fluid: str | None = None
    insulation: str | None = None
    operating_temperature: str | None = None
    operating_pressure: str | None = None
    design_pressure: str | None = None
    design_temperature: str | None = None
    material: str | None = None
    source_nozzle: str | None = None
    target_nozzle: str | None = None
    source_chamber: str | None = None
    target_chamber: str | None = None
    direction: str = "undirected"  # "forward" | "reverse" | "undirected"
    off_page: bool = False

    def other(self, key: str) -> ItemRef:
        return self.target if self.source.qualified_key == key else self.source

    def nozzle_at(self, key: str) -> str | None:
        return self.source_nozzle if self.source.qualified_key == key else self.target_nozzle

    def chamber_at(self, key: str) -> str | None:
        return self.source_chamber if self.source.qualified_key == key else self.target_chamber

    def direction_from(self, key: str) -> str:
        if self.direction == "undirected":
            return "--"
        is_src = self.source.qualified_key == key
        if (is_src and self.direction == "forward") or (not is_src and self.direction == "reverse"):
            return "->"
        return "<-"


@dataclass(frozen=True)
class ActuatorInfo:
    """An `ActuatingSystem` operating a valve: fail action, actuator, positioner, drivers."""

    system: ItemRef
    valve: ItemRef
    fail_action: str | None = None
    actuator_type: str | None = None
    positioner: str | None = None
    controlled_by: tuple[ItemRef, ...] = ()


@dataclass(frozen=True)
class InstrumentInfo:
    """A `ProcessInstrumentationFunction` with its loop, sensors, targets, and signals."""

    ref: ItemRef
    loop_number: str | None = None
    sensors: tuple[ItemRef, ...] = ()  # its signal generating functions (LT-101 ...)
    senses: tuple[tuple[ItemRef, str | None], ...] = ()  # (item, nozzle tag)
    actuates: tuple[tuple[ItemRef, str | None], ...] = ()  # (item, fail action)
    signals_to: tuple[tuple[ItemRef, str | None, str | None], ...] = ()  # (target, port status, signal type)
    signals_from: tuple[tuple[ItemRef, str | None, str | None], ...] = ()


@dataclass(frozen=True)
class TextBlock:
    """One piece of sheet text: a DEXPI `Note` (with the items citing it) or a drawn `Text`."""

    sheet_id: str
    kind: str  # "note" | "label" | "text"
    text: str
    refs: tuple[ItemRef, ...] = ()
    position: tuple[float, float] | None = None


@dataclass(frozen=True)
class PlantAreaInfo:
    """A native DEXPI `PlantArea` and the items placed in it (`plantArea`)."""

    ref: ItemRef
    name: str
    members: tuple[ItemRef, ...] = ()


@dataclass(frozen=True)
class TripEntry:
    """One switching, alarm, or safety instrument (DEXPI) or interlock (overlay)."""

    source: str  # "dexpi" | "overlay"
    tag: str
    ref: ItemRef | None
    loop: str | None
    safety_class: str | None
    voting: str | None
    location: str | None
    senses: tuple[str, ...]
    actuates: tuple[str, ...]
    setpoint: str | None = None
    active_in_hand: bool | None = None
    notes: str | None = None
    reset: str | None = None
    ipl: bool | None = None


@dataclass(frozen=True)
class ReachHit:
    """One equipment, relief device, multiport valve, or boundary reached from an item."""

    target: ItemRef
    start_nozzle: str | None
    start_chamber: str | None
    target_nozzle: str | None
    target_chamber: str | None
    via: tuple[ItemRef, ...]
    line_numbers: tuple[str, ...]
    crossed_sheets: bool
    direction: str  # "out" | "in" | "undirected"


@dataclass
class PlantTopology:
    """Pre-indexed piping, nozzle, position, instrumentation, and text view over a `Plant`."""

    plant: Plant
    pipe_edges: list[PipeEdge] = field(default_factory=list)
    adj: dict[str, list[PipeEdge]] = field(default_factory=dict)
    nozzle_owner: dict[str, tuple[ItemRef, str | None, str | None]] = field(default_factory=dict)
    nozzles_of: dict[str, list[str]] = field(default_factory=dict)  # owner key -> its nozzles' keys
    positions: dict[str, tuple[float, float]] = field(default_factory=dict)
    item_segment: dict[str, tuple[ItemRef, pc.PipingNetworkSystem | None]] = field(default_factory=dict)
    instruments: dict[str, InstrumentInfo] = field(default_factory=dict)
    instruments_for_item: dict[str, list[ItemRef]] = field(default_factory=dict)
    text_blocks: list[TextBlock] = field(default_factory=list)
    notes_for_item: dict[str, list[TextBlock]] = field(default_factory=dict)
    _roles: dict[str, frozenset[str]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        # Actuated valve key -> its actuator; the modulating ones (positioner or a controller driving them).
        self.actuated_valves: dict[str, ActuatorInfo] = {}
        self.modulating_valves: set[str] = set()
        self._index_nozzles()
        self._index_positions()
        self._index_piping()
        self._index_instrumentation()  # before any roles(): actuation sets a valve's control/on-off role
        self._index_texts()

    def own_keys(self, ref: ItemRef) -> list[str]:
        """The item's own node key and its nozzles' keys."""
        return [ref.qualified_key, *self.nozzles_of.get(ref.qualified_key, ())]

    def _valve_state(self, ref: ItemRef) -> tuple[bool, bool]:
        key = ref.qualified_key
        return key in self.actuated_valves, key in self.modulating_valves

    def roles(self, ref: ItemRef) -> frozenset[str]:
        if (r := self._roles.get(ref.qualified_key)) is None:
            act, mod = self._valve_state(ref)
            r = self._roles[ref.qualified_key] = roles_of(ref.obj, actuated=act, modulating=act and mod)
        return r

    def list_by_type(self, query: str, *, sheet_id: str | None = None) -> list[ItemRef]:
        """Return every conceptual item matching a role name or DEXPI class name."""
        sheets = [self.plant.sheet(sheet_id)] if sheet_id else self.plant.sheets
        q = query.strip().lower()
        out: list[ItemRef] = []
        for s in sheets:
            for obj in s.objects():
                # nozzles, nodes and chambers only for an explicit class query
                if isinstance(obj, (pc.Nozzle, pc.PipingNode, pc.Chamber)) and q not in (
                    type(obj).__name__.lower(),
                    "nozzle",
                    "chamber",
                ):
                    continue
                ref = self.plant.make_ref(s.id, obj)
                act, mod = self._valve_state(ref)
                if matches_type(obj, query, actuated=act, modulating=act and mod):
                    out.append(ref)
        return out

    # ------------------------------------------------------------------
    # Indexing (O(N) single pass per sheet)
    # ------------------------------------------------------------------

    def _index_nozzles(self) -> None:
        for s in self.plant.sheets:
            for obj in s.objects():
                if not isinstance(obj, pc.TaggedPlantItem):
                    continue
                eq_ref = self.plant.make_ref(s.id, obj)
                for nz in getattr(obj, "nozzles", None) or []:
                    nz_ref = self.plant.make_ref(s.id, nz)
                    nz_tag = clean_value(getattr(nz, "subTagName", None)) or nz.id
                    ch = getattr(nz, "chamber", None)
                    ch_name = (
                        (clean_value(getattr(ch, "subTagName", None)) or ch.id) if ch is not None else None
                    )
                    self.nozzle_owner[nz_ref.qualified_key] = (eq_ref, nz_tag, ch_name)
                    self.nozzles_of.setdefault(eq_ref.qualified_key, []).append(nz_ref.qualified_key)

    def _index_positions(self) -> None:
        for s in self.plant.sheets:
            if s.model.diagram is not None:
                self._walk_diagram_positions(s, s.model.diagram)

    def _walk_diagram_positions(self, sheet: Sheet, group: PyDexpiBaseModel) -> None:
        if not isinstance(group, diagram.RepresentationGroup):
            return
        rep = getattr(group, "represents", None)
        if rep is not None:
            qkey = f"{sheet.id}:{rep.id}"
            if qkey not in self.positions and (pos := _group_first_point(group)) is not None:
                self.positions[qkey] = pos
        for child in getattr(group, "groups", None) or []:
            self._walk_diagram_positions(sheet, child)

    def _resolve_piping_endpoint(
        self, sheet_id: str, obj: PyDexpiBaseModel | None
    ) -> tuple[ItemRef | None, str | None, str | None]:
        """The item a pipe end attaches to: a nozzle resolves to its equipment, nozzle tag, and chamber."""
        if obj is None:
            return None, None, None
        qkey = f"{sheet_id}:{obj.id}"
        if qkey in self.nozzle_owner:
            return self.nozzle_owner[qkey]
        return self.plant.get_by_qualified(sheet_id, obj.id) or self.plant.make_ref(sheet_id, obj), None, None

    def _index_piping(self) -> None:
        for s in self.plant.sheets:
            pm = s.plant_model
            if pm is None:
                continue
            for pns in pm.pipingNetworkSystems or []:
                sys_ov = self.plant.override_for(self.plant.make_ref(s.id, pns))
                for seg in pns.segments or []:
                    seg_ref = self.plant.make_ref(s.id, seg)
                    for item in seg.items or []:
                        self.item_segment[f"{s.id}:{item.id}"] = (seg_ref, pns)
                    props = self._segment_props(pns, seg, self.plant.override_for(seg_ref), sys_ov)
                    for conn in seg.connections or []:
                        src, src_nz, src_ch = self._resolve_piping_endpoint(s.id, conn.sourceItem)
                        tgt, tgt_nz, tgt_ch = self._resolve_piping_endpoint(s.id, conn.targetItem)
                        if src is None and tgt is None:
                            continue
                        src = src or self.plant.make_ref(s.id, OpenEnd(id=f"open_src_{conn.id}"))
                        tgt = tgt or self.plant.make_ref(s.id, OpenEnd(id=f"open_tgt_{conn.id}"))
                        self._add_pipe_edge(
                            PipeEdge(
                                edge_id=f"{s.id}:{conn.id}",
                                source=src,
                                target=tgt,
                                sheet_id=s.id,
                                segment_id=seg.id,
                                segment_ref=seg_ref,
                                source_nozzle=src_nz,
                                target_nozzle=tgt_nz,
                                source_chamber=src_ch,
                                target_chamber=tgt_ch,
                                **props,
                            )
                        )

        # Virtual cross-sheet pipe edges joining linked off-page connectors
        for i, link in enumerate(self.plant.off_page_links):
            if link.kind != "pipe":
                continue
            self._add_pipe_edge(
                PipeEdge(
                    edge_id=f"offpage:{i}:{link.source.qualified_key}->{link.target.qualified_key}",
                    source=link.source,
                    target=link.target,
                    sheet_id=link.source.sheet_id,
                    direction=link.direction,
                    off_page=True,
                )
            )

    def _segment_props(
        self,
        pns: pc.PipingNetworkSystem,
        seg: pc.PipingNetworkSegment,
        seg_ov: Any,
        sys_ov: Any,
    ) -> dict[str, Any]:
        """A segment's line data: DEXPI first (segment, then system), then the overlay and its piping spec."""
        piping_class = clean_value(seg.pipingClassCode) or clean_value(pns.pipingClassCode)
        spec = self.plant.piping_spec_for(piping_class)

        def ov(attr: str) -> Any:
            return next((getattr(o, attr) for o in (seg_ov, sys_ov) if o and getattr(o, attr)), None)

        def spec_q(attr: str) -> str | None:
            return fmt_quantity(seg_ov and getattr(seg_ov, attr) or spec and getattr(spec, attr) or None)

        return {
            "line_number": clean_value(pns.lineNumber) or clean_value(seg.segmentNumber),
            "nominal_size": clean_value(seg.nominalDiameterRepresentation)
            or clean_value(pns.nominalDiameterRepresentation),
            "piping_class": piping_class,
            # DEXPI wins over the overlay (FORMAT.md rule 5)
            "fluid": clean_value(seg.fluidCode) or clean_value(pns.fluidCode) or ov("fluid"),
            "insulation": clean_value(seg.insulationType) or clean_value(pns.insulationType),
            "operating_temperature": fmt_quantity(seg.operatingTemperature)
            or fmt_quantity(seg_ov and seg_ov.operating_temperature or None),
            "operating_pressure": fmt_quantity(ov("operating_pressure")),
            "design_pressure": spec_q("design_pressure"),
            "design_temperature": spec_q("design_temperature"),
            "material": (seg_ov.material if seg_ov else None) or (spec.material if spec else None),
            "direction": _segment_direction(seg, seg_ov),
        }

    def _add_pipe_edge(self, edge: PipeEdge) -> None:
        self.pipe_edges.append(edge)
        self.adj.setdefault(edge.source.qualified_key, []).append(edge)
        if edge.target.qualified_key != edge.source.qualified_key:
            self.adj.setdefault(edge.target.qualified_key, []).append(edge)

    def _link(self, item: ItemRef, inst: ItemRef) -> None:
        have = self.instruments_for_item.setdefault(item.qualified_key, [])
        if all(r.qualified_key != inst.qualified_key for r in have):
            have.append(inst)

    def _index_instrumentation(self) -> None:
        for s in self.plant.sheets:
            pm = s.plant_model
            if pm is None:
                continue
            fn_loop = {
                fn.id: clean_value(loop.instrumentationLoopFunctionNumber) or loop.id
                for loop in pm.instrumentationLoopFunctions or []
                for fn in loop.processInstrumentationFunctions or []
            }
            actuators: dict[str, ActuatorInfo] = {}  # actuating system id -> its valve's actuator
            for asys in pm.actuatingSystems or []:
                valve = getattr(asys.operatedValveReference, "valve", None)
                if valve is None:
                    continue
                ca, pos = asys.controlledActuator, asys.positioner
                fail = ca and (
                    ca.failAction.value if ca.failAction else clean_value(ca.failActionRepresentation)
                )
                actuators[asys.id] = ActuatorInfo(
                    system=self.plant.make_ref(s.id, asys),
                    valve=self.plant.get_by_qualified(s.id, valve.id) or self.plant.make_ref(s.id, valve),
                    fail_action=fail or None,
                    actuator_type=ca and clean_value(ca.deviceTypeName),
                    positioner=(clean_value(pos.deviceTypeName) or "positioner") if pos else None,
                )
            drivers: dict[str, list[ItemRef]] = {}  # actuating system id -> instruments driving it
            signals_in: dict[str, list[tuple[ItemRef, str | None, str | None]]] = {}
            infos: list[InstrumentInfo] = []
            for pif in pm.processInstrumentationFunctions or []:
                pif_ref = self.plant.make_ref(s.id, pif)
                sensors, senses, actuates, out = [], [], [], []
                for psg in pif.processSignalGeneratingFunctions or []:
                    sensors.append(psg_ref := self.plant.make_ref(s.id, psg))
                    self._link(psg_ref, pif_ref)
                    if isinstance(psg.systems, pc.MeasuringSystem):
                        self._link(self.plant.make_ref(s.id, psg.systems), pif_ref)
                    target, nz, _ = self._resolve_piping_endpoint(s.id, psg.sensingLocation)
                    if target is not None:
                        senses.append((target, nz))
                        self._link(target, pif_ref)
                for af in pif.actuatingFunctions or []:
                    if (act := actuators.get(getattr(af.systems, "id", ""))) is not None:
                        actuates.append((act.valve, act.fail_action))
                        drivers.setdefault(af.systems.id, []).append(pif_ref)
                        self._link(act.valve, pif_ref)
                        continue
                    target, _, _ = self._resolve_piping_endpoint(s.id, af.actuatingLocation)
                    if target is not None:
                        actuates.append((target, None))
                        self._link(target, pif_ref)
                for scf in pif.signalConveyingFunctions or []:
                    if isinstance(scf, pc.MeasuringLineFunction):
                        continue
                    port = scf.portStatus.value if scf.portStatus else None
                    kind = scf.signalConveyingType.value if scf.signalConveyingType else None
                    src, tgt = scf.source, scf.target
                    if isinstance(tgt, pc.ActuatingFunction) and (
                        act := actuators.get(getattr(tgt.systems, "id", ""))
                    ):
                        out.append((act.valve, port, kind))
                    elif isinstance(src, pc.ProcessInstrumentationFunction) and isinstance(
                        tgt, pc.ProcessInstrumentationFunction
                    ):
                        src_ref, tgt_ref = self.plant.make_ref(s.id, src), self.plant.make_ref(s.id, tgt)
                        if src is pif:
                            out.append((tgt_ref, port, kind))
                        signals_in.setdefault(tgt_ref.qualified_key, []).append((src_ref, port, kind))
                infos.append(
                    InstrumentInfo(
                        pif_ref,
                        fn_loop.get(pif.id),
                        tuple(sensors),
                        tuple(senses),
                        tuple(actuates),
                        tuple(out),
                    )
                )
            for info in infos:
                key = info.ref.qualified_key
                self.instruments[key] = replace(info, signals_from=tuple(signals_in.get(key, ())))
            for asys_id, act in actuators.items():
                by = tuple(drivers.get(asys_id, ()))
                self.actuated_valves[act.valve.qualified_key] = replace(act, controlled_by=by)
                if act.positioner or any(_is_controller(r.tag or "") for r in by):
                    self.modulating_valves.add(act.valve.qualified_key)

        # Overlay `measures` relations: an instrument drawn on an item with no DEXPI sensing location
        for rel in self.plant.overlay.relations if self.plant.overlay else ():
            if rel.kind == "measures":
                inst, item = self.plant.resolve_key_one(rel.from_ref), self.plant.resolve_key_one(rel.to_ref)
                if inst is not None and item is not None:
                    self._link(item, inst)

    def _index_texts(self) -> None:
        for s in self.plant.sheets:
            drawn: list[TextBlock] = []
            note_pos: dict[str, tuple[float, float]] = {}
            if s.model.diagram is not None:
                self._walk_diagram_texts(s, s.model.diagram, None, drawn, note_pos)
            note_refs: dict[str, list[ItemRef]] = {}
            for obj in s.objects():
                for note in getattr(obj, "referencedNotes", None) or []:
                    note_refs.setdefault(note.id, []).append(self.plant.make_ref(s.id, obj))
            pm = s.plant_model
            for note in (pm.notes or []) if pm else []:
                if not (txt := mls_text(note.noteText)):
                    continue
                ident = clean_value(note.localNoteIdentifier)
                refs = tuple(note_refs.get(note.id, ()))
                self._add_text(
                    TextBlock(
                        s.id, "note", f"Note {ident}: {txt}" if ident else txt, refs, note_pos.get(note.id)
                    )
                )
            for blk in drawn:
                self._add_text(blk)

    def _add_text(self, blk: TextBlock) -> None:
        self.text_blocks.append(blk)
        for r in blk.refs:
            self.notes_for_item.setdefault(r.qualified_key, []).append(blk)

    def _walk_diagram_texts(
        self,
        sheet: Sheet,
        group: PyDexpiBaseModel,
        owner: PyDexpiBaseModel | None,
        out: list[TextBlock],
        note_pos: dict[str, tuple[float, float]],
    ) -> None:
        """Drawn `Text` under its represented item; a `Note`'s own drawing gives only its position."""
        if isinstance(group, diagram.RepresentationGroup):
            owner = getattr(group, "represents", None) or owner
            for child in getattr(group, "groups", None) or []:
                self._walk_diagram_texts(sheet, child, owner, out, note_pos)
        elif isinstance(group, diagram.RepresentationTypeGroup):
            kind = "label" if isinstance(group, diagram.Label) else "text"
            for el in getattr(group, "elements", None) or []:
                if not isinstance(el, diagram.Text) or not (txt := clean_value(el.text)):
                    continue
                pos = (el.position.x, el.position.y) if el.position is not None else None
                if isinstance(owner, pc.Note):
                    if pos is not None:
                        note_pos.setdefault(owner.id, pos)
                    continue
                ref = owner and (
                    self.plant.get_by_qualified(sheet.id, owner.id) or self.plant.make_ref(sheet.id, owner)
                )
                out.append(TextBlock(sheet.id, kind, txt, (ref,) if ref else (), pos))

    # ------------------------------------------------------------------
    # Engineering queries
    # ------------------------------------------------------------------

    def instruments_for(self, ref: ItemRef) -> list[ItemRef]:
        """The instruments sensing or actuating *ref* (or one of its nozzles)."""
        found = (i for k in self.own_keys(ref) for i in self.instruments_for_item.get(k, ()))
        return list({i.qualified_key: i for i in found}.values())

    def plant_areas(self) -> list[PlantAreaInfo]:
        """Every native DEXPI `PlantArea` (`Z-1: Tank Bund`) with the items placed in it."""
        out: list[PlantAreaInfo] = []
        for s in self.plant.sheets:
            objs = s.objects()
            for area in (o for o in objs if isinstance(o, pc.PlantArea)):
                code = clean_value(area.plantAreaIdentificationCode)
                name = clean_value(area.plantAreaName)
                members = tuple(
                    self.plant.make_ref(s.id, o) for o in objs if getattr(o, "plantArea", None) is area
                )
                label = ": ".join(x for x in (code, name) if x) or area.id
                out.append(PlantAreaInfo(self.plant.make_ref(s.id, area), label, members))
        return out

    def reach(self, start: ItemRef, *, max_hops: int = 40) -> list[ReachHit]:
        """Walk piping from *start* past valves, fittings, tees, and off-page connectors.

        Stops at equipment, relief devices, multiport valves, or open ends / unmatched off-page
        connectors. Each branch leaves *start* by one nozzle, so chambers of a multi-chamber item stay apart.
        """
        start_key = start.qualified_key
        hits: list[ReachHit] = []
        seen_paths: set[tuple[str, str | None, str | None]] = set()

        for first_edge in self.adj.get(start_key, ()):
            start_nz = first_edge.nozzle_at(start_key)
            start_ch = first_edge.chamber_at(start_key)
            init_lines = [first_edge.line_number] if first_edge.line_number else []
            queue: deque[tuple[ItemRef, list[ItemRef], list[str], bool, str, PipeEdge]] = deque()
            queue.append(
                (
                    first_edge.other(start_key),
                    [],
                    init_lines,
                    first_edge.off_page,
                    first_edge.direction_from(start_key),
                    first_edge,
                )
            )
            visited: set[str] = {start_key}

            while queue:
                curr, via, lines, crossed, cur_dir, inc_edge = queue.popleft()
                ckey = curr.qualified_key
                if ckey in visited:
                    continue
                visited.add(ckey)

                roles = self.roles(curr)
                stop = (
                    isinstance(curr.obj, OpenEnd)
                    or "equipment" in roles
                    or "relief" in roles
                    or is_multiport_valve(curr.obj)
                )
                incident = [e for e in self.adj.get(ckey, ()) if e.edge_id != inc_edge.edge_id]
                if not incident:
                    stop = True

                if stop:
                    tgt_nz = inc_edge.nozzle_at(ckey)
                    if (sig := (ckey, start_nz, tgt_nz)) not in seen_paths:
                        seen_paths.add(sig)
                        hits.append(
                            ReachHit(
                                target=curr,
                                start_nozzle=start_nz,
                                start_chamber=start_ch,
                                target_nozzle=tgt_nz,
                                target_chamber=inc_edge.chamber_at(ckey),
                                via=tuple(via),
                                line_numbers=tuple(dict.fromkeys(lines)),
                                crossed_sheets=crossed or curr.sheet_id != start.sheet_id,
                                direction=_summarize_dir(cur_dir),
                            )
                        )
                    continue

                if len(via) >= max_hops:
                    continue

                next_via = [*via, curr] if _include_in_via(curr, roles) else via
                for edge in incident:
                    other = edge.other(ckey)
                    if other.qualified_key in visited:
                        continue
                    queue.append(
                        (
                            other,
                            next_via,
                            [*lines, edge.line_number] if edge.line_number else lines,
                            crossed or edge.off_page,
                            _combine_dir(cur_dir, edge.direction_from(ckey)),
                            edge,
                        )
                    )
        return hits

    def _name(self, r: ItemRef) -> str:
        """An item's tag, with its key when the tag is used more than once."""
        if not r.tag:
            return r.key
        return f"{r.tag} [{r.key}]" if len(self.plant.resolve(r.tag)) > 1 else r.tag

    def _overlay_label(self, key: str) -> str:
        match = self.plant.resolve_key_one(key)
        return (match.tag or match.key) if match else key

    def trips(self) -> list[TripEntry]:
        """Switching, alarm, safety, and actuating instruments from DEXPI, then overlay interlocks."""
        entries: list[TripEntry] = []
        for info in self.instruments.values():
            pif = info.ref.obj
            letters = (clean_value(pif.processInstrumentationFunctions) or "").upper()
            safety = clean_value(pif.safetyRelevanceClass)
            voting = clean_value(pif.votingSystemRepresentation)
            if not (
                any(ch in letters for ch in "SZAY")
                or safety
                or voting
                or info.actuates
                or any(port for _, port, _ in info.signals_to)
            ):
                continue
            ov = self.plant.override_for(info.ref)
            sp = [
                f"trip {k} {q.format()}"
                for k in ("high", "low")
                if ov and ov.trip and (q := getattr(ov.trip, k))
            ]
            if ov and ov.setpoint:
                sp.append(f"control {ov.setpoint.format()}")
            entries.append(
                TripEntry(
                    source="dexpi",
                    tag=info.ref.tag or info.ref.key,
                    ref=info.ref,
                    loop=info.loop_number,
                    safety_class=safety,
                    voting=voting,
                    location=pif.location.value if pif.location else None,
                    senses=tuple(f"{self._name(r)}.{nz}" if nz else self._name(r) for r, nz in info.senses),
                    actuates=tuple(
                        f"{self._name(r)} ({f})" if f else self._name(r) for r, f in info.actuates
                    ),
                    setpoint=", ".join(sp) or None,
                    notes="; ".join(ov.notes) if ov and ov.notes else None,
                    ipl=ov.ipl if ov else None,
                )
            )
        for il in self.plant.overlay.interlocks if self.plant.overlay else ():
            entries.append(
                TripEntry(
                    source="overlay",
                    tag=f"{il.id}: {il.name}" if il.name else il.id,
                    ref=None,
                    loop=None,
                    safety_class=il.sil,
                    voting=il.voting,
                    location=None,
                    senses=tuple(
                        f"{self._overlay_label(t.ref)} ({t.condition})"
                        if t.condition
                        else self._overlay_label(t.ref)
                        for t in il.triggers
                    ),
                    actuates=tuple(f"{self._overlay_label(a.target)} -> {a.action}" for a in il.actions),
                    setpoint=", ".join(t.setpoint for t in il.triggers if t.setpoint) or None,
                    active_in_hand=il.active_in_hand,
                    notes=il.notes,
                    reset=il.reset,
                )
            )
        return entries

    def reading_order(self, sheet_id: str) -> list[ItemRef]:
        """A sheet's drawn, tagged items (no nozzles) top-to-bottom, then left-to-right."""
        s = self.plant.sheet(sheet_id)
        refs = [
            self.plant.make_ref(s.id, o)
            for o in s.objects()
            if f"{s.id}:{o.id}" in self.positions and not isinstance(o, pc.Nozzle) and object_tag(o)
        ]

        def key(r: ItemRef) -> tuple[int, float]:
            x, y = self.positions[r.qualified_key]
            return round(y / 25.0), x  # 25-unit rows (y grows down), so one line reads left-to-right

        return sorted(refs, key=key)

    def search_text(self, words: list[str], *, sheet_id: str | None = None) -> list[TextBlock]:
        """Text blocks containing every word (any case), on one sheet (id or drawing number) or all."""
        sid = self.plant.sheet(sheet_id).id if sheet_id else None
        needles = [w.lower() for w in words if w.strip()]
        return [
            b
            for b in self.text_blocks
            if (sid is None or b.sheet_id == sid) and all(n in b.text.lower() for n in needles)
        ]

    def find_by_words(self, query: str) -> list[ItemRef]:
        """Items whose tag, class, description, fluid, overlay notes, or linked sheet text hold every word."""
        words = query.lower().split()
        if not words:
            return []
        hits: list[ItemRef] = []
        for s in self.plant.sheets:
            for obj in s.objects():
                if isinstance(obj, (pc.PipingNode, pc.Nozzle, pc.Chamber)):
                    continue
                ref = self.plant.make_ref(s.id, obj)
                parts = [
                    ref.tag,
                    ref.dexpi_type,
                    mls_text(getattr(obj, "equipmentDescription", None)),
                    mls_text(getattr(obj, "pipeConnectorDescription", None)),
                    clean_value(getattr(obj, "fluidCode", None)),
                    *(b.text for b in self.notes_for_item.get(ref.qualified_key, ())),
                ]
                if ov := self.plant.override_for(ref):
                    parts += [ov.fluid, ov.material, ov.service, *ov.notes]
                hay = " ".join(p for p in parts if isinstance(p, str)).lower()
                if all(w in hay for w in words):
                    hits.append(ref)
        return hits


_CONTROLLER = re.compile(r"^[A-Y][DF]?[IR]*C")


def _is_controller(tag: str) -> bool:
    """A controller's letters: a measured variable then C (FIC, LIC, PC, TRC, PDIC), not a switch or alarm."""
    return bool(_CONTROLLER.match(tag.split("-")[0].upper()))


def _include_in_via(ref: ItemRef, roles: frozenset[str]) -> bool:
    """Keep valves, inline instruments, spec breaks, and tagged fittings in reach paths."""
    if isinstance(ref.obj, pc.PipeOffPageConnector):
        return False
    if roles & {"valve", "relief", "safety_fitting", "inline_instrument", "spec_break"}:
        return True
    if roles & {"tee", "fitting"}:
        tag = ref.tag
        return bool(tag and "(untagged)" not in tag.lower())
    return True


def _segment_direction(seg: pc.PipingNetworkSegment, seg_ov: Any) -> str:
    if seg_ov and seg_ov.direction_known is False:
        return "undirected"
    if seg.flowDirection == pc.PipingNetworkSegmentFlowClassification.SINGLEFLOWPIPINGNETWORKSEGMENT:
        return "forward"
    if seg.flowDirection == pc.PipingNetworkSegmentFlowClassification.DUALFLOWPIPINGNETWORKSEGMENT:
        return "undirected"
    if seg_ov and seg_ov.direction_known is True:
        return "forward"
    return "undirected"


def _combine_dir(cur: str, edge: str) -> str:
    """The direction along a path so far: unknown legs keep it, opposing legs make it unknown."""
    if edge in (cur, "--"):
        return cur
    return edge if cur == "--" else "--"


def _summarize_dir(d: str) -> str:
    return {"->": "out", "<-": "in"}.get(d, "undirected")


def _group_first_point(group: diagram.RepresentationGroup) -> tuple[float, float] | None:
    """A group's anchor: its first node position, else its first drawn shape or line point."""
    for np in getattr(group, "nodePositions", None) or []:
        if np.position is not None:
            return (np.position.x, np.position.y)
    for child in getattr(group, "groups", None) or []:
        if isinstance(child, diagram.RepresentationTypeGroup) and not isinstance(
            child, (diagram.Label, diagram.Border)
        ):
            for el in getattr(child, "elements", None) or []:
                if isinstance(el, diagram.ShapeUsage) and el.position is not None:
                    return (el.position.x, el.position.y)
                if isinstance(el, (diagram.PolyLine, diagram.Polygon)) and el.points:
                    return (el.points[0].x, el.points[0].y)
    return None
