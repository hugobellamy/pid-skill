"""Command-line interface (`pid`) for querying DEXPI P&IDs."""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
from collections.abc import Sequence
from pathlib import Path

from pidskill.compare import compare, format_compare, format_document, resolve_document, tag_diff
from pidskill.formatters import (
    MAX_REACH,
    MAX_REACH_FULL,
    format_about,
    format_brief,
    format_info,
    format_list,
    format_read,
    format_text,
    format_trips,
    format_validate,
)
from pidskill.isolation import format_isolation
from pidskill.plant import PlantLookupError, load_plant
from pidskill.relief import format_relief
from pidskill.routes import (
    format_consumers,
    format_downstream,
    format_fail,
    format_line,
    format_path,
    format_sources,
)
from pidskill.topology import PlantTopology
from pidskill.visual import MODES, WORKFLOWS, write_view
from pidskill.window import format_window

MAX_OUTPUT_CHARS = 18_000


def cap_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Cut oversized stdout at a line break so one command never floods context."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut < limit // 2:
        cut = limit
    more = len(text) - cut
    return f"{text[:cut]}\n... truncated ({more:,} more chars); narrow with --sheet, fewer tags, or --full\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pid",
        description="Query P&IDs held as DEXPI files, built on pyDEXPI.",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--full",
        action="store_true",
        help="Do not cut long output at ~18,000 characters.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, **kwargs: object) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], **kwargs)

    p_info = command("info", help="Plant overview: sheets, counts, equipment, relief, fluids, links")
    p_info.add_argument("path", help="DEXPI XML/JSON file, plant.pid.json, or folder of sheets")

    p_list = command("list", help="List items by role (relief, valve, vessel...) or DEXPI class")
    p_list.add_argument("path")
    p_list.add_argument("type", nargs="?", default=None, help="Role or DEXPI class (omit to count roles)")
    p_list.add_argument("--sheet", default=None, help="Limit to one sheet id or drawing number")

    p_about = command(
        "about", help="Items in full: attributes, chambers, lines, neighbours, reach, instruments, notes"
    )
    p_about.add_argument("path")
    p_about.add_argument("refs", nargs="+", help="Tags, ids, SHEET:ids, or search words")
    p_about.add_argument("--brief", action="store_true", help="One line per ref: drawn or not, class, sheet")
    p_about.add_argument(
        "--reach", action="store_true", help=f"List up to {MAX_REACH_FULL} items reached, not {MAX_REACH}"
    )

    p_read = command(
        "read", help="Whole sheet or plant digest in reading order: items, lines, instruments, notes"
    )
    p_read.add_argument("path")
    p_read.add_argument("--sheet", default=None, help="Limit to one sheet id or drawing number")

    p_text = command("text", help="Sheet notes, title block, and labels")
    p_text.add_argument("path")
    p_text.add_argument("--find", nargs="+", default=None, help="Keep text holding every word")
    p_text.add_argument("--near", default=None, help="Keep text tied to or naming this tag or id")
    p_text.add_argument("--sheet", default=None, help="Limit to one sheet id or drawing number")

    p_path = command("path", help="Routes between two items through piping, in order, with valve states")
    p_path.add_argument("path")
    p_path.add_argument("a")
    p_path.add_argument("b")

    p_line = command("line", help="One line across sheets: items in order, ends, branches, valve states")
    p_line.add_argument("path")
    p_line.add_argument("lines", nargs="+", help="Line numbers (or a unique part of one)")

    p_sources = command(
        "sources", help="Items that can send fluid into each ref: first upstream item per route, open or NC"
    )
    p_sources.add_argument("path")
    p_sources.add_argument("refs", nargs="+", help="Tags, ids, or SHEET:ids")
    p_sources.add_argument(
        "--no-through",
        dest="through",
        action="store_false",
        help="Stop at pumps, compressors, fans, exchangers and filters instead of passing through them",
    )

    p_down = command("downstream", help="Where X's discharge goes with valves in their normal positions")
    p_down.add_argument("path")
    p_down.add_argument("refs", nargs="+", help="Tags, ids, or SHEET:ids")
    p_down.add_argument(
        "--any-position",
        action="store_true",
        help="Through valves whatever their position, from all the given items together (a supply's users: "
        "each first equipment reached, and whether a route without a check valve reaches it)",
    )

    p_iso = command("isolate", help="Isolation valves, trapped equipment, relief, and open ends")
    p_iso.add_argument("path")
    p_iso.add_argument("refs", nargs="+", help="Tags, ids, or SHEET:ids to isolate")
    iso_mode = p_iso.add_mutually_exclusive_group()
    iso_mode.add_argument(
        "--close", nargs="+", default=None, help="Check a proposed isolation: these valves closed"
    )
    iso_mode.add_argument(
        "--blinds", action="store_true", help="Positive isolation: the nearest blind per connection"
    )

    p_relief = command(
        "relief", help="Relief devices: what each protects (by chamber), inlet valves, discharge"
    )
    p_relief.add_argument("path")
    p_relief.add_argument("refs", nargs="*", help="Relief devices or the items they protect (omit for all)")

    p_win = command("window", help="Pressure windows: operating < alarm < trip < relief set <= design")
    p_win.add_argument("path")
    p_win.add_argument(
        "--lists",
        nargs="+",
        default=[],
        help="Equipment, instrument and relief lists (CSV/JSON) for the values",
    )

    p_fail = command(
        "fail", help="Loss of instrument air/power: valves to fail positions, closed-in sections, relief"
    )
    p_fail.add_argument("path")

    p_trips = command("trips", help="Switching/safety instruments, actuated valves, and interlocks")
    p_trips.add_argument("path")

    p_cmp = command(
        "compare", help="A plant list (CSV/JSON) against the drawings: tags matched, missing, near-miss"
    )
    p_cmp.add_argument("path")
    p_cmp.add_argument("list", help="Equipment, instrument, valve or relief list: CSV, or JSON")
    p_cmp.add_argument("--sheet", nargs="+", default=None, help="Only these sheets (ids or drawing numbers)")
    p_cmp.add_argument("--key", default=None, help="The tag column, as its heading reads (default: guessed)")

    p_diff = command("diff", help="Two issues of a plant compared by tag: items added, removed, changed")
    p_diff.add_argument("old", help="Older issue: DEXPI file, plant.pid.json, or folder")
    p_diff.add_argument("new", help="Newer issue: DEXPI file, plant.pid.json, or folder")
    p_diff.add_argument("--sheet", nargs="+", default=None, help="Only items drawn on these sheets")
    p_diff.add_argument("--docs", default=None, help="A documents folder: which documents the changes touch")

    p_doc = command(
        "doc", help="A document (JSON/CSV/text): an index when long, else one record per line, ids as tags"
    )
    p_doc.add_argument("path")
    p_doc.add_argument("file", help="The document, or its name in the plant's documents/ folder")
    p_doc.add_argument("--find", nargs="+", default=None, help="Only records containing all these words")

    p_validate = command("validate", help="Check DEXPI rules, load losses, overlay keys, off-page links")
    p_validate.add_argument("path")

    p_view = command(
        "view",
        help="A picture for review: generated schematic or the sheet as drawn, a workflow's items marked "
        "(.svg, interactive .html, or Mermaid .mmd / stdout)",
    )
    p_view.add_argument("path")
    p_view.add_argument("workflow", nargs="?", default="overview", choices=WORKFLOWS)
    p_view.add_argument("refs", nargs="*", help="Items for about/isolate/downstream; A B for path")
    p_view.add_argument(
        "-o", "--output", default=None, help="Output .svg, .html or .mmd (none: Mermaid to stdout)"
    )
    p_view.add_argument(
        "--sheet", default=None, help="One sheet: overview/fail limited to it; the drawing shown"
    )
    p_view.add_argument(
        "--mode",
        choices=MODES,
        default="auto",
        help="schematic (generated), drawing (the sheet's DEXPI diagram), auto (the drawing if any)",
    )

    return parser


