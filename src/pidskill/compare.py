"""Plant lists (`pid compare`): a CSV or JSON list's tags reconciled with the drawn plant; two issues of a
plant diffed by tag (`pid diff`); a document read with the plant's tags (`pid doc`)."""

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

from pidskill.formatters import documents_dir
from pidskill.plant import ItemRef, Plant
from pidskill.states import valve_state
from pidskill.topology import PlantTopology
from pidskill.values import clean_value, design_pressures, fmt_quantity, object_tag

KEY_COLS = ("tag", "line_number", "line_no", "line", "item", "item_tag", "tag_number", "number", "id")
COLS: dict[str, tuple[str, ...]] = {
    "sheet": ("sheet", "sheet_no", "sheet_number", "drawing", "drawing_number", "pid", "dwg"),
}
_FUZZY: dict[str, tuple[tuple[str, ...], ...]] = {"sheet": (("sheet",), ("drawing",), ("dwg",))}
LINE_RE = re.compile(r"^[A-Z0-9]{1,6}-[0-9/. ]+(\"|in|mm)?-[A-Z0-9]+-[A-Z0-9]+", re.I)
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


# --- revisions (`pid diff`) ---------------------------------------------------------------------------------


def _line_no(num: str) -> str:
    """A line number without the size/spec words some drawings append after a space."""
    return num.split(" ")[0] if " " in num and LINE_RE.match(num) else num


def _line_numbers(topo: PlantTopology, sheets: set[str] | None) -> set[str]:
    return {
        _line_no(e.line_number)
        for e in topo.pipe_edges
        if e.line_number and not e.off_page and not (sheets and e.sheet_id not in sheets)
    }


def _item_facts(topo: PlantTopology, refs: list[ItemRef]) -> dict[str, str]:
    """What a revision can change about one tagged item: its class, valve state, pressures and lines."""
    ref = _primary_ref(topo, refs)
    facts = {"kind": ref.dexpi_type}
    st = valve_state(topo, ref)
    if st:
        facts["position"] = st
    sp = clean_value(getattr(ref.obj, "setPressureHigh", None))
    if sp is not None:
        facts["set pressure"] = fmt_quantity(sp) or ""
    dps = design_pressures(ref.obj)
    if dps:
        facts["design pressure"] = "/".join(f"{p:g}" for p in dps) + " barg"
    lines = sorted(
        {_line_no(e.line_number) for r in refs for e in topo.adj.get(r.qualified_key, ()) if e.line_number}
    )
    if lines:
        facts["lines"] = ", ".join(lines)
    return facts


_DIFF_FACTS = ("kind", "position", "set pressure", "design pressure", "lines")


def tag_diff(
    old: PlantTopology, new: PlantTopology, sheets: list[str] | None = None, docs: Path | None = None
) -> str:
    """Two issues of a plant compared item by item (by printed tag, wherever it is drawn); with `sheets`, only
    items drawn on those sheets (ids or drawing numbers) in either issue; with `docs`, documents to revise."""
    sa = {old.plant.sheet(x).id for x in sheets} if sheets else None
    sb = {new.plant.sheet(x).id for x in sheets} if sheets else None
    a, b = Drawn(old.plant, old, sa), Drawn(new.plant, new, sb)
    skip = ("connector", "other")
    ta = {t for t, r in a.items.items() if _primary(old, r) not in skip}
    tb = {t for t, r in b.items.items() if _primary(new, r) not in skip}
    la, lb = _line_numbers(old, sa), _line_numbers(new, sb)
    out = [
        f"Compared {len(ta)} tagged items and {len(la)} lines (old) with {len(tb)} and {len(lb)} (new), by "
        "tag over the whole plant (an item drawn on another sheet is not a change):"
    ]
    removed, added = sorted(ta - tb), sorted(tb - ta)

    def lab(d: Drawn, topo: PlantTopology, t: str) -> str:
        refs = d.items[t]
        return (
            f"{t} ({_primary_ref(topo, refs).dexpi_type}) [{', '.join(sorted({r.sheet_id for r in refs}))}]"
        )

    changed: dict[str, str] = {}
    for t in sorted(ta & tb):
        fa, fb = _item_facts(old, a.items[t]), _item_facts(new, b.items[t])
        diffs = [f"{k}: {fa.get(k, '-')} -> {fb.get(k, '-')}" for k in _DIFF_FACTS if fa.get(k) != fb.get(k)]
        if diffs:
            changed[t] = "; ".join(diffs)
    every = sorted({*removed, *added, *changed})
    counts = (
        f" ({len(added)} added, {len(removed)} removed, {len(changed)} changed in kind, position, pressure "
    )
    out.append(
        f"Items added, removed or changed ({len(every)}): {', '.join(every) or 'none'}"
        + (counts + "or lines)" if every else "")
    )
    out.append(
        f"Removed (in old only) ({len(removed)}): " + ("; ".join(lab(a, old, t) for t in removed) or "none")
    )
    out.append(f"Added (in new only) ({len(added)}): " + ("; ".join(lab(b, new, t) for t in added) or "none"))
    out.append(f"Changed, in both issues ({len(changed)}):")
    out += [f"  {t}: {d}" for t, d in changed.items()] or ["  none"]
    gone, new_lines = sorted(la - lb), sorted(lb - la)
    if gone or new_lines:
        out.append(
            f"Line numbers only in old: {', '.join(gone) or 'none'}; "
            f"only in new: {', '.join(new_lines) or 'none'}"
        )
    out.append(
        "'lines' changes mean the item is now connected to other line numbers (moved, or its line changed)."
    )
    if docs:
        out += document_impact(new, b, docs, removed + list(changed), added)
    return "\n".join(out)


