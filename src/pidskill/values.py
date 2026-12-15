"""Values read off DEXPI objects: clean text and quantities, an item's engineering tag (its drawn label when
its class holds none), and pressures in barg."""

from __future__ import annotations

import re
import weakref
from typing import Any

from pydexpi.pydexpi_classes import pydexpi_classes as pc
from pydexpi.pydexpi_classes.core import diagram
from pydexpi.pydexpi_classes.pydexpi_classes import (
    MultiLanguageString,
    PhysicalQuantity,
    PlantModel,
    PyDexpiBaseModel,
    Undefined,
)
from pydexpi.toolkits.display_name import get_tag, instrument_tag
from pydexpi.toolkits.quantity_format import float_to_str, unit_symbol, value_with_symbol


class ObjectNotes:
    """A note per DEXPI object, by identity, held weakly: a plant dropped from memory (the resident server
    loads many) takes its notes with it, and a later object at the same address never sees them."""

    def __init__(self) -> None:
        self._notes: dict[int, tuple[weakref.ref, str]] = {}

    def __setitem__(self, obj: Any, note: str) -> None:
        key = id(obj)
        self._notes[key] = (weakref.ref(obj, lambda _, key=key: self._notes.pop(key, None)), note)

    def get(self, obj: Any) -> str | None:
        held = self._notes.get(id(obj))
        return held[1] if held is not None and held[0]() is obj else None


def clean_value(value: Any) -> Any:
    """Return *value* if meaningful, else `None` (filters `Undefined` and blank strings)."""
    if value is None or isinstance(value, Undefined):
        return None
    if isinstance(value, str):
        s = value.strip()
        return s or None
    return value


def mls_text(value: MultiLanguageString | str | None) -> str | None:
    """Extract readable text from a DEXPI `MultiLanguageString` (or plain string)."""
    value = clean_value(value)
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, MultiLanguageString):
        parts = [
            s.value.strip()
            for s in (value.singleLanguageStrings or [])
            if isinstance(getattr(s, "value", None), str) and s.value.strip()
        ]
        if parts:
            return " / ".join(dict.fromkeys(parts))
    return None


def fmt_quantity(value: PhysicalQuantity | Any) -> str | None:
    """Format a DEXPI `PhysicalQuantity` or overlay `Quantity` into a compact string."""
    value = clean_value(value)
    if value is None:
        return None
    if isinstance(value, PhysicalQuantity):
        return value_with_symbol(
            float_to_str(value.value),
            unit_symbol(value.unit, qualify_pressure_reference=True),
        )
    if hasattr(value, "format"):
        return str(value.format())
    return str(value)


# Tags read from an item's own drawn label, for items whose class has no tag property (DEXPI 2.0.1's
# SafetyValveOrFitting has none). Filled while a plant loads.
_LABEL_TAGS = ObjectNotes()
_TAG_LIKE = re.compile(r"^[A-Z][A-Z0-9]{0,5}-[A-Z0-9][A-Z0-9./-]{0,15}$")


def object_tag(obj: PyDexpiBaseModel) -> str | None:
    """Best human-facing engineering tag for any DEXPI object (printed instrument tags included)."""
    if isinstance(obj, pc.ProcessInstrumentationFunction):
        return instrument_tag(obj) or get_tag(obj)
    if isinstance(obj, pc.SafetyValveOrFitting):
        pos = clean_value(getattr(obj, "positionNumber", None))
        if pos:
            return pos
    return get_tag(obj) or _LABEL_TAGS.get(obj)


def collect_label_tags(model: PlantModel | Any) -> None:
    """Name untagged piping items and equipment by the one tag-like text in their own drawn label."""
    d = model.diagram
    if d is None:
        return

    def walk(group: Any) -> None:
        if isinstance(group, diagram.RepresentationGroup):
            rep = getattr(group, "represents", None)
            if (
                rep is not None
                and isinstance(rep, (pc.PipingComponent, pc.TaggedPlantItem, pc.PropertyBreak))
                and not get_tag(rep)
            ):
                texts = [
                    clean_value(el.text)
                    for child in getattr(group, "groups", None) or []
                    if isinstance(child, diagram.Label)
                    for el in getattr(child, "elements", None) or []
                    if isinstance(el, diagram.Text)
                ]
                tags = [t for t in texts if t and _TAG_LIKE.match(t)]
                if len(tags) == 1:
                    _LABEL_TAGS[rep] = tags[0]
            for child in getattr(group, "groups", None) or []:
                walk(child)

    for g in getattr(d, "groups", None) or []:
        walk(g)


_P_UNITS = [
    (r"mbar\s*\(?a\)?|mbara", 0.001, True),
    (r"mbar\s*\(?g\)?|mbarg|mbar", 0.001, False),
    (r"bar\s*\(?a\)?|bara", 1.0, True),
    (r"bar\s*\(?g\)?|barg|bar", 1.0, False),
    (r"kpa\s*\(?a\)?|kpaa", 0.01, True),
    (r"kpa\s*\(?g\)?|kpag|kpa", 0.01, False),
    (r"mpa\s*\(?a\)?|mpaa", 10.0, True),
    (r"mpa\s*\(?g\)?|mpag|mpa", 10.0, False),
    (r"psi\s*\(?a\)?|psia", 0.0689476, True),
    (r"psi\s*\(?g\)?|psig|psi", 0.0689476, False),
]


def pressure_barg(text: str | None, default_unit: str = "barg") -> float | None:
    """`'600 kPa g'` -> 6.0, `'3 mbarg'` -> 0.003, `'2 bara'` -> 0.987 (gauge), `'6'` -> 6.0 (default)."""
    if not text:
        return None
    m = re.match(r"\s*([-+]?\d+(?:[.,]\d+)?(?:e[-+]?\d+)?)\s*(.*)$", str(text), re.I)
    if not m:
        return None
    val = float(m.group(1).replace(",", "."))
    unit = (m.group(2) or default_unit).strip().lower().replace(".", "")
    for pat, factor, absolute in _P_UNITS:
        if re.fullmatch(pat, unit):
            return val * factor - (1.01325 if absolute else 0.0)
    return None


def design_pressures(obj: Any) -> list[float]:
    """Upper design pressure of each chamber (and of the item itself), in barg."""
    vals: list[float] = []
    for ch in getattr(obj, "chambers", None) or []:
        p = pressure_barg(fmt_quantity(getattr(ch, "upperLimitDesignPressure", None)))
        if p is not None:
            vals.append(p)
    p = pressure_barg(fmt_quantity(getattr(obj, "designPressure", None)))
    if p is not None:
        vals.append(p)
    return sorted(set(vals))
