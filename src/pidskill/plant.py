"""Load a single- or multi-sheet DEXPI plant (plus an optional `plant.pid.json` overlay) and look up items.

Keys resolve as in docs/FORMAT.md rule 4: `SHEET:ID`, `SHEET:TAG`, a bare DEXPI id, or a bare tag.
Off-page connectors are stitched across sheets: overlay `interpage_links` first, then DEXPI connector
references, then a profile `CrossReferenceLabel` naming the partner.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import logging
import os
import pickle
import re
import warnings
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydexpi.loaders.error_registry import ErrorRegistryEntry
from pydexpi.loaders.public import LoadReport, load_json_with_report, load_xml_with_report
from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.pydexpi_classes import EngineeringModel, PlantModel, PyDexpiBaseModel
from pydexpi.query.index import ModelIndex
from pydexpi.toolkits.display_name import get_display_name, get_tag

from pidskill.overlay import (
    OVERLAY_FILENAME,
    InterpageLink,
    ItemOverride,
    PipingSpec,
    PlantOverlay,
    SheetSpec,
    load_overlay,
)
from pidskill.roles import HELD_CLASS, held_class
from pidskill.values import clean_value, collect_label_tags, object_tag


class PlantLookupError(LookupError):
    """A reference that names no item in the plant."""


class AmbiguousReferenceError(PlantLookupError):
    """A reference that names more than one item."""

    def __init__(self, query: str, matches: list[ItemRef]) -> None:
        self.query = query
        self.matches = matches
        choices = ", ".join(f"{m.qualified_key} ({m.display_name})" for m in matches)
        super().__init__(f"Ambiguous reference {query!r}; matches: {choices}")


@dataclass(frozen=True)
class ItemRef:
    """A DEXPI object scoped to the sheet it is on."""

    sheet_id: str
    object_id: str
    obj: PyDexpiBaseModel
    multi_sheet: bool = False

    @property
    def key(self) -> str:
        """`S1:ID` in a multi-sheet plant, else `ID`."""
        return self.qualified_key if self.multi_sheet else self.object_id

    @property
    def qualified_key(self) -> str:
        """Always sheet-qualified: `S1:ID`."""
        return f"{self.sheet_id}:{self.object_id}"

    @property
    def tag(self) -> str | None:
        return object_tag(self.obj)

    @property
    def dexpi_type(self) -> str:
        return type(self.obj).__name__

    @property
    def display_name(self) -> str:
        tag = self.tag
        if not tag:
            return get_display_name(self.obj)
        held = held_class(self.obj)
        return f"{tag} ({self.dexpi_type}" + (f"; drawn as {held}, no DEXPI class" if held else "") + ")"


@dataclass
class Sheet:
    """One loaded DEXPI sheet: its `EngineeringModel`, an index over it, and what the loader reported."""

    id: str
    path: Path
    model: EngineeringModel
    index: ModelIndex
    load_errors: tuple[ErrorRegistryEntry, ...] = ()
    load_log: tuple[str, ...] = ()
    spec: SheetSpec | None = None
    # Profile properties (names with a `/`, e.g. `acme/CrossReferenceLabel`) pyDEXPI drops while loading,
    # read from the XML: `{object id: {property name without its prefix: string value}}`.
    profile_data: dict[str, dict[str, str]] = field(default_factory=dict)

    def objects(self) -> list[PyDexpiBaseModel]:
        """Every object in the sheet's model, without the `PersistentIdentifier` records themselves."""
        return [o for o in self.index.all_instances if not isinstance(o, pc.PersistentIdentifier)]

    @property
    def plant_model(self) -> PlantModel | None:
        cm = self.model.conceptualModel
        return cm if isinstance(cm, PlantModel) else None

    def _meta(self, attr: str) -> Any:
        pm = self.plant_model
        return clean_value(getattr(pm.metaData, attr, None)) if pm and pm.metaData else None

    @property
    def drawing_number(self) -> str:
        """`MetaData.drawingNumber`, else the file name without its extension."""
        return self._meta("drawingNumber") or self.path.stem

    @property
    def title(self) -> str | None:
        return self._meta("drawingName")

    @property
    def revision(self) -> str | None:
        return self._meta("revisionNumber")

    @property
    def sheet_number(self) -> str | None:
        number = self._meta("sheetNumber")
        return None if number is None else str(number)

    @property
    def project_name(self) -> str | None:
        return self._meta("projectName")


