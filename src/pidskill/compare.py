"""Plant lists (`pid compare`): a CSV or JSON list's tags reconciled with the drawn plant."""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydexpi.pydexpi_classes import pydexpi_classes as pc

from pidskill.plant import ItemRef, Plant
from pidskill.topology import PlantTopology
from pidskill.values import object_tag

KEY_COLS = ("tag", "line_number", "line_no", "line", "item", "item_tag", "tag_number", "number", "id")
COLS: dict[str, tuple[str, ...]] = {
    "sheet": ("sheet", "sheet_no", "sheet_number", "drawing", "drawing_number", "pid", "dwg"),
}
_FUZZY: dict[str, tuple[tuple[str, ...], ...]] = {"sheet": (("sheet",), ("drawing",), ("dwg",))}
TAG_RE = re.compile(r"^[A-Z]{1,6}[0-9]*-?[A-Z0-9]+[A-Z0-9./-]*$", re.I)
_BAD_FILE = "lists must be UTF-8 CSV or JSON (save .xlsx as CSV)"
# pressure units a column name can carry, longest first so `mbarg` is not read as `barg`
_UNITS = "mbarg mbara barg bara kpag kpaa kpa mpag mpa psig psia mbar bar".split()


# --- reading the list ------------------------------------------------------------------------------------


