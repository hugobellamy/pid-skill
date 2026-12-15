"""Load a single- or multi-sheet DEXPI plant (plus an optional `plant.pid.json` overlay) and look up items.

Keys resolve as in docs/FORMAT.md rule 4: `SHEET:ID`, `SHEET:TAG`, a bare DEXPI id, or a bare tag.
"""

from __future__ import annotations

import logging
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydexpi.loaders.error_registry import ErrorRegistryEntry
from pydexpi.loaders.public import LoadReport, load_json_with_report, load_xml_with_report
from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.pydexpi_classes import EngineeringModel, PlantModel, PyDexpiBaseModel
from pydexpi.query.index import ModelIndex
from pydexpi.toolkits.display_name import get_display_name, get_tag

from pidskill.overlay import OVERLAY_FILENAME, ItemOverride, PipingSpec, PlantOverlay, SheetSpec, load_overlay
from pidskill.values import clean_value, object_tag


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
        return f"{tag} ({self.dexpi_type})" if tag else get_display_name(self.obj)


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


@dataclass
class Plant:
    """A loaded plant: one pyDEXPI model per sheet, plus the optional overlay."""

    name: str
    root: Path
    sheets: list[Sheet]
    overlay: PlantOverlay | None = None
    overlay_path: Path | None = None
    off_page_links: list[OffPageLink] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._sheets_by_id: dict[str, Sheet] = {s.id: s for s in self.sheets}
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


def _load_sheet(sheet_id: str, path: Path, spec: SheetSpec | None, *, strict: bool) -> Sheet:
    report, log = _load_dexpi_file(path, strict=strict)
    return Sheet(
        id=sheet_id,
        path=path,
        model=report.model,
        index=ModelIndex(report.model),
        load_errors=tuple(report.errors),
        load_log=log,
        spec=spec,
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
    return Plant(name=name, root=root, sheets=sheets, overlay=overlay, overlay_path=overlay_path)
