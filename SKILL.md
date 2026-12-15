---
name: pid
description: Use FIRST for any question about a plant whose P&IDs are held as DEXPI files (XML/JSON, optionally with plant.pid.json), before reading raw XML or PDFs.
---

# P&IDs (DEXPI)

A plant is one or more standard DEXPI files (DEXPI 2.0/2.0.1 XML, Proteus XML, or DEXPI JSON), optionally with a `plant.pid.json` overlay for facts DEXPI 2.0.1 does not represent (valve normal/locked positions, piping specs, operating pressures, interlocks).

**Do not read raw DEXPI XML or write ad-hoc XML parsers.** Query the plant through `uv run pid ...` (or `pid` when installed).

| the job | run |
|---|---|
| plant overview: sheets, counts, equipment, relief, fluids, off-page links, areas | `pid info PATH` |
| items by role (`relief`, `valve`, `isolation_valve`, `control_valve`, `on_off_valve`, `check_valve`, `vessel`, `exchanger`, `mover`, `instrument`, `off_page`, `spec_break`) or DEXPI class | `pid list PATH [TYPE] [--sheet S]` |
| one or more items in full (attributes, chambers, lines per nozzle, next tagged items up/downstream, equipment reached, instruments, interlocks, notes, off-page continuation); words that are not a tag are searched; `--brief` says only whether each is drawn | `pid about PATH REF... [--brief] [--reach]` |

Output over ~18,000 characters is cut with a note: narrow with `--sheet`, fewer tags, or `--full`.

## Layers

`pid info` prints `Layers:`: **1 DEXPI** (always present) and **2 plant.pid.json** (optional overlay). Answer from what is present; if a question needs overlay data the plant lacks, say so instead of guessing.
