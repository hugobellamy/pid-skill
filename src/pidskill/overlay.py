"""Optional `plant.pid.json` overlay for engineering data that DEXPI 2.0.1 does not represent."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

OVERLAY_FILENAME = "plant.pid.json"
OVERLAY_FORMAT = "pid-overlay@1"


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Quantity(_StrictModel):
    """A physical quantity with numeric value and unit string."""

    value: float
    unit: str

    def format(self) -> str:
        val = f"{self.value:g}"
        return f"{val} {self.unit}".strip()


class SheetSpec(_StrictModel):
    """One DEXPI sheet file inside a multi-sheet plant."""

    id: str
    dexpi: str


class EndpointRef(_StrictModel):
    """An off-page connector on a specific sheet (by DEXPI id or connector number)."""

    sheet: str
    id: str


class InterpageLink(_StrictModel):
    """Explicit inter-page link between two off-page connectors."""

    from_ref: EndpointRef = Field(alias="from")
    to_ref: EndpointRef = Field(alias="to")
    kind: Literal["pipe", "signal"] = "pipe"
    direction: Literal["forward", "reverse", "undirected"] = "forward"
    notes: str | None = None


class PipingSpec(_StrictModel):
    """Material and design limits for a piping class code (e.g. CS-150)."""

    material: str | None = None
    rating: str | None = None
    design_pressure: Quantity | None = None
    design_temperature: Quantity | None = None
    notes: str | None = None


Position = Literal["open", "closed", "throttled"]


class TripPoints(_StrictModel):
    """Trip set points of an instrument: a high trip, a low trip, or both."""

    high: Quantity | None = None
    low: Quantity | None = None


class Substance(_StrictModel):
    """One substance an item holds or carries, optionally with its fraction."""

    name: str
    cas: str | None = None
    fraction: float | None = Field(default=None, ge=0, le=1)
    basis: Literal["mass", "mole", "volume"] | None = None
    phase: Literal["gas", "liquid", "solid", "two_phase"] | None = None


class ItemOverride(_StrictModel):
    """Extra engineering attributes for one DEXPI object (keyed by tag or `SHEET:ID`)."""

    normal_position: Position | None = None
    locked_state: Literal["locked_open", "locked_closed", "car_seal_open", "car_seal_closed"] | None = None
    fail_position: str | None = None
    position_indication: bool | None = None
    design_pressure: Quantity | None = None
    design_temperature: Quantity | None = None
    operating_pressure: Quantity | None = None
    operating_temperature: Quantity | None = None
    set_pressure: Quantity | None = None
    setpoint: Quantity | None = None
    trip: TripPoints | None = None
    ipl: bool | None = None
    material: str | None = None
    fluid: str | None = None
    contents: list[Substance] = Field(default_factory=list)
    hazards: list[str] = Field(default_factory=list)
    service: str | None = None
    direction_known: bool | None = None
    notes: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class InterlockTrigger(_StrictModel):
    """An instrument or condition that initiates an interlock."""

    ref: str
    setpoint: str | None = None
    condition: str | None = None


class InterlockAction(_StrictModel):
    """A final element action commanded by an interlock."""

    target: str
    action: str


class Interlock(_StrictModel):
    """A safety trip or process interlock (cause and effect)."""

    id: str
    name: str | None = None
    triggers: list[InterlockTrigger] = Field(default_factory=list)
    actions: list[InterlockAction] = Field(default_factory=list)
    voting: str | None = None
    reset: Literal["manual", "automatic"] | None = None
    sil: str | None = None
    active_in_hand: bool | None = None
    notes: str | None = None


class Mode(_StrictModel):
    """An operating mode (start-up, normal, regeneration...) with the valve positions it needs."""

    id: str
    name: str | None = None
    valve_positions: dict[str, Position] = Field(default_factory=dict)
    notes: str | None = None


class Relation(_StrictModel):
    """A link between two objects that DEXPI 2.0.1 has no association for."""

    kind: Literal["measures", "heats", "cools", "located_in", "feeds"]
    from_ref: str = Field(alias="from")
    to_ref: str = Field(alias="to")
    notes: str | None = None


class DocumentRef(_StrictModel):
    """A companion plant document (SOP, certificate, risk assessment, spec)."""

    path: str
    kind: str | None = None
    title: str | None = None


class PlantOverlay(_StrictModel):
    """Top-level `plant.pid.json` overlay schema."""

    format: Literal["pid-overlay@1"] = OVERLAY_FORMAT
    name: str | None = None
    produced_by: dict[str, Any] | None = None
    sheets: list[SheetSpec] = Field(default_factory=list)
    interpage_links: list[InterpageLink] = Field(default_factory=list)
    piping_specs: dict[str, PipingSpec] = Field(default_factory=dict)
    overrides: dict[str, ItemOverride] = Field(default_factory=dict)
    interlocks: list[Interlock] = Field(default_factory=list)
    modes: list[Mode] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)
    documents: list[DocumentRef] = Field(default_factory=list)

    @field_validator("sheets")
    @classmethod
    def _unique_sheet_ids(cls, sheets: list[SheetSpec]) -> list[SheetSpec]:
        ids = [s.id for s in sheets]
        if dup := sorted({i for i in ids if ids.count(i) > 1}):
            raise ValueError(f"duplicate sheet ids: {', '.join(dup)} (each sheet needs its own id)")
        return sheets


def load_overlay(path: Path) -> PlantOverlay:
    """Read and validate a `plant.pid.json` overlay file."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    return PlantOverlay.model_validate(raw)


def validate_overlay_file(path: Path) -> list[str]:
    """Return human-readable validation errors for an overlay file, or `[]` if valid."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"Cannot read overlay {path}: {exc}"]
    try:
        PlantOverlay.model_validate(raw)
    except ValidationError as exc:
        return [f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()]
    return []


def overlay_keys(overlay: PlantOverlay) -> list[tuple[str, str]]:
    """Every object key the overlay uses, as `(where, key)`, for checking that each resolves."""
    out: list[tuple[str, str]] = [("overrides", k) for k in overlay.overrides]
    for link in overlay.interpage_links:
        out.append(("interpage_links", f"{link.from_ref.sheet}:{link.from_ref.id}"))
        out.append(("interpage_links", f"{link.to_ref.sheet}:{link.to_ref.id}"))
    for il in overlay.interlocks:
        out.extend((f"interlocks.{il.id}", t.ref) for t in il.triggers)
        out.extend((f"interlocks.{il.id}", a.target) for a in il.actions)
    for mode in overlay.modes:
        out.extend((f"modes.{mode.id}", k) for k in mode.valve_positions)
    for rel in overlay.relations:
        out.extend((f"relations.{rel.kind}", k) for k in (rel.from_ref, rel.to_ref))
    return out
