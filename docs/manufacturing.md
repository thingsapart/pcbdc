# Manufacturing files: `pcbdc export`

Once KiCad has checked a routed board, `pcbdc export` produces Gerber and drill files, a bill of materials
(BOM) and a component placement file (CPL). A manifest records the inputs, board state and exported files.
The same command accepts panels built with `pcbdc panel`.

The implementation spans `pcbdc.export`, `pcbdc.panel`, `pcbdc.orient` and `pcbdc.marks`.

```sh
pcbdc export runs/r1/main/seed-2 --output out/main-s2               # the seed's final board and its check
pcbdc export runs/r1/main/seed-2 --output out/quote --quote-only    # a quote package, even if the check fails
pcbdc export board.kicad_pcb --output out/pcb --fabrication-only    # Gerber and drill files only
pcbdc panel keys -o out/keys-panel && pcbdc export out/keys-panel -o out/keys-package
```

Export only needs `kicad-cli`. pcbdc finds it on `PATH`, in the standard KiCad installation directories
or through `PCBDC_KICAD_CLI`. The routing engine is optional for this step.

## Before export: the hand-off pack

`pcbdc handoff SEED_DIR [-o DIRECTORY] [--no-renders]` (`pcbdc.handoff`) writes what a reviewer needs into one new
directory:

- `board/`: the saved board, its `.kicad_pro`, its design rules when it has a `.kicad_dru`, and the stored check. No 3D
  models or footprint libraries: the board carries its footprints and `renders/` shows the parts;
- `firmware/`: `pin-map.csv` and `.json`, for a board that assigns processor pins;
- `requirements.md`: every verdict, worst first;
- `critical-nets.md`: each `net_class` as measured;
- `renders/`: kicad-cli SVGs of each copper layer and silkscreen, back layers mirrored, and 3D PNGs from the top,
  the bottom and at an angle;
- `parts/`: the selection database and the part-card receipt as they stand;
- `manifest.json`: the hash of every file and the pcbdc, machine and KiCad identities;
- `README.md`: the hand-off check.

The pack is **complete** when every one of these holds:

- the board and its project file are there;
- the stored check is of exactly this board and passes the export gate (complete routing, no blocking requirement);
- every render was made;
- the part cards have a current receipt with no failing card;
- no critical or unaccepted major fault is declared (`Board.risk`), and assigned processor pins have their pin map;
- a clean copy of the pack verifies (below).

Unverified card lines, critical nets that do not pass (Soft) and a missing selection database are notes. Every
pack is written; the exit status is 1 when it is incomplete. Complete means a reviewer has everything. It is not a
manufacturing release.

`pcbdc handoff --verify DIRECTORY` judges any directory with a saved board as the next person finds it: a pack, an
example, a release put together by hand. It copies the directory to an empty place and there checks that each board has
its `.kicad_pro`, that no link leaves the directory, that every file is
as the manifest records it and every file the Markdown pages link to is there, and the pin map where one is named, and
runs KiCad's DRC again: no opens, and no more errors than the overlaps the stored check declares. It writes nothing into
the directory. Without `kicad-cli` it reports the DRC as not run and exits 1.

## Options

| Option | Meaning |
|---|---|
| `SOURCE` | a seed directory of a run, its `final/` directory, a checked `.kicad_pcb`, or a panel directory built by `pcbdc panel` |
| `-o`, `--output DIR` | the package directory; it must be absent or empty |
| `--quote-only` | write the package even if the gate refuses it, marked as a quote package |
| `--add-source-assignments` | import missing assignments from the board source into the selection database (see below) |
| `--assembly NAME` | the assembly variant of a board with population variants; for a panel, one variant for all boards or `board=variant,...` |
| `--fabrication-only` | Gerber and drill files only; no selection database is needed |
| `--selections PATH` | the selection database (default: `[project] selections` of `pcbdc.toml`) |
| `--orientations PATH` | the house orientation records (default: `orientations.json` beside the selection database) |
| `--house NAME` | the board house conventions (default and only entry: `jlcpcb`) |
| `--json` | print the whole manifest as JSON instead of the summary lines |

The summary explains the package state and lists any reasons for restricting it to a quote. It also gives
counts for BOM lines, placements, manual and excluded parts, and imported assignments, and identifies
components without supplier part numbers.

## Package contents