def _run(args: argparse.Namespace) -> int:
    try:
        if args.command == "diff":
            old, new = PlantTopology(load_plant(args.old)), PlantTopology(load_plant(args.new))
            print(tag_diff(old, new, args.sheet, Path(args.docs) if args.docs else None))
            return 0
        plant = load_plant(args.path)
        if args.command == "validate":
            text, code = format_validate(plant)
            print(text)
            return code
        topo = PlantTopology(plant)
        if args.command == "info":
            print(format_info(topo))
        elif args.command == "list":
            print(format_list(topo, args.type, sheet_id=args.sheet))
        elif args.command == "about":
            print(
                format_brief(topo, args.refs)
                if args.brief
                else format_about(topo, args.refs, reach=args.reach)
            )
        elif args.command == "read":
            print(format_read(topo, sheet_id=args.sheet))
        elif args.command == "text":
            print(format_text(topo, find=args.find, near=args.near, sheet_id=args.sheet))
        elif args.command == "path":
            print(format_path(topo, args.a, args.b))
        elif args.command == "line":
            print(format_line(topo, args.lines))
        elif args.command == "sources":
            print(format_sources(topo, args.refs, through=args.through))
        elif args.command == "downstream":
            fmt = format_consumers if args.any_position else format_downstream
            print(fmt(topo, args.refs))
        elif args.command == "isolate":
            print(format_isolation(topo, args.refs, close=args.close, positive=args.blinds))
        elif args.command == "relief":
            print(format_relief(topo, args.refs))
        elif args.command == "window":
            print(format_window(topo, args.lists))
        elif args.command == "fail":
            print(format_fail(topo))
        elif args.command == "compare":
            print(format_compare(compare(plant, topo, Path(args.list), sheets=args.sheet, key=args.key)))
        elif args.command == "doc":
            print(format_document(plant, resolve_document(plant, args.file), args.find, args.full))
        elif args.command == "trips":
            print(format_trips(topo))
        elif args.command == "view":
            print(write_view(topo, args.workflow, args.refs, args.output, sheet=args.sheet, mode=args.mode))
        return 0
    except (FileNotFoundError, ValueError, KeyError, PlantLookupError) as exc:
        msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        print(f"error: {msg}", file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = _run(args)
    out = buf.getvalue()
    # Mermaid from `view` is never cut: half a diagram is invalid syntax
    sys.stdout.write(out if args.full or args.command == "view" else cap_output(out))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