def _norm_col(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _flat(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, dict):
        if "value" in v:
            return f"{v.get('value')} {v.get('unit') or ''}".strip()
        return json.dumps(v)
    if isinstance(v, list):
        return " ".join(_flat(x) for x in v)
    return str(v).strip()


def read_table(path: Path) -> list[dict[str, str]]:
    """Rows of a CSV file, or every object with a tag-like key in a JSON file (`_section`: its list's key).
    UTF-8, else Windows-1252 (Excel's plain "CSV" export)."""
    raw = path.read_bytes()
    if raw[:4] == b"PK\x03\x04":  # a zip: .xlsx or another Office file
        raise ValueError(f"{path.name}: {_BAD_FILE}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("cp1252")
        except UnicodeDecodeError as e:
            raise ValueError(f"{path.name}: {_BAD_FILE}") from e
    if path.suffix.lower() == ".json":
        rows: list[dict[str, str]] = []

        def walk(o: Any, section: str) -> None:
            if isinstance(o, list):
                for x in o:
                    if isinstance(x, dict) and any(_norm_col(k) in KEY_COLS + ("target",) for k in x):
                        rows.append({"_section": section, **{_norm_col(k): _flat(v) for k, v in x.items()}})
                    else:
                        walk(x, section)
            elif isinstance(o, dict):
                for k, v in o.items():
                    walk(v, k)

        walk(json.loads(text), "")
        return rows
    reader = csv.DictReader(io.StringIO(text, newline=""))
    return [{_norm_col(k): (v or "").strip() for k, v in r.items() if k} for r in reader]


def pick(cols: list[str], names: tuple[str, ...]) -> str | None:
    return next((n for n in names if n in cols), None)


def pick_fuzzy(cols: list[str], role: str, key_col: str) -> str | None:
    """The first column whose name holds every word of one of the role's word sets (not the key column)."""
    for col in cols:
        if col != key_col and any(all(w in col for w in words) for words in _FUZZY.get(role, ())):
            return col
    return None


def col_unit(col: str | None) -> str:
    """The pressure unit a column's name gives its bare numbers (`set_barg_stamped` -> barg), else barg."""
    return next((u for u in _UNITS if col and re.search(rf"(^|_){u}(_|$)", col)), "barg")


def _sheet_number(text: str) -> int | None:
    m = re.search(r"(\d+)\s*$", text or "")
    return int(m.group(1)) if m else None


def _dl1(a: str, b: str) -> bool:
    """Damerau-Levenshtein distance of exactly 1 (one substitution, insertion, deletion or swap)."""
    if abs(len(a) - len(b)) > 1:
        return False
    a, b = a.upper(), b.upper()
    if a == b:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (
            len(diff) == 2
            and diff[1] == diff[0] + 1
            and a[diff[0]] == b[diff[1]]
            and a[diff[1]] == b[diff[0]]
        )
    if len(a) > len(b):
        a, b = b, a
    return any(b[:i] + b[i + 1 :] == a for i in range(len(b)))


# --- the drawn plant --------------------------------------------------------------------------------------


def _category(topo: PlantTopology, ref: ItemRef) -> str:
    obj = ref.obj
    if isinstance(obj, pc.ProcessInstrumentationFunction):
        return "instrument"
    roles = topo.roles(ref)
    if "relief" in roles:
        return "relief"
    if "valve" in roles:
        return "valve"
    if isinstance(obj, (pc.PipeOffPageConnector, pc.SignalOffPageConnector)):
        return "connector"
    if isinstance(obj, pc.PipingComponent):
        return "piping item"
    if "driver" in roles:
        return "driver"
    if isinstance(obj, pc.TaggedPlantItem):
        return "equipment"
    return "other"


_CAT_ORDER = ("equipment", "relief", "valve", "piping item", "instrument", "driver", "connector", "other")
_UNTAGGED = (
    pc.Nozzle,
    pc.PipingNode,
    pc.Chamber,
    pc.PipingNetworkSegment,
    pc.PipingNetworkSystem,
    pc.PersistentIdentifier,
)


def _primary(topo: PlantTopology, refs: list[ItemRef]) -> str:
    cats = {_category(topo, x) for x in refs}
    return next(c for c in _CAT_ORDER if c in cats)


def _primary_ref(topo: PlantTopology, refs: list[ItemRef]) -> ItemRef:
    cat = _primary(topo, refs)
    return next(x for x in refs if _category(topo, x) == cat)


class Drawn:
    """Everything with a tag on the drawings (on the given sheets), by tag."""

    def __init__(self, plant: Plant, topo: PlantTopology, sheets: set[str] | None):
        self.plant, self.topo = plant, topo
        self.items: dict[str, list[ItemRef]] = defaultdict(list)
        for s in plant.sheets:
            if sheets and s.id not in sheets:
                continue
            for obj in s.objects():
                if isinstance(obj, _UNTAGGED):
                    continue
                tag = object_tag(obj)
                if tag and TAG_RE.match(tag) and tag != obj.id:
                    self.items[tag].append(plant.make_ref(s.id, obj))


# --- the comparison ---------------------------------------------------------------------------------------


@dataclass
class Result:
    path: Path
    key_col: str
    n_rows: int
    matched: int = 0
    listed_not_drawn: list[str] = field(default_factory=list)
    drawn_not_listed: list[str] = field(default_factory=list)
    near: list[str] = field(default_factory=list)
    diffs: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _sheet_label(plant: Plant, sid: str) -> str:
    s = plant.sheet(sid)
    return f"{sid} ({s.drawing_number})" if s.drawing_number and s.drawing_number != sid else sid


def _where(plant: Plant, refs: list[ItemRef]) -> str:
    return ", ".join(_sheet_label(plant, s) for s in sorted({x.sheet_id for x in refs}))


def _sheet_ok(plant: Plant, listed: str, sheet_ids: set[str]) -> bool:
    want = listed.strip().lower()
    num = _sheet_number(listed)
    for sid in sheet_ids:
        s = plant.sheet(sid)
        if want in {sid.lower(), (s.drawing_number or "").lower()}:
            return True
        if num is not None and num in (_sheet_number(sid), _sheet_number(s.drawing_number or "")):
            return True
    return False


def compare(
    plant: Plant,
    topo: PlantTopology,
    path: Path,
    *,
    sheets: list[str] | None = None,
    key: str | None = None,
) -> Result:
    """Reconcile the list's tags with the drawn ones: matched, near-misses, listed only, drawn only."""
    rows = read_table(path)
    cols = sorted({c for r in rows for c in r})
    key_col = (
        _norm_col(key)
        if key
        else pick(cols, KEY_COLS)
        or pick(cols, ("target",))
        or next((c for c in cols if "tag" in c), None)
        or (cols[0] if cols else "tag")
    )
    if rows and key_col not in cols:
        raise ValueError(f"{path.name} has no column {key!r}; its columns: {', '.join(cols)}")
    only = {plant.sheet(s).id for s in sheets} if sheets else None
    sheet_col = pick(cols, COLS["sheet"]) or pick_fuzzy(cols, "sheet", key_col)
    drawn = Drawn(plant, topo, only)
    rows = [
        r
        for r in rows
        if r.get(key_col)
        and (not only or not sheet_col or not r.get(sheet_col) or _sheet_ok(plant, r[sheet_col], only))
    ]
    # a list for some sheets only (its sheet column names a few): drawn items missing from it are looked for
    # on those sheets only; listed items are still found on any sheet
    scope = only
    if not only and sheet_col:
        named = {
            s.id
            for s in plant.sheets
            for r in rows
            if r.get(sheet_col) and _sheet_ok(plant, r[sheet_col], {s.id})
        }
        if named and len(named) < len(plant.sheets):
            scope = named
    res = Result(path, key_col, len(rows))
    res.notes.append(f"columns compared: {f'sheet={sheet_col}' if sheet_col else 'none (tags only)'}")
    if scope and scope != only:
        res.notes.append(
            "the list names sheets "
            + ", ".join(_sheet_label(plant, x) for x in sorted(scope))
            + ": drawn items missing from it are looked for there only"
        )
    keys = [r[key_col] for r in rows]
    dup = [k for k, n in Counter(keys).items() if n > 1]
    if dup and not any(r.get("_section") for r in rows):
        res.duplicates.append("listed more than once: " + ", ".join(sorted(dup)))
    _reconcile(res, plant, topo, drawn, rows, key_col, sheet_col, path.suffix.lower() == ".json", scope)
    return res


def _reconcile(
    res: Result,
    plant: Plant,
    topo: PlantTopology,
    drawn: Drawn,
    rows: list[dict[str, str]],
    key_col: str,
    sheet_col: str | None,
    is_json: bool,
    scope: set[str] | None,
) -> None:
    matched_cats: Counter = Counter()
    matched_classes: Counter = Counter()
    unmatched: list[dict[str, str]] = []
    listed = {r[key_col] for r in rows}
    for r in rows:
        k = r[key_col]
        refs = drawn.items.get(k)
        if not refs:
            unmatched.append(r)
            continue
        res.matched += 1
        matched_cats[_primary(topo, refs)] += 1
        matched_classes[_primary_ref(topo, refs).dexpi_type] += 1
        if sheet_col and r.get(sheet_col) and not _sheet_ok(plant, r[sheet_col], {x.sheet_id for x in refs}):
            res.diffs.append(f"{k}: sheet: list {r[sheet_col]}, drawn on {_where(plant, refs)}")

    total = sum(matched_cats.values()) or 1
    cats = {k for k, n in matched_cats.items() if n >= 0.15 * total and k not in ("connector", "other")}

    def in_scope(refs: list[ItemRef]) -> bool:
        """Drawn items of the kinds the list holds (on the sheets it covers)."""
        if scope and not any(x.sheet_id in scope for x in refs):
            return False
        cat = _primary(topo, refs)
        if cat in cats and cat in ("equipment", "relief", "valve", "instrument"):
            return True
        return _primary_ref(topo, refs).dexpi_type in matched_classes

    candidates = sorted(t for t, refs in drawn.items.items() if t not in listed and in_scope(refs))
    taken: set[str] = set()  # a drawn tag explains one listed near-miss only
    for r in unmatched:
        k = r[key_col]
        sec = f" [{r['_section']}]" if r.get("_section") else ""
        sheet = f" (sheet {r[sheet_col]})" if sheet_col and r.get(sheet_col) else ""
        near = [t for t in candidates if t not in taken and _dl1(k, t)] or [
            t for t in drawn.items if t not in listed and t not in taken and _dl1(k, t)
        ]
        if len(near) == 1:
            taken.add(near[0])
            res.near.append(
                f"{k}{sec}{sheet}: not drawn; the drawing has {near[0]} on "
                f"{_where(plant, drawn.items[near[0]])}, which the list does not have "
                "(listed under another tag?)"
            )
        else:
            res.listed_not_drawn.append(f"{k}{sec}{sheet}" + (f" (near: {', '.join(near)})" if near else ""))
    if is_json:  # a JSON document (cause & effect, design basis) names some items, never all
        return
    drawn_of_cats = [t for t, refs in drawn.items.items() if in_scope(refs)]
    if drawn_of_cats and res.matched < 0.5 * len(drawn_of_cats):
        res.notes.append(
            f"the list holds {res.matched} of the {len(drawn_of_cats)} drawn {'/'.join(sorted(cats))} "
            "items: drawn items missing from it are not listed (pass --sheet to scope)"
        )
        return
    for t in candidates:
        if t not in taken:
            refs = drawn.items[t]
            res.drawn_not_listed.append(
                f"{t} [{_where(plant, refs)}] ({_primary_ref(topo, refs).dexpi_type})"
            )


def format_compare(res: Result) -> str:
    out = [
        f"Compared {res.path.name} ({res.n_rows} rows, key '{res.key_col}') with the drawings: "
        f"{res.matched} matched."
    ]
    sections = (
        ("Listed under another tag (near-miss)", res.near),
        ("In the list, on no drawing", res.listed_not_drawn),
        ("On the drawings, not in the list", res.drawn_not_listed),
        ("Differences between the list and the drawing", res.diffs),
        ("Duplicates", res.duplicates),
    )
    for title, items in sections:
        if items:
            out.append(f"{title} ({len(items)}):")
            out.extend(f"  {x}" for x in items)
    out.extend(f"Note: {n}" for n in res.notes)
    if not any(items for _, items in sections):
        out.append("No differences found in the columns compared.")
    return "\n".join(out)
