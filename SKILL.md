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
| a whole sheet (or plant) in reading order: items, lines by line number, instruments, notes, off-page links | `pid read PATH [--sheet S]` |
| sheet notes, title block, and labels; `--find` keeps text with every word, `--near` text tied to or naming an item | `pid text PATH [--find W...] [--near X] [--sheet S]` |
| routes from A to B through piping (not through other equipment), tagged items in flow order with valve states (NO/NC, LO/LC/CSO/CSC, FC/FO/FL), flow direction, lines and sheets | `pid path PATH A B` |
| one line across sheets: in-line items in order with valve states, its ends and off-page continuations, other lines joining it, normally closed and locked valves | `pid line PATH LINE...` |
| HAZOP causes: every item that can send fluid into each ref (first upstream item on each route, through pumps, exchangers on the same side and filters; never against drawn flow or into another item's inlet), open routes before routes only through NC valves, each with its own line's service code; `--no-through` stops at machines | `pid sources PATH REF... [--no-through]` |
| where an item's discharge goes with valves in normal positions: first equipment reached, lines on the way, normally closed valves that stop it; branches back to another machine's discharge (against its check valve) left out | `pid downstream PATH REF...` |
| a supply's users (backflow review): from all the given supplies together, through valves whatever their position in the drawn flow direction, the first equipment on each route and whether some route reaches it with no check valve | `pid downstream PATH REF... --any-position` |
| isolate X: nearest block valve per route (check/control valves passed), what lies beyond it (drain, vent, capped, process), trapped equipment, relief, open ends; `--close` checks a permit's plan for leak paths; `--blinds` the nearest blind per connection | `pid isolate PATH X... [--close V... \| --blinds]` |
| relief: each device's set pressure, what it protects (nearest first, by chamber: jacket/annulus nozzles named), inlet-path valves not secured open, discharge; thermal reliefs (TSV/TRV) protect only their piping; given an item, devices reaching it only through a control, check or NC/LC/CSC valve are listed `Apart` as context | `pid relief PATH [DEVICE or ITEM...]` |
| pressure window per item a relief device protects: operating < high alarm < high-high trip < relief set <= design, flagged out of order; process chamber only (annulus/jacket devices, thermal reliefs and devices behind control, check or NC valves listed as context); `--lists` adds operating/design, set points and listed set pressures (a blank cell keeps the drawn one) | `pid window PATH [--lists FILE...]` |
| loss of instrument air / power: every actuated valve to its fail position (FC/FO; FL stays), then each section a valve closing on failure bounds, with its pressure and heat sources and relief; sections blocked in with no relief first | `pid fail PATH` |
| trips: switching/safety instruments, actuated valves with fail actions, `plant.pid.json` interlocks | `pid trips PATH` |
| a plant list (CSV, or JSON such as a cause & effect chart) against the drawings: tags matched, listed but not drawn, drawn but not listed (of the kinds the list holds), near-miss tags (one character off), sheet mismatches; `.xlsx` must be saved as CSV | `pid compare PATH LIST [--sheet S...] [--key COL]` |
| two issues of a plant compared by tag (wherever drawn): items added, removed, changed (kind, valve position, set/design pressure, lines), line numbers gone or new; `--docs` names the documents that mention each removed or changed tag, and for an added item the lists holding most items of its kind | `pid diff OLD NEW [--sheet S...] [--docs DIR]` |
| a document (JSON/CSV/text, or its name in the plant's `documents/`): an index when over 4 KB, else one record per line with DEXPI object ids shown as tags; `--find` keeps records with every word, `--full` prints all records | `pid doc PATH FILE [--find W...] [--full]` |
| **visual for human review** (not for you to read): interactive `.html`, `.svg`, or Mermaid `.mmd` (stdout when no `-o`; never cut); schematic, or the sheet's DEXPI drawing annotated | `pid view PATH [overview\|about\|isolate\|path\|downstream\|fail] [X ...] [-o OUT.html] [--sheet S] [--mode auto\|schematic\|drawing]` |
| check the files: pyDEXPI rules, data dropped on load, `plant.pid.json` schema and keys, unmatched off-page connectors; exit 1 on errors | `pid validate PATH` |

Output over ~18,000 characters is cut with a note: narrow with `--sheet`, fewer tags, or `--full`.

## Layers

`pid info` prints `Layers:`: **1 DEXPI** (always present) and **2 plant.pid.json** (optional overlay). Answer from what is present; if a question needs overlay data the plant lacks, say so instead of guessing.