```
OUT/
  fabrication/  gerbers.zip         Gerber files of every copper and technical layer, and the drill files
                drill-report.txt    kicad-cli's drill report
  assembly/     bom.csv             one line per distinct part placed by the house, in its columns
                cpl.csv             one row per placed part: position, side, rotation
                selected-parts.csv  every component: its chosen part, category and the three classes below
                selected-parts.json the exact selection rows of this board (assignments and parts)
  manifest.json                     what was exported, from what, in which state
  QUOTE-ONLY.txt                    only in a quote-only package: the reasons
  ORDER-INSTRUCTIONS.txt            only when the design relies on them: what the order form must ask for (filled and
                                    capped vias in pads); also `order_instructions` in the manifest
```

The package is written into a temporary directory beside the output and renamed into place at the end, so a failed
export leaves nothing behind.

## Input board

The input is a seed directory of a run (`<run>/<board>/seed-<n>`), its `final/` directory or a `.kicad_pcb` path.
The files that the run wrote with the board must lie next to it ([formats.md](formats.md), "The KiCad export and
check"): `<stem>.check.json`, the stored KiCad check, and `<stem>.request.json`, which names the bundle the board
was exported from. The bundle's `design.json` must still exist and match the hash in the request. Components, their
values, footprints and sourcing are read from the design, never from the board's text.

## Gate and package states

The export is refused unless the stored check

1. belongs to exactly this file, that is, its `board_sha256` equals the file's SHA-256 (a board edited after the
   check fails here);
2. found the board complete, with `status` `checked-routing-complete` (no missing connection and no DRC error);
3. holds requirement verdicts and has no blocking requirement, so `blocking_requirements` is present and empty
   (every Hard requirement passed).

The manifest's `state` is one of two values:

| State | Meaning |
|---|---|
| `checked` | the pcbdc and KiCad checks of this exact file passed |
| `quote-only` | for a price quote only. It is written only with `--quote-only`; `reasons` lists the failed gate rows, the parts placed without a decided house orientation, or "asked for a quote-only export", and `QUOTE-ONLY.txt` repeats them. |

Both states set `manufacturing_release` to `false`. Before ordering, review undeclared requirements, part
suitability, assembler orientation and mechanics; these are outside the connectivity and declared-requirement checks.

`pcbdc export` exits with 0 only when the package was written in the requested state: `checked` without
`--quote-only` and `quote-only` with it.

## Selection database

The BOM and CPL come from the project's `selections.json` (`[project] selections` of `pcbdc.toml`, or
`--selections PATH`), which is read with `pcbdc.project.assignment`. It holds a catalogue of purchasable parts and,
per board and reference, which part was chosen:

```json
{"schema_version": 2,
 "parts": {"part-1a2b3c4d5e6f": {"manufacturer": "...", "mpn": "...", "footprint": "Resistor_SMD:R_0402_1005Metric",
                                 "lcsc": "C25744", "selection_status": "user_confirmed_jlc_match",
                                 "jlc_match_status": "catalogue_identity_checked",
                                 "qualification_status": "unqualified", "rotation_offset_deg": null,
                                 "selection_note": "..."}},
 "assignments": {"main": {"R1": {"board": "main", "part": "part-1a2b3c4d5e6f", "source_value": "10k",
                                 "source_footprint": "Resistor_SMD:R_0402_1005Metric",
                                 "source_procurement": {"...": "what sourcing() declared when the choice was made"}}}}}
```

A missing database stops the export with the empty skeleton to create. Export validates the database as follows:

- **Existing choices are preserved.** Export does not initialise the database or replace saved choices.
- **Every component needs an assignment.** A missing one stops the export with the references.
- **Stale choices stop the export.** An assignment records the value, footprint and sourcing that the board source
  had when the choice was made. If any of them changed, the choice is stale and the export names the references.
  A catalogue part whose footprint differs from the board's stops it in the same way.
