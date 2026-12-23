# Quick start

The included `routing_fixture` board provides a first test of the installation, from compilation through
KiCad verification. Section 4 uses the LED circuit from the [README](../README.md) to start a separate
project. The [design guide](guide.md) and [command reference](reference.md) cover larger designs.

## 1. Install

pcbdc needs Python 3.11 or newer, CMake 3.24 or newer, a C++20 compiler, FlatBuffers (the `flatc` compiler and its
headers), OpenSSL development files, and KiCad.

macOS, with [Homebrew](https://brew.sh) (the compiler comes with the Xcode command line tools,
`xcode-select --install`):

```sh
brew install python cmake flatbuffers openssl
brew install --cask kicad
```

Debian or Ubuntu (24.04 or newer; for a current KiCad add the KiCad PPA or use the package from kicad.org):

```sh
sudo apt install python3 python3-venv python3-pip cmake g++ flatbuffers-compiler libflatbuffers-dev libssl-dev kicad
```

Then, in a clone of this repository:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .          # the pcbdc command, editable: changes to the checkout take effect at once
.venv/bin/pcbdc build               # configures and builds the native engine with CMake, into build/
```

Activating the environment (`source .venv/bin/activate`) puts `pcbdc` on the path; the rest of this page assumes it. `pcbdc --help` lists every command. If CMake does not find OpenSSL or FlatBuffers, pass their prefix:
`pcbdc build --configure-arg=-DCMAKE_PREFIX_PATH=$(brew --prefix openssl)`.
`pcbdc build` is plain CMake; this does the same:

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j 8    # or: cd build && make
```

The build keeps every header folder it found on the compile line, including one that only `CPATH` or a similar
variable put on the compiler's search path. A later build from another shell, or by the bridge, then finds the same
headers.

pcbdc uses two parts of KiCad: `kicad-cli`, which must be on the `PATH` (check with `kicad-cli version`; on macOS
`export PATH="/Applications/KiCad/KiCad.app/Contents/MacOS:$PATH"` in the shell profile does this), and
KiCad's own Python with `pcbnew`, found at its standard place (inside `/Applications/KiCad/KiCad.app` on macOS,
`/usr/bin/python3` on Linux). Anywhere else, set `PCBDC_KICAD_PYTHON` to the Python interpreter that comes with
KiCad.

## 2. Route the example board

The repository has a small project for tests: `tests/project`, with a 30 x 20 mm board `routing_fixture` (four
terminals on two nets that must cross). Route it with two seeds:

```sh
pcbdc --project tests/project run routing_fixture --seeds 1 2 --output runs/first
```

```
Status: Improved | Stage: Placement | Next: Access planning | Goal: Zero opens
Status: Complete | Stage: Routing | Next: Nothing | Goal: Zero opens
...
routing_fixture seed 1 checked-complete opens 0
routing_fixture seed 2 checked-complete opens 0
routing_fixture s1: 0 opens | 0.0 min
routing_fixture s2: 0 opens | 0.0 min
```

`--project` points to the directory containing `pcbdc.toml`. It can be omitted when running inside the project.
Each seed starts a separate placement and routing attempt. The example usually takes seconds, while larger
boards can take several minutes per seed.

As each seed finishes, pcbdc prints `done n/N: BOARD sSEED STATUS opens K (M min)`. The final summary
lists the board and seed, connections KiCad found open, any DRC errors, requirement results and elapsed time.
Red highlights hard requirements that did not pass. Yellow marks soft requirements and DRC warnings.
A [failed seed](troubleshooting.md) stopped before producing a result.

## 3. Inspect the layout in KiCad

![Run outputs and inspection order](diagrams/run-directory.svg)

Open the board of seed 1 in KiCad's PCB editor:

```
runs/first/routing_fixture/seed-1/final/routing_fixture-routing-0043-final-kicad.kicad_pcb
```

The same directory contains layer images (`*-F.Cu-*.png` and `*-B.Cu-*.png`), KiCad’s design rule report
(`.drc.json`) and the result of each requirement (`.check.json`). Look for `checked-routing-complete` and
an empty `blocking_requirements` list.

`runs/first/report.json` covers the whole run. For the first seed, see
`runs/first/routing_fixture/seed-1/case.json`. The [run guide](flow.md) describes the remaining files.
`pcbdc clean` lists old runs and their retention status. Adding `--delete` removes eligible runs.

## 4. Your own project