@dataclass(frozen=True)
class OffPageLink:
    """Two off-page connectors joined across (or within) sheets."""

    source: ItemRef
    target: ItemRef
    kind: str  # "pipe" | "signal"
    direction: str  # "forward" | "reverse" | "undirected"
    origin: str  # "overlay" | "dexpi-ref" | "cross-reference"
    notes: str | None = None


@dataclass(frozen=True)
class UnmatchedConnector:
    """An off-page connector not joined to another in the loaded sheets."""

    ref: ItemRef
    connector_number: str | None
    referenced_drawing: str | None
    referenced_connector: str | None
    reason: str  # "external" | "missing_target" | "ambiguous"


@dataclass
class Plant:
    """A loaded plant: one pyDEXPI model per sheet, plus the optional overlay."""

    name: str
    root: Path
    sheets: list[Sheet]
    overlay: PlantOverlay | None = None
    overlay_path: Path | None = None
    off_page_links: list[OffPageLink] = field(default_factory=list)
    unmatched_off_page: list[UnmatchedConnector] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._sheets_by_id: dict[str, Sheet] = {s.id: s for s in self.sheets}
        for s in self.sheets:
            collect_label_tags(s.model)
            for obj in s.objects() if s.profile_data else ():
                held = s.profile_data.get(obj.id, {}).get("unclassified")
                if held:
                    HELD_CLASS[obj] = held
        self._build_lookup_tables()
        self._overrides: dict[str, ItemOverride] = {}
        for key, override in (self.overlay.overrides if self.overlay else {}).items():
            ref = self.resolve_key_one(key)
            if ref is not None:
                self._overrides.setdefault(ref.qualified_key, override)

    @property
    def multi_sheet(self) -> bool:
        return len(self.sheets) > 1

    def sheet(self, sheet_id: str) -> Sheet:
        """The sheet with this id or drawing number (either case-insensitive)."""
        if sheet_id in self._sheets_by_id:
            return self._sheets_by_id[sheet_id]
        wanted = sheet_id.lower()
        for s in self.sheets:
            if wanted in (s.id.lower(), s.drawing_number.lower()):
                return s
        raise KeyError(f"Unknown sheet {sheet_id!r}. Available: {[s.id for s in self.sheets]}")

    def make_ref(self, sheet_id: str, obj: PyDexpiBaseModel) -> ItemRef:
        return ItemRef(sheet_id=sheet_id, object_id=obj.id, obj=obj, multi_sheet=self.multi_sheet)

    def _build_lookup_tables(self) -> None:
        self._by_qualified: dict[str, ItemRef] = {}
        self._by_id: dict[str, list[ItemRef]] = {}
        self._by_tag: dict[str, list[ItemRef]] = {}
        self._by_tag_lower: dict[str, list[ItemRef]] = {}
        for sheet in self.sheets:
            for obj in sheet.objects():
                ref = self.make_ref(sheet.id, obj)
                self._by_qualified[ref.qualified_key] = ref
                self._by_id.setdefault(obj.id, []).append(ref)
                for tag in dict.fromkeys(t for t in (object_tag(obj), get_tag(obj)) if t):
                    self._by_tag.setdefault(tag, []).append(ref)
                    self._by_tag_lower.setdefault(tag.lower(), []).append(ref)

    def get_by_qualified(self, sheet_id: str, object_id: str) -> ItemRef | None:
        return self._by_qualified.get(f"{sheet_id}:{object_id}")

    def resolve_key(self, key: str) -> list[ItemRef]:
        """Resolve an overlay key (rule 4): `SHEET:ID` or `ID`, `ID` being a DEXPI id, else an exact tag."""
        k = key.strip()
        sheet_id: str | None = None
        if ":" in k:
            sheet_part, rest = k.split(":", 1)
            if sheet_part in self._sheets_by_id:
                sheet_id, k = sheet_part, rest
        for table in (self._by_id, self._by_tag):
            matches = table.get(k, [])
            if sheet_id is not None:
                matches = [m for m in matches if m.sheet_id == sheet_id]
            if matches:
                return _dedupe_refs(matches)
        return []

    def resolve_key_one(self, key: str) -> ItemRef | None:
        """The one object *key* names, or `None` when it names none or several."""
        matches = _prefer_non_loop(self.resolve_key(key))
        return matches[0] if len(matches) == 1 else None

    def resolve(self, query: str) -> list[ItemRef]:
        """Every item a typed reference names: `S1:ID`, `S1:TAG`, `PID-001:TAG`, `TAG`, or `ID`.

        Unqualified, an exact tag wins over a DEXPI id, and a case-insensitive tag comes last.
        """
        q = query.strip()
        if not q:
            return []
        if ":" in q:
            sheet_part, rest = q.split(":", 1)
            try:
                sheet_id = self.sheet(sheet_part).id
            except KeyError:
                sheet_id = None
            if sheet_id is not None:
                exact = self._by_qualified.get(f"{sheet_id}:{rest}")
                if exact is not None:
                    return [exact]
                matches = [r for r in self._by_tag.get(rest, []) if r.sheet_id == sheet_id] or [
                    r for r in self._by_tag_lower.get(rest.lower(), []) if r.sheet_id == sheet_id
                ]
                return _dedupe_refs(matches)
        for matches in (self._by_tag.get(q), self._by_id.get(q), self._by_tag_lower.get(q.lower())):
            if matches:
                return _dedupe_refs(matches)
        return []

    def resolve_one(self, query: str) -> ItemRef:
        """The one item *query* names; raises `PlantLookupError` or `AmbiguousReferenceError`."""
        matches = self.resolve(query)
        if not matches:
            raise PlantLookupError(f"No item matching {query!r}.")
        best = _prefer_non_loop(matches)
        if len(best) > 1:
            raise AmbiguousReferenceError(query, matches)
        return best[0]

    def override_for(self, ref: ItemRef) -> ItemOverride | None:
        """The overlay's `ItemOverride` for *ref*, its key resolved by rule 4."""
        return self._overrides.get(ref.qualified_key)

    def piping_spec_for(self, code: str | None) -> PipingSpec | None:
        """The overlay's piping spec for a piping class code (e.g. `CS-150`), matched case-insensitively."""
        code = clean_value(code)
        if not code or not self.overlay:
            return None
        specs = self.overlay.piping_specs
        if code in specs:
            return specs[code]
        return next((spec for k, spec in specs.items() if k.lower() == code.lower()), None)

    def partners(self, ref: ItemRef) -> list[ItemRef]:
        """The off-page connectors *ref* is linked to (where its line continues)."""
        k = ref.qualified_key
        return [
            link.target if link.source.qualified_key == k else link.source
            for link in self.off_page_links
            if k in (link.source.qualified_key, link.target.qualified_key)
        ]