- **The three classes stay apart.** They are copied as the database states them into `selected-parts.csv`
  (columns `Selection`, `Matching`, `Qualification`) and counted in the manifest. `selection_status` records how
  the part was chosen (`source_declared`: the board source names it; `user_confirmed_jlc_match`: a person matched
  it with the house's catalogue), `jlc_match_status` whether its catalogue identity was checked, and
  `qualification_status` whether it was reviewed for the circuit (`qualified`). The export never turns one class
  into another: a code from the source is not a confirmed match, and a match is not a qualification.
- **Manual and excluded parts** stay out of `bom.csv` and `cpl.csv` but are listed in `selected-parts.csv` with
  their category: `manual` (sourcing kind `hand_assembly`), `excluded` (kind `board_feature`, or
  `assembly_flags(exclude_from_bom=...)` or `exclude_from_position_files`) and `other-assembly` (a part of another
  assembly variant). A board with population variants needs `--assembly NAME`.

The columns of `selected-parts.csv` are `Part, Designator, Comment, Footprint, Manufacturer, MPN, LCSC, Category,
Reason, Selection, Matching, Qualification, Note`.

**Importing source assignments.** `--add-source-assignments` adds, for components without an assignment, what the
board source declares: a catalogue part with `selection_status: source_declared`, `jlc_match_status:
source_code_unverified` (or `needs_jlc_match` when the source names no LCSC code) and `qualification_status:
unqualified`. It adds only missing rows and leaves existing parts and assignments as they are. The LCSC code is the
one given with `supplier(lcsc=...)`, else the C-number in the datasheet link or the note; a source that names
several codes stops the import. The database is written back only after the whole package has been written.

## Board house conventions

A house's conventions are one entry of `pcbdc.export.HOUSES` (a `pcbdc.export.House`): the technical layers, the
`kicad-cli` options for Gerber and drill files, the BOM and CPL columns and the side names. JLCPCB is the house
supplied (`--house jlcpcb`, the default):

| | JLCPCB |
|---|---|
| Gerber layers | every copper layer the board declares, `F.Mask B.Mask F.Silkscreen B.Silkscreen F.Paste B.Paste Edge.Cuts` |
| Gerber options | `--no-protel-ext --subtract-soldermask` |
| Drill options | Excellon, absolute origin, mm, decimal, oval holes routed, plated and non-plated holes in separate files |
| BOM columns | `Comment, Designator, Footprint, JLCPCB Part #, Quantity, Manufacturer, MPN` |
| CPL columns | `Designator, Mid X, Mid Y, Layer, Rotation`, with `Layer` `Top` or `Bottom` |

Positions come from `kicad-cli pcb export pos` and are compared with the poses the board was exported with. Another
house is added as another entry of `HOUSES`.

## House orientation

The house places each part using its own footprint of that part. JLCPCB's footprints (from EasyEDA) often have a
different zero angle from KiCad's (a SOT-23 turned 180 degrees, many QFN and SOIC packages 90 degrees) and sometimes
a different origin (a USB-C receptacle 1.6 mm away). KiCad's pose is therefore systematically wrong for the house,
part kind by part kind.

`pcbdc parts orient BOARD ...` measures the correction once per (LCSC code, footprint). BOARD is a seed directory, a
routed `.kicad_pcb`, a bundle directory or a `design.json`. For every assembled part it fetches the house footprint,
aligns the house pads to the board pads by pad number at quarter turns, finds the origin offset and checks that
every house pad lands on board copper. The part's LCSC code comes from its assignment in the selection database
where one exists, else from the board source. The records go to `orientations.json` in the project root (or
`--orientations PATH`); a symlinked file is rewritten through the link. Fetched house footprints are cached in
`.cache/house-footprints` of the project, or in `PCBDC_HOUSE_CACHE`.

| Status | Meaning | Export |
|---|---|---|
| `solved` | one rotation, or several that only swap pads of the same number, puts the numbered pads on the board's | applied |
| `confirmed` | set by hand with `--confirm 'CODE\|FOOTPRINT=DEG[,DX,DY]' --note WHY` | applied |
| `unresolved` | measured but not decided: no house footprint, another numbering of the same copper, or copper that does not fit | refused |

Solved records are measured again only with `--refresh`, which also fetches the house footprints again; confirmed
records are never replaced by a measurement. The command exits with 1 while any record in the file is unresolved.

Angles are counterclockwise as seen from the top, and the offset is given in the unrotated KiCad footprint frame
(x right, y down). The CPL row is the house's pose (`pcbdc.orient.pose`): KiCad's angle plus the record's rotation,
and KiCad's position moved by the record's offset turned by that angle. A full export refuses an assembled part
without a decided record; with `--quote-only` the part is placed at KiCad's pose and named in the reasons. A
`rotation_offset_deg` saved on a catalogue part in the selection database is an operator's choice and replaces the
record. On the bottom side only records that look the same from below (rotation 0 or 180, no offset) apply. The
placement preview still needs checking, because the record is measured on the house's footprint, and a 3D model
mark that disagrees with it is worth a question to the house.

Export reads `orientations.json` beside the selection database by default, while `pcbdc parts orient` writes the
one in the project root. With the selection database in the project root, as is usual, both are the same file.

## Panels

A panel definition, `panels/<name>.py` in the project, receives a `Panel` and adds checked boards to it:

```python
from pcbdc.panel import Channel, MouseBites, Tabs

def build(p):
    core = p.board('core', 'runs/r1/core/seed-3')
    enc = p.board('encoder', 'runs/r1/encoder/seed-5', prefix='E_')
    p.column(core, enc, align='right')        # or p.row(...), p.grid(..., columns=2), p.place(b, at=(x, y))
    p.separation = Channel(2.0)               # milled channel of the tool's width; VCut() for scored, abutting boards
    p.frame = None                            # frameless; Frame(rail=5.0) for rails round the boards
    p.fill = True                             # waste fills the voids inside the boards' bounding box
    p.tabs = Tabs(width=2.5, per_side=(2, 3), mousebites=MouseBites(0.5, 0.8))
```

Build and export the panel:

```sh
pcbdc panel NAME -o OUT                       # panels/NAME.py of the project, or a path to a .py file
pcbdc export OUT -o PACKAGE
```

Each board retains its routing, with prefixes on references and nets. The first board has no prefix by default and
the others get `B<n>_`; references that clash on the panel are refused. KiCad generates the outline from the boards,
tabs, waste and frame, subtracts the channels, writes `OUT/NAME.kicad_pcb` and runs DRC. Disconnected panel material
and DRC errors are refused. `OUT/panel.json` records the boards with their sources, hashes, prefixes, rotations and
offsets, the free sides, the tabs, the support report and the DRC result. `pcbdc panel` prints the panel size, board
and tab count and DRC result, then every side that received fewer tabs than asked for, each board's support with its
warnings, and waste pieces that hold nothing.

Export refuses a panel whose board changed since it was built, whose DRC found errors or unconnected items, or one
of whose boards changed or fails its own gate as a single board. It then checks each board's selections and house
orientations, combines the fabrication files of the panel board with one BOM and CPL of all boards, and checks the
positions against each board's poses plus its panel offset. `--assembly board=variant,...` selects population
variants per board.

### Arrangement and separation

| Option | Behaviour |
|---|---|
| `p.board(name, source, prefix=None, rotation=0)` | Add a checked board: a seed directory, its `final/` or a `.kicad_pcb`, relative to the project |
| `p.place(b, at=(x, y))` | Move a board's bounding-box top-left corner to this point (the panel frame is the first board's) |
| `p.row(..., align='top')`, `p.column(..., align='left')` | Line up boards with the separation's gap, aligned on the first board (`top`/`middle`/`bottom` or `left`/`centre`/`right`) |
| `p.grid(..., columns=2)` | Rows of boards in cells as large as the largest board, top-left aligned |
| `p.board(..., rotation=90)` | Rotate a copy by a quarter turn, counterclockwise as seen from the top (KiCad turns the copy) |
| `Channel(width=2.0)` | Mill a channel of this width along free sides |
| `VCut(layer='User.1')` | Abut boards with straight score lines; no channel and no tabs |
| `Frame(rail=5.0)` / `None` | Add rails beyond the channel, or leave the panel frameless (default) |
| `p.fill = True` | Fill voids inside the boards' bounding box with breakaway waste (default `False`) |