A project is a directory with a `pcbdc.toml` and a `boards/` directory with one Python file per board:

```
blinker/
  pcbdc.toml
  boards/blinker.py
```

`pcbdc.toml` can be empty. KiCad's own footprint libraries are used by naming KiCad's library directory as a shared
asset directory (`/usr/share/kicad` on Linux):

```toml
[project]
name = "blinker"

[assets]
global = ["/Applications/KiCad/KiCad.app/Contents/SharedSupport"]
```

Project footprints go in `assets/footprints/<Library>/<Name>.kicad_mod` (or `<Library>.pretty/`), registered with
`board.footprints_from('footprints')`. A board file defines `build()`, which returns a `Board`. With the board of [../README.md](../README.md) in
`boards/blinker.py`, run inside `blinker/`:

```sh
pcbdc run blinker --seeds 1 2
```

```
blinker s1: 0 opens | 3 DRC warnings | 0.1 min
blinker s2: 0 opens | 3 DRC warnings | 0.1 min
```

In this run, KiCad 10.0.8 reported one library footprint mismatch per part. The exported footprints
include extra silkscreen markings. The pad geometry and layers match the library originals.

Without `--output` the run goes to `runs/blinker-small-<date>-<time>/` in the project (`small` is the recipe, the
run's settings; [flow.md](flow.md)).

## 5. Checks before routing

Most mistakes are found without placing or routing anything. These checks need neither the engine nor KiCad:

| Check | Command | What it decides |
|---|---|---|
| the board itself | `pcbdc check blinker` | every declaration legal, every pad bound, budgets within limits, and every Hard requirement the compiler decides from the netlist (circuit rows, checked annotations, impedance from the stackup); a mistake, or a Hard row that fails or is unverified, is one line naming it, and the exit status is 1. One line per board reports the circuit coverage |
| circuit intent | `pcbdc circuit blinker` | device roles, contracts and modes ([circuit/README.md](circuit/README.md)) |
| functions on pins | `pcbdc receipts blinker` | buses completely and correctly wired ([functions-and-parts.md](functions-and-parts.md)) |
| placement only | `pcbdc place blinker --seeds 1 2 3 4` | every seed legal, distance limits met, cell members at their slots; needs the engine, seconds per seed |

For the board above, `pcbdc check blinker` ends with:

```
blinker: passed, 3 components, 3 nets
1 board checked: 1 passed, 0 failed, 0 problems
```

Before that line it prints the coverage line, `BOARD: circuit coverage: models 12/15, ...` (what the circuit checks
look at), or `BOARD: circuit not checked: no circuit declarations; ...` when a board declares nothing that has rows
while some parts carry current. Coverage never changes the exit status unless `--fail-unchecked` is given, which
fails a board with an area in which nothing is checked ([circuit/README.md](circuit/README.md)).

`pcbdc circuit` and `pcbdc receipts` print their report as Markdown, starting with the counts:

```
# Circuit report: blinker
...
**0 fail, 0 unverified, 0 pass.** No hard row blocks.
```

With `-o DIR` they write it instead, as `DIR/<board>-circuit.md` and `DIR/<board>-receipts.md` (and `.json`) in
the project. `pcbdc circuit blinker --bringup DIR` also writes a first-power-on sheet there: the failing rows, the
measurements per operating mode with probe pads and expected ranges, and a checklist of unverified rows.

For boards that declare a transient or AC analysis, `pcbdc sim blinker` simulates those expectations with ngspice
(KiCad's own copy is found; nothing else to install) and prints one line per expectation. The circuit report then
shows the verdicts. The diodes and transistors involved need SPICE models with their evidence:
[simulation.md](simulation.md).

## 6. Checking design changes

1. Edit the board source and repeat the checks in section 5.
2. For placement changes, inspect the results of `pcbdc place BOARD --seeds 1 2 3 4`.
3. Route four to six seeds, for example with `pcbdc run BOARD --seeds 1 2 3 4`.
4. Compare the summaries. A failure on one seed may depend on placement. If several seeds leave the same
   connection open, review the board source. Change one thing at a time so the effect is clear.

A passing check with zero opens covers the declared requirements. The designer still needs to review the
board for its intended use. [guide.md](guide.md) continues with floorplans, placement, power, pin
assignment and failed seeds. A routed, checked board becomes Gerber, BOM and CPL files with `pcbdc export`
([manufacturing.md](manufacturing.md)).