def _prefer_non_loop(matches: list[ItemRef]) -> list[ItemRef]:
    """An instrument and its loop often share a tag: prefer the one object that is not the loop."""
    if len(matches) <= 1:
        return matches
    non_loops = [m for m in matches if not isinstance(m.obj, pc.InstrumentationLoopFunction)]
    if len(non_loops) == 1:
        return non_loops
    # equipment and an instrument function carrying its tag (a motor's or package's controls): the item
    items = [m for m in non_loops if isinstance(m.obj, (pc.TaggedPlantItem, pc.PipingComponent))]
    functions = (pc.ProcessInstrumentationFunction, pc.InstrumentationLoopFunction)
    if len(items) == 1 and all(isinstance(m.obj, functions) for m in matches if m is not items[0]):
        return items
    return matches


def _dedupe_refs(refs: list[ItemRef]) -> list[ItemRef]:
    return list({r.qualified_key: r for r in refs}.values())


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(f"{record.levelname.lower()}: {record.getMessage()}")


def _load_dexpi_file(path: Path, *, strict: bool = False) -> tuple[LoadReport, tuple[str, ...]]:
    """Load one DEXPI XML or JSON file, with what pyDEXPI logged or warned while loading it.

    Raises `ValueError` naming the file when it is not readable DEXPI.
    """
    raw = path.read_bytes()
    capture = _Capture()
    logger = logging.getLogger("pydexpi")
    logger.addHandler(capture)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            if path.suffix.lower() == ".json":
                report = load_json_with_report(raw, strict=strict)
            else:
                report = load_xml_with_report(raw, strict=strict)
    except (SyntaxError, ValueError) as e:  # lxml's parse errors are SyntaxErrors
        raise ValueError(f"{path.name}: not a readable DEXPI file ({e})") from e
    finally:
        logger.removeHandler(capture)
    return report, (*capture.messages, *(f"warning: {w.message}" for w in caught))


