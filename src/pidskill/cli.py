"""Command-line interface (`pid`) for querying DEXPI P&IDs."""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
from collections.abc import Sequence

from pidskill.formatters import format_info, format_list
from pidskill.plant import PlantLookupError, load_plant
from pidskill.topology import PlantTopology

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

    return parser


def _run(args: argparse.Namespace) -> int:
    try:
        topo = PlantTopology(load_plant(args.path))
        if args.command == "info":
            print(format_info(topo))
        elif args.command == "list":
            print(format_list(topo, args.type, sheet_id=args.sheet))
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
    sys.stdout.write(out if args.full else cap_output(out))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