A board source may be omitted: `p.board('core', prefix='C_')` looks up `core` in the project's
`panels/boards.json`, for example `{"core": {"board": "core_r3", "source": "runs/r7/core_r3/seed-2"}}`. A
definition can then ask for a board by role while a project script decides which routed revision it is.

### Tabs and mouse bites

A free side is a straight edge facing another board, waste or the frame across a channel. `per_side=(2, 3)` puts
two tabs near the ends of short sides and three on long sides (from `long_side`, 40 mm), adding one in the middle.
Runs shorter than `min_run` (5 mm) get no tab. Tabs move to the nearest position satisfying `part_clearance`
(1 mm) for house-placed parts and `copper_clearance` (0.5 mm) for pads; hand-fitted parts are ignored. Width
decreases from `Tabs.width` (default 5 mm) to `min_width` (2 mm) in 0.5 mm steps as needed, keeping clear of
rounded edge ends. The 5 mm default follows JLCPCB's breakaway-tab minimum. `p.tabs = None` places no tabs.

Mouse bites run across each tab along both channel edges. Defaults follow JLCPCB's guide: 0.6 mm non-plated holes
with 0.35 mm edge-to-edge spacing (at least 0.3 mm), spread across the tab with side margins.

Waste thinner than 3 mm beyond the channel receives no tabs. Unused waste is milled away; waste joined to only
one piece has its tabs removed.