_CACHE_FORMAT = 1


def _pydexpi_version() -> str:
    try:
        return importlib.metadata.version("pydexpi")
    except importlib.metadata.PackageNotFoundError:
        return "?"


def _cache_dir() -> Path | None:
    """Where loaded sheets are pickled: `$PID_CACHE_DIR` (the `pid` wrapper sets it), else nowhere."""
    d = os.environ.get("PID_CACHE_DIR")
    return Path(d) if d else None


def _load_dexpi_file_cached(
    path: Path, *, strict: bool = False
) -> tuple[LoadReport, tuple[str, ...], dict[str, dict[str, str]]]:
    """`_load_dexpi_file` plus `_profile_data`, through a pickle cache keyed by the file's bytes and the
    pyDEXPI version: a many-sheet plant loads in a fraction of the time on the second call."""
    cache = _cache_dir()
    if cache is None:
        return (*_load_dexpi_file(path, strict=strict), _profile_data(path))
    h = hashlib.sha256(path.read_bytes())
    h.update(f"{_CACHE_FORMAT}|{_pydexpi_version()}|{strict}".encode())
    cached = cache / f"{h.hexdigest()[:24]}.pickle"
    try:
        with cached.open("rb") as f:
            return pickle.load(f)
    except (OSError, pickle.PickleError, EOFError, AttributeError, ImportError):
        pass
    result = (*_load_dexpi_file(path, strict=strict), _profile_data(path))
    try:
        cache.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(f".{os.getpid()}.tmp")
        with tmp.open("wb") as f:
            pickle.dump(result, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, cached)
    except (OSError, pickle.PickleError, RecursionError, TypeError):
        pass
    return result


