# Plant Folder Format

`pidskill` uses a two-level layout built on standard DEXPI files. Standard DEXPI is always the source of truth — files are never modified to add custom IDs or extensions.

## Level 1: Standard DEXPI only

A single DEXPI 2.0/2.0.1 XML, Proteus XML, or DEXPI JSON file, or a folder of one DEXPI file per sheet:

```text
plant/
  sheet1.xml
  sheet2.xml
```

Everything standard DEXPI 2.0.1 supports lives in the DEXPI files:
- Equipment, nozzles, chambers, piping networks/segments/pipes, valves, relief devices, instruments, loops, actuating systems (`failAction`)
- Title-block metadata (`MetaData`: `projectName`, `drawingNumber`, `drawingName`, `revisionNumber`, `sheetNumber`, `totalNumberOfSheets`)
- Off-page connector references (`PipeOffPageConnectorReferenceByNumber`)
- Plant areas (`PlantArea` linked via `plantArea`) and sheet notes (`PlantModel.notes` + `referencedNotes`)
- Graphical `<Diagram>` geometry (rendered by `pyDEXPI` `DrawDiagram` and annotated by `pid view --mode drawing`)

Without an overlay, sheets in a folder are ordered by `MetaData.sheetNumber` (falling back to natural filename order) and stitched automatically across matching `(ReferencedDrawingNumber, ReferencedConnectorNumber)` pairs.

## Level 2: Optional `plant.pid.json` overlay

An optional `plant.pid.json` alongside the DEXPI sheets holds only engineering facts that DEXPI 2.0.1 has no fields for:

```text
plant/
  sheet1.xml
  sheet2.xml
  plant.pid.json
```

| Key | Purpose |
|---|---|
| `format` | `"pid-overlay@1"` |
| `name` | Optional plant display name (falls back to `MetaData.projectName`) |
| `sheets` | Optional multi-file manifest (`[{"id": "S1", "dexpi": "sheet1.xml"}, ...]`) |
| `interpage_links` | Optional fallback off-page links when DEXPI connector references are missing or broken |
| `piping_specs` | Piping class lookup table (`material`, `rating`, `design_pressure`, `design_temperature`) |
| `overrides` | Per-item engineering facts keyed by `SHEET:ID` or tag: `normal_position` (`open`/`closed`/`throttled`), `locked_state` (`locked_open`/`locked_closed`/`car_seal_open`/`car_seal_closed`), `operating_pressure`, `setpoint`, `trip`, `ipl`, `contents`, `hazards`, `notes` |
| `interlocks` | Cause-and-effect interlocks (`triggers`, `actions`, `voting`, `reset`, `sil`, `active_in_hand`) |
| `modes` | Operating modes with required valve positions |
| `relations` | Associations DEXPI 2.0.1 lacks (`measures`, `heats`, `cools`, `located_in`, `feeds`) |
| `documents` | Companion plant documents (`path`, `kind`, `title`) |

Every key referenced in `plant.pid.json` is validated against the loaded DEXPI sheets by `pid validate`. See [tests/fixtures/demo_plant/](../tests/fixtures/demo_plant/plant.pid.json) for a complete two-sheet example.
