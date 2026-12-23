# pcbdc documentation

The [quick start](quick-start.md) covers installation and the first routing run. For changes to pcbdc
itself, start with the [architecture guide](architecture.md).

## Using pcbdc

| File | Contents |
|---|---|
| [../README.md](../README.md) | project overview, example board and build instructions |
| [quick-start.md](quick-start.md) | installation, sample run, layout inspection and project setup |
| [guide.md](guide.md) | floorplanning, placement, pins, power and routing failures |
| [reference.md](reference.md) | every `Board` method, checked annotation, command, recipe option and engine option |
| [flow.md](flow.md) | placement and routing runs: stages, recipes, seeds, the files a run writes |
| [troubleshooting.md](troubleshooting.md) | causes and remedies for failed installs, compiles, placements, routes and checks |
| [components.md](components.md) | reusable circuits: definition and integration |
| [functions-and-parts.md](functions-and-parts.md) | pin functions, interfaces and wiring checks |
| [library.md](library.md) | reviewed part models and their datasheet requirements |
| [bridge.md](bridge.md) | job queue for running pcbdc on the machine that has the engine and KiCad, including from a VM or over SSH |
| [parts-and-cost.md](parts-and-cost.md) | the JLCPCB parts index and assembly cost |
| [manufacturing.md](manufacturing.md) | `pcbdc export`: Gerber, drill, BOM and CPL files with a manifest; the selection database, house orientation, panels and pad-1 marks |
| [circuit/](circuit/README.md) | circuit intent checks: quick start, guide, datasheet needs, reference |
| [simulation.md](simulation.md) | transient and AC analysis, trace impedance and layout parasitics |
| [../.agents/skills/pcbdc/SKILL.md](../.agents/skills/pcbdc/SKILL.md) | the working procedure for an AI coding agent |
| [../.agents/skills/pcbdc-new-board/SKILL.md](../.agents/skills/pcbdc-new-board/SKILL.md) | design a new board from a request |

## Changing pcbdc

| File | Contents |
|---|---|
| [architecture.md](architecture.md) | the pipeline from board source to verdict, the layers, every source file |
| [internals.md](internals.md) | inputs, outputs, implementation and tests for each stage |
| [formats.md](formats.md) | the bundle, `design.json`, the IR schema, saved state, check files, requirement rows, run directory, export manifest, `orientations.json` and panel files |
| [extending.md](extending.md) | recipes: an annotation, a compile pass, a simulation expectation, a transmission-line model, an engine option or function, a view |
| [glossary.md](glossary.md) | terminology and source files |
| [../native/README.md](../native/README.md) | the C++ engine: data model, build, C interface, reading order |
| [circuit/internals.md](circuit/internals.md), [circuit/agents.md](circuit/agents.md) | circuit package internals and extensions |
| [../AGENTS.md](../AGENTS.md), [../CONTRIBUTING.md](../CONTRIBUTING.md) | contribution guidelines, build instructions and tests |

## Diagrams

| Diagram | Topic | In |
|---|---|---|
| [pipeline.svg](diagrams/pipeline.svg) | from Python source to a checked KiCad board | architecture.md, ../README.md |
| [layers.svg](diagrams/layers.svg) | Python modules and import rules | architecture.md |
| [engine-stages.svg](diagrams/engine-stages.svg) | placement and routing stages | internals.md |
| [requirements.svg](diagrams/requirements.svg) | requirement checks and acceptance criteria | formats.md |
| [datasheet-needs.svg](diagrams/datasheet-needs.svg) | from datasheet requirements to board checks | circuit/datasheets.md |
| [run-directory.svg](diagrams/run-directory.svg) | run outputs and inspection order | flow.md, quick-start.md, formats.md |
| [simulation.svg](diagrams/simulation.svg) | simulation results and layout changes | simulation.md |

In every diagram a blue box is a Python stage, a green box the native engine, a dashed box a file on disk (green
dashes: the engine's state in memory), an amber box KiCad and a grey box an optional group. In run-directory.svg,
blue is what the terminal shows and grey what appears only with an option.