def _names(text: str, tag: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9-]){re.escape(tag)}(?![A-Za-z0-9])", text) is not None


def document_impact(
    topo: PlantTopology, drawn: Drawn, docs: Path, named: list[str], added: list[str]
) -> list[str]:
    """Documents in `docs` (recursively) to revise: those naming a removed or changed tag, and for an added
    item, the documents that list most other drawn items of its kind (its DEXPI class)."""
    if not docs.is_dir():
        raise FileNotFoundError(f"No documents folder {docs}")
    files = sorted(p for p in docs.rglob("*") if p.is_file() and p.suffix.lower() in _DOC_EXTS)
    texts = {str(p.relative_to(docs)): p.read_text(encoding="utf-8", errors="replace") for p in files}
    out = [f"Documents to revise (under {docs}):"]
    for t in named:
        hits = [d for d, tx in texts.items() if _names(tx, t)]
        out.append(f"  {t} (removed or changed) is named in: {', '.join(hits) or 'no document'}")
    for t in added:
        kind = _primary_ref(topo, drawn.items[t]).dexpi_type
        same_kind = [x for x, r in drawn.items.items() if x != t and _primary_ref(topo, r).dexpi_type == kind]
        letters = t.split("-")[0]
        same_letters = [x for x in same_kind if x.split("-")[0] == letters]
        siblings = (same_letters if len(same_letters) >= 3 else same_kind)[:30]
        if not siblings:
            out.append(f"  {t} (added, {kind}): no other item of its kind to find its lists by")
            continue
        share = {d: sum(_names(tx, x) for x in siblings) / len(siblings) for d, tx in texts.items()}
        lists = [f"{d} ({v:.0%})" for d, v in sorted(share.items(), key=lambda kv: -kv[1]) if v >= 0.5]
        out.append(
            f"  {t} (added, {kind}): documents that list items of this kind (share of the other "
            f"{len(siblings)}): {', '.join(lists) or 'none above 50%'}"
        )
    return out


# --- reading a document with the plant's names (`pid doc`) -------------------------------------------------

# a document longer than this prints as an index unless --find or --full is given
DOC_INDEX_BYTES = 4096
_DOC_EXTS = (".csv", ".json", ".md", ".txt")
_ID_RE = re.compile(r"\b(?:S\d+:)?[A-Za-z_][\w.-]*\b")


def resolve_document(plant: Plant, file: str) -> Path:
    """`file` as given, else by that name (or path) under the plant's `documents/` folder."""
    p = Path(file)
    if p.is_file():
        return p
    d = documents_dir(plant)
    if d is not None:
        for q in (d / file, *sorted(d.rglob(p.name))):
            if q.is_file():
                return q
    raise FileNotFoundError(f"No document {file}" + (f" (looked in {d} too)" if d else ""))


def _flat_record(o: Any, prefix: str = "") -> list[str]:
    if isinstance(o, dict):
        if "value" in o and set(o) <= {"value", "unit"}:
            return [f"{prefix}={_flat(o)}" if prefix else _flat(o)]
        return [x for k, v in o.items() for x in _flat_record(v, f"{prefix}.{k}" if prefix else str(k))]
    if isinstance(o, list):
        if all(not isinstance(x, (dict, list)) for x in o):
            return [f"{prefix}=[{', '.join(str(x) for x in o)}]"]
        return [y for i, x in enumerate(o) for y in _flat_record(x, f"{prefix}[{i}]")]
    return [f"{prefix}={o}"] if o not in (None, "") else []