def _natural_key(name: str) -> list[Any]:
    """Name order with numbers compared as numbers: sheet2 before sheet10."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def _discover_sheet_files(directory: Path) -> list[Path]:
    """The DEXPI XML and JSON files in *directory*, other than the overlay and graphic-error reports."""
    return [
        p
        for p in sorted(directory.iterdir(), key=lambda p: _natural_key(p.name))
        if p.is_file()
        and p.suffix.lower() in {".xml", ".json"}
        and p.name != OVERLAY_FILENAME
        and not p.name.endswith(".graphic_errors.xml")
    ]


def _profile_data(path: Path) -> dict[str, dict[str, str]]:
    """`{object id: {name: value}}` for each `<Data property="prefix/Name"><String>` directly on an Object."""
    if path.suffix.lower() != ".xml":
        return {}
    out: dict[str, dict[str, str]] = {}
    stack: list[str | None] = []
    try:
        for event, el in ET.iterparse(path, events=("start", "end")):
            if el.tag == "Object":
                if event == "start":
                    stack.append(el.get("id"))
                else:
                    stack.pop()
                    el.clear()
            elif event == "end" and el.tag == "Data" and stack and stack[-1]:
                prop = el.get("property") or ""
                val = el.find("String")
                if "/" in prop and val is not None and val.text and val.text.strip():
                    out.setdefault(stack[-1], {})[prop.rsplit("/", 1)[1]] = val.text.strip()
    except ET.ParseError:
        pass
    return out


def _load_sheet(sheet_id: str, path: Path, spec: SheetSpec | None, *, strict: bool) -> Sheet:
    report, log, profile_data = _load_dexpi_file_cached(path, strict=strict)
    return Sheet(
        id=sheet_id,
        path=path,
        model=report.model,
        index=ModelIndex(report.model),
        load_errors=tuple(report.errors),
        load_log=log,
        spec=spec,
        profile_data=profile_data,
    )


def _sheet_order(sheet: Sheet) -> tuple[Any, ...]:
    """`MetaData.sheetNumber` when it is a number, then the file name in natural order."""
    number = sheet.sheet_number
    rank = (0, int(number)) if number and number.isdigit() else (1, 0)
    return (*rank, _natural_key(sheet.path.name))


def load_plant(path: str | Path, *, strict: bool = False) -> Plant:
    """Load a single DEXPI file, a `plant.pid.json` overlay, or a folder of sheets.

    With an overlay, its `sheets` list names the sheets. Without one, a folder's DEXPI files become sheets
    S1, S2, ... ordered by `MetaData.sheetNumber`, else by file name in natural order (rule 3).
    """
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Path does not exist: {p}")
    if p.is_dir() and not (p / OVERLAY_FILENAME).is_file() and not _discover_sheet_files(p):
        # a folder holding the plant folder (an issue with `documents/` and `plant/`): load the one below
        below = sorted(q for q in p.rglob(OVERLAY_FILENAME) if len(q.relative_to(p).parts) <= 4)
        if len(below) == 1:
            return load_plant(below[0], strict=strict)
        if below:
            raise FileNotFoundError(
                f"Several plant folders below {p}: {', '.join(str(q.parent) for q in below)}"
            )
    if p.is_dir() and (p / OVERLAY_FILENAME).is_file():
        p = p / OVERLAY_FILENAME

    overlay: PlantOverlay | None = None
    overlay_path: Path | None = None
    if p.name == OVERLAY_FILENAME:
        overlay_path, overlay, root = p, load_overlay(p), p.parent
        if not overlay.sheets:
            raise ValueError(f"No DEXPI sheets listed in {p}")
        sheets = [_load_sheet(s.id, (root / s.dexpi).resolve(), s, strict=strict) for s in overlay.sheets]
    elif p.is_dir():
        root = p
        files = _discover_sheet_files(p)
        if not files:
            raise FileNotFoundError(f"No DEXPI XML/JSON files or {OVERLAY_FILENAME} found in {p}")
        loaded = sorted((_load_sheet("", f, None, strict=strict) for f in files), key=_sheet_order)
        for i, sheet in enumerate(loaded, start=1):
            sheet.id = f"S{i}"
        sheets = loaded
    else:
        root = p.parent
        sheets = [_load_sheet("S1", p, None, strict=strict)]

    name = (
        (overlay.name if overlay else None)
        or next((s.project_name for s in sheets if s.project_name), None)
        or (root.name if overlay_path or p.is_dir() else p.stem)
    )
    plant = Plant(name=name, root=root, sheets=sheets, overlay=overlay, overlay_path=overlay_path)
    _stitch_off_page_connectors(plant)
    return plant


_CROSS_REF = "CrossReferenceLabel"
_BY_NUMBER = (pc.PipeOffPageConnectorReferenceByNumber, pc.SignalOffPageConnectorReferenceByNumber)
_BY_OBJECT = (pc.PipeOffPageConnectorObjectReference, pc.SignalOffPageConnectorObjectReference)


def _connector_kind(obj: Any) -> str | None:
    if isinstance(obj, pc.PipeOffPageConnector):
        return "pipe"
    if isinstance(obj, pc.SignalOffPageConnector):
        return "signal"
    return None


def _connector_number(obj: Any) -> str | None:
    return clean_value(
        getattr(obj, "pipeConnectorNumber", None) or getattr(obj, "signalConnectorNumber", None)
    )


def _orient_pair(a: ItemRef, b: ItemRef) -> tuple[ItemRef, ItemRef, str]:
    """Order a pair of pipe off-page connectors FlowOut -> FlowIn when the classes say so."""
    if isinstance(a.obj, pc.FlowOutPipeOffPageConnector) and isinstance(b.obj, pc.FlowInPipeOffPageConnector):
        return a, b, "forward"
    if isinstance(b.obj, pc.FlowOutPipeOffPageConnector) and isinstance(a.obj, pc.FlowInPipeOffPageConnector):
        return b, a, "forward"
    return a, b, "undirected"


def _partner_by_label(
    plant: Plant,
    ref: ItemRef,
    kind: str,
    label: str,
    by_number: dict[tuple[str, str], list[ItemRef]],
    used: set[str],
) -> ItemRef | None:
    """The one connector of the same kind on another sheet whose id, or else whose number, is *label*."""
    cands = [
        r
        for r in plant._by_id.get(label, [])
        if r.sheet_id != ref.sheet_id and _connector_kind(r.obj) == kind
    ]
    if not cands:
        cands = [r for r in by_number.get((kind, label.lower()), []) if r.sheet_id != ref.sheet_id]
    cands = [r for r in cands if r.qualified_key not in used]
    return cands[0] if len(cands) == 1 else None


def _overlay_link(plant: Plant, link: InterpageLink) -> OffPageLink | None:
    src = plant.resolve_key_one(f"{link.from_ref.sheet}:{link.from_ref.id}")
    tgt = plant.resolve_key_one(f"{link.to_ref.sheet}:{link.to_ref.id}")
    if src is None or tgt is None:
        return None
    return OffPageLink(src, tgt, link.kind, link.direction, origin="overlay", notes=link.notes)


def _stitch_off_page_connectors(plant: Plant) -> None:
    """Join off-page connectors: overlay links, then DEXPI references, then profile cross-reference labels.

    Connectors left over (referencing a drawing not loaded, or nothing at all) go to `unmatched_off_page`.
    """
    links: list[OffPageLink] = []
    used: set[str] = set()

    def join(a: ItemRef, b: ItemRef, kind: str, origin: str) -> None:
        src, tgt, direction = _orient_pair(a, b)
        links.append(OffPageLink(src, tgt, kind, direction, origin=origin))
        used.update((a.qualified_key, b.qualified_key))

    for overlay_link in plant.overlay.interpage_links if plant.overlay else ():
        link = _overlay_link(plant, overlay_link)
        if link is not None:
            links.append(link)
            used.update((link.source.qualified_key, link.target.qualified_key))

    sheets_by_drawing: dict[str, list[str]] = {}
    for s in plant.sheets:
        for alias in dict.fromkeys((s.id.lower(), s.drawing_number.lower())):
            sheets_by_drawing.setdefault(alias, []).append(s.id)

    connectors: list[tuple[ItemRef, str, str | None]] = []
    by_number: dict[tuple[str, str], list[ItemRef]] = {}
    for s in plant.sheets:
        for obj in s.objects():
            kind = _connector_kind(obj)
            if kind is None:
                continue
            ref, num = plant.make_ref(s.id, obj), _connector_number(obj)
            connectors.append((ref, kind, num))
            if num:
                by_number.setdefault((kind, num.lower()), []).append(ref)

    unmatched: list[UnmatchedConnector] = []
    for ref, kind, num in connectors:
        if ref.qualified_key in used:
            continue
        cref = getattr(ref.obj, "connectorReference", None)
        if isinstance(cref, _BY_OBJECT) and cref.referencedConnector is not None:
            partner = plant.get_by_qualified(ref.sheet_id, cref.referencedConnector.id)
            if partner is not None and partner.qualified_key not in used:
                join(ref, partner, kind, "dexpi-ref")
                continue
        ref_dwg = clean_value(cref.referencedDrawingNumber) if isinstance(cref, _BY_NUMBER) else None
        ref_num = clean_value(cref.referencedConnectorNumber) if isinstance(cref, _BY_NUMBER) else None

        label = plant.sheet(ref.sheet_id).profile_data.get(ref.object_id, {}).get(_CROSS_REF)
        if label and not (ref_dwg and ref_num):
            partner = _partner_by_label(plant, ref, kind, label, by_number, used)
            if partner is not None:
                join(ref, partner, kind, "cross-reference")
                continue

        target_sheets = sheets_by_drawing.get(ref_dwg.lower(), []) if ref_dwg and ref_num else []
        if not target_sheets:
            unmatched.append(UnmatchedConnector(ref, num, ref_dwg, ref_num, reason="external"))
            continue
        cands = [
            c
            for c in by_number.get((kind, ref_num.lower()), [])
            if c.sheet_id in target_sheets
            and c.qualified_key != ref.qualified_key
            and c.qualified_key not in used
        ]
        if len(cands) == 1:
            join(ref, cands[0], kind, "dexpi-ref")
        else:
            reason = "ambiguous" if cands else "missing_target"
            unmatched.append(UnmatchedConnector(ref, num, ref_dwg, ref_num, reason=reason))

    plant.off_page_links = links
    plant.unmatched_off_page = unmatched