### Support report

`panel.json` → `support` lists each board's tabs, total tab width, supported sides and spread. It also reports
critical tabs (removing one disconnects the board) and the lever: the board's reach beyond the tab hull divided by
the tab spread. Warnings identify fewer than two tabs, less than two full tabs of width, one-sided support with
a long lever, or less than 3 % of the edge held.

## Pad-1 marks

Every board that pcbdc builds carries a silkscreen mark beside pin 1 of each house-placed part whose orientation
matters, so that the house's placement preview and the assembled board both show how the part is meant to sit. The
marks are computed by `pcbdc.marks` and drawn by the KiCad worker; the request option `pad1_marks: false` turns
them off.

The mark is a hollow ring, distinct from library triangles and from the house's filled pin-1 dots. It sits outside
the part's body so that it stays visible once the part is placed, and it has a fence: the sides of a small square
around the ring that face away from the part, which form an L at a corner pin and three sides at a mid-side pin.
The mark must be at least 0.2 mm closer to the marked pad than to any other pad, keep clear of pads and bodies and
stay on the board; it may use neighbouring courtyard margins. A compact ring is tried when the standard one does
not fit, and where no ring fits, a bracket hugs pad 1's copper on the sides away from the body. A polarized part
(circuit roles `a` and `k`) is marked at its cathode with a bar across the ring. A two-pad part gets its ring on
its own axis, beyond the marked pad, where it fits.

A part gets no mark when a quarter, half or three-quarter turn maps its copper onto itself and every pad onto an
equivalent pad: the same number, the same net, or the other end of an interchangeable pair (circuit roles `a` and
`b`, as on resistors, capacitors and crystals). A part without a circuit model is marked unless its pad numbers and
nets establish the symmetry. Parts fitted by hand (excluded from the position files) get no mark. The board's
export result lists the parts marked, bracketed, without room, not needing a mark and not placed.

## Manifest

`manifest.json` has the schema `pcbdc-export/1` and sorted keys:

| Key | Holds |
|---|---|
| `state`, `meaning`, `reasons`, `manufacturing_release` | the state above and why |
| `house` | the board house's name |
| `board` | the board file's name and SHA-256 |
| `check` | from the stored check: its `board_sha256`, `status`, counts and the ids of blocking requirements |
| `design` | the board name and `semantic_hash` of the bundle |
| `selections` | the database's file name and its SHA-256 before and after the export (they differ only after an import) |
| `assembly` | BOM lines, placements, the manual, excluded and other-assembly references, references without an LCSC code, imported references, the counts of each class, and `orientations` (the records file and the references placed without a decided orientation) |
| `commands` | the `kicad-cli` command lines, with `kicad-cli`, `BOARD` and `OUT/...` in place of the paths |
| `files` | the SHA-256 of every file written, by path in the package |
| `runtime` | pcbdc's version and revision, whether the checkout had changes, Python, platform and kicad-cli's version |

A panel package has `kind: panel` and a `panel` entry with the panel's name, board, hash, size and DRC result.
Paths are recorded as names, so the same inputs give the same manifest apart from `runtime` and the hash of
`gerbers.zip`, because KiCad writes its creation date into each Gerber file.

## Python interface

```python
from pcbdc.export import export, ExportError

manifest = export('runs/r1/main/seed-2', 'out/main-s2', quote_only=False)
```

`export` takes the same options as the command line as keyword arguments (`house`, `quote_only`, `selections`,
`add_source_assignments`, `assembly`, `fabrication_only`, `orientations`) and raises `pcbdc.export.ExportError`
with the references or reasons when it refuses. The steps are public: `locate`, `load_design`, `gate`,
`assembly_records`, `fabrication_commands`, `bom_lines`, `cpl_rows`. A panel directory is passed on to
`pcbdc.panel.export_panel`.
