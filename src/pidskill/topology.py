"""Plant topology over pyDEXPI: piping edges, nozzles and chambers, diagram positions, roles, and reach.

Built in one O(N) pass per sheet, with off-page connectors joined across sheets by `Plant.off_page_links`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.core import diagram
from pydexpi.pydexpi_classes.pydexpi_classes import PyDexpiBaseModel

from pidskill.plant import ItemRef, Plant, Sheet
from pidskill.roles import is_multiport_valve, matches_type, roles_of
from pidskill.values import clean_value, fmt_quantity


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
    """Pre-indexed piping, nozzle, and position view over a `Plant`."""

    plant: Plant
    pipe_edges: list[PipeEdge] = field(default_factory=list)
    adj: dict[str, list[PipeEdge]] = field(default_factory=dict)
    nozzle_owner: dict[str, tuple[ItemRef, str | None, str | None]] = field(default_factory=dict)
    nozzles_of: dict[str, list[str]] = field(default_factory=dict)  # owner key -> its nozzles' keys
    positions: dict[str, tuple[float, float]] = field(default_factory=dict)
    item_segment: dict[str, tuple[ItemRef, pc.PipingNetworkSystem | None]] = field(default_factory=dict)
    _roles: dict[str, frozenset[str]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        # Actuated valve key -> the instruments driving it, and the modulating ones among them.
        self.actuated_valves: dict[str, list] = {}
        self.modulating_valves: set[str] = set()
        self._index_nozzles()
        self._index_positions()
        self._index_piping()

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

    # ------------------------------------------------------------------
    # Engineering queries
    # ------------------------------------------------------------------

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
