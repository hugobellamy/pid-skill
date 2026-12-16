---
name: pid
description: Use FIRST for any question about a plant whose P&IDs are held as DEXPI files (XML/JSON, optionally with plant.pid.json), before reading raw XML or PDFs.
---

# P&IDs (DEXPI)

A plant is one or more standard DEXPI files (DEXPI 2.0/2.0.1 XML, Proteus XML, or DEXPI JSON), optionally paired with a `plant.pid.json` overlay for facts DEXPI 2.0.1 does not represent (valve normal/locked positions, piping specs, operating pressures, interlocks). Format: `docs/FORMAT.md`.

**Do not read raw DEXPI XML or write ad-hoc XML parsers.** Query the plant through the `pid` script in this skill's folder (`.claude/skills/pid/pid`; in a repo checkout: `uv run pid`).

## Start here

- **Small lookup** (one or two named items): run one `pid about PATH X Y` and answer.
- **Plant-wide work**: run `pid info PATH` once (sheets, equipment, relief, links, document sizes), then run the single job command below with every tag it needs.
- **Documents** (`documents/`): large JSON/CSV files (design basis, cause & effect) can be 50–100 KB — query them with `pid doc PATH FILE --find WORD` instead of dumping whole files.
- **Absence needs a look**: what `pid` prints is drawn. Before claiming a specific item is missing or has no valve/vent/relief, check that spot on the source PDF if present (no need to re-verify complete `isolate` or `compare` output with `read --sheet` loops).

| the job | run |
|---|---|
| plant overview: sheets, counts, equipment, relief, fluids, off-page links, areas, document sizes | `pid info PATH` |
| items by role (`relief`, `valve`, `isolation_valve`, `control_valve` modulating, `on_off_valve` actuated on/off, `check_valve`, `vessel`, `exchanger`, `mover`, `instrument`, `off_page`, `spec_break`) or DEXPI class | `pid list PATH [TYPE] [--sheet S]` |
| one or more items in full (attributes, chambers, lines per nozzle, next tagged items up/downstream, reached equipment, instruments, interlocks, notes, off-page continuation); `--brief` one line per tag; `--reach` more hits | `pid about PATH REF... [--brief] [--reach]` |
| whole sheet (or plant) digest in reading order: items, lines, instruments, notes, off-page links | `pid read PATH [--sheet S]` |
| sheet notes, title block, and labels (`--find` words, `--near` item, `--sheet` sheet) | `pid text PATH [--find W...] [--near X] [--sheet S]` |
| shortest piping routes A → B (not through other equipment) with valve states and flow direction | `pid path PATH A B` |
| one line across sheets: in-line items in order, ends/continuations, joining lines, NC/locked valves | `pid line PATH LINE...` |
| HAZOP upstream sources: items that can feed X (open routes before NC-valve routes; `--no-through` stops at machines) | `pid sources PATH REF... [--no-through]` |
| where X's discharge goes under normal valve positions (lines, first equipment, NC valves stopping it) | `pid downstream PATH REF...` |
| supply users (backflow review): first equipment reached from supply through any valve position, flagging routes with no check valve | `pid downstream PATH REF... --any-position` |
| isolate X: nearest block valves (check/control passed), branch kinds, trapped equipment, relief, open ends; `--close` permit review; `--blinds` positive isolation | `pid isolate PATH X... [--close V... \| --blinds]` |
| relief coverage by chamber (annulus/jacket separated), inlet isolation valves, thermal reliefs, indirect devices `Apart` | `pid relief PATH [DEVICE or ITEM...]` |
| pressure window per protected item: operating < alarm < trip < relief set <= design (process chamber; out-of-order flagged) | `pid window PATH [--lists FILE...]` |
| loss of instrument air/power: actuated valves to fail positions (FC/FO/FL), bounded sections, sources, relief | `pid fail PATH` |
| trips: switching/safety instruments, actuated valves with fail actions, interlocks | `pid trips PATH` |
| reconcile a CSV/JSON list against the drawings: matched, listed-not-drawn, drawn-not-listed, 1-char near-misses, sheet mismatches | `pid compare PATH LIST [--sheet S...] [--key COL]` |
| semantic revision diff between two issues by tag (`--docs` lists affected documents) | `pid diff OLD NEW [--sheet S...] [--docs DIR]` |
| index (>4 KB) or search a JSON/CSV/text document with DEXPI object IDs resolved to tags | `pid doc PATH FILE [--find W...] [--full]` |
| **visual for human review** (not for you to read): interactive `.html`, `.svg`, or Mermaid `.mmd`/stdout (schematic or annotated DEXPI drawing) | `pid view PATH [overview\|about\|isolate\|path\|downstream\|fail] [X...] [-o OUT.html] [--sheet S] [--mode auto\|schematic\|drawing]` |
| validate pyDEXPI rules, load losses, `plant.pid.json` schema/keys, and unmatched off-page connectors | `pid validate PATH` |

Output over ~18,000 characters is cut with a note: narrow with `--sheet`, fewer tags, or `--full` (`pid view` Mermaid is never cut).

## Layers & rules

- **Layers:** `pid info` prints **1 DEXPI** (always) and optionally **2 plant.pid.json**. If a question needs overlay data the plant lacks (e.g., valve normal positions with no overlay), say so instead of guessing.
- **Exact scope:** answer only what was asked (the sheet named, the line itself not its branches, direct relief devices). Lines `pid` prints under `'also'`, `'apart'`, `'not isolation'`, `'other chamber'`, `'another line number'`, or `'not followed'` are context, not answer items.
- **Bare tags** in set answers (`HV-101, NRV-102`), not `HV-101 (gate valve, NC)`.
- **One call, many tags:** pass all tags to one `pid about PATH T1 T2 T3` instead of looping in the shell.
- **Ambiguous tags:** qualify as `S1:TAG` or `PID-001:TAG` when `pid` reports multiple matches.
- **Flow:** `--` means flow direction is not drawn; only state flow direction when `->` or `<-` is shown.