def document_lines(path: Path) -> list[str]:
    """One line per record: each object in a JSON list (with its list's key), each CSV row, each text line."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() != ".json":
        return [ln for ln in text.splitlines() if ln.strip()]
    lines: list[str] = []

    def walk(o: Any, where: str) -> None:
        if isinstance(o, list) and o and all(isinstance(x, dict) for x in o):
            lines.extend(f"[{where}] " + "; ".join(_flat_record(x)) for x in o)
        elif isinstance(o, dict):
            scalars = {k: v for k, v in o.items() if not isinstance(v, (dict, list))}
            if scalars:
                lines.append(f"[{where or '-'}] " + "; ".join(f"{k}={v}" for k, v in scalars.items()))
            for k, v in o.items():
                if isinstance(v, (dict, list)):
                    walk(v, f"{where}.{k}" if where else k)
        elif isinstance(o, list):
            for i, x in enumerate(o):
                walk(x, f"{where}[{i}]")

    walk(json.loads(text), "")
    return lines


def _cap_text(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3] + "..."


def _shape(v: Any) -> str:
    if isinstance(v, list):
        keys = list(dict.fromkeys(k for x in v[:20] if isinstance(x, dict) for k in x))
        more = ", ..." if len(keys) > 8 else ""
        return f"{len(v)} items" + (f" ({', '.join(keys[:8])}{more})" if keys else "")
    if isinstance(v, dict):
        return f"{len(v)} keys"
    return _cap_text(str(v), 60)


def _doc_index(path: Path) -> list[str]:
    """The shape of a long document: JSON sections with their item counts and fields, a CSV's columns, row
    count and first rows, a text's headings."""
    text = path.read_text(encoding="utf-8", errors="replace")
    suffix = path.suffix.lower()
    out: list[str] = []
    if suffix == ".json":
        data = json.loads(text)
        if not isinstance(data, dict):
            return [f"  (top level) {_shape(data)}"]
        for k, v in data.items():
            out.append(f"  {k}: {_shape(v)}")
            if isinstance(v, dict):  # one level down: the sections of a section
                sub = list(v.items())
                out += [f"    {k}.{k2}: {_shape(v2)}" for k2, v2 in sub[:12]]
                if len(sub) > 12:
                    out.append(f"    ... {len(sub) - 12} more keys")
    elif suffix == ".csv":
        rows = list(csv.reader(text.splitlines()))
        if rows:
            out.append(f"  columns: {', '.join(rows[0])}")
            out.append(f"  rows: {len(rows) - 1}; first {min(5, len(rows) - 1)}:")
            out += [f"    {_cap_text(','.join(r), 160)}" for r in rows[1:6]]
    else:
        lines = text.splitlines()
        heads = [ln.strip() for ln in lines if ln.lstrip().startswith("#")]
        out.append(f"  {len(lines)} lines" + ("; headings:" if heads else "; first lines:"))
        out += [f"    {_cap_text(h, 120)}" for h in (heads[:40] or [ln for ln in lines if ln.strip()][:10])]
    return out


def format_document(plant: Plant, path: Path, find: list[str] | None = None, full: bool = False) -> str:
    """A long document as an index; else (or with `find`/`full`) one record per line, DEXPI object ids
    (`V101`, `S1:V101`) replaced by the tags they carry; `find` keeps records holding every word."""
    size = path.stat().st_size
    if not find and not full and size > DOC_INDEX_BYTES:
        return "\n".join(
            [
                f"{path.name}: {round(size / 1024)} KB, {len(document_lines(path))} records; "
                "index (not the records):",
                *_doc_index(path),
                "Use --find WORD [WORD ...] to search records, or --full to print all.",
            ]
        )

    def tag_for(m: re.Match) -> str:
        refs = plant._by_id.get(m.group(0).split(":", 1)[-1])
        return (object_tag(refs[0].obj) or m.group(0)) if refs else m.group(0)

    out = [_ID_RE.sub(tag_for, ln) for ln in document_lines(path)]
    if find:
        out = [ln for ln in out if all(w.lower() in ln.lower() for w in find)]
    head = f"{path.name}: {len(out)} records" + (f" containing {' '.join(find)}" if find else "")
    return "\n".join([head + " (object ids replaced by tags)", *out])
