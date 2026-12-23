# pcbdc

pcbdc compiles a PCB design written in Python into a KiCad project. Part definitions, connections and layout
constraints form the board source. A C++ engine places components and routes traces, and KiCad
independently checks the exported board for design rule violations and missing connections.

Python functions let several boards share the same circuit definition. Before layout, pcbdc checks pin assignments
and power budgets. Optional [ngspice simulations](docs/simulation.md) also check circuit behaviour.
After routing, the run report shows which requirements passed and what blocked any unfinished routes.

![From Python source to a checked KiCad board](docs/diagrams/pipeline.svg)

## Example board

A board module defines a `build()` function that returns a `Board`. This example uses KiCad footprints for
a power header, a 330 Ω resistor and a red LED on a 30 × 20 mm two-layer board. The LED serves as a steady
power indicator.

```python
from pcbdc import At, Board, Outline, Pin, Stackup


def build():
    board = Board('blinker', outline=Outline(((0, 0), (30, 0), (30, 20), (0, 20))), stackup=Stackup(2))
    for library in ('Resistor_SMD', 'LED_SMD', 'Connector_PinHeader_2.54mm'):
        board.footprints_from(f'footprints/{library}.pretty')  # KiCad's libraries, see pcbdc.toml
    vcc, gnd, led = board.net('VCC'), board.net('GND'), board.net('LED')
    two = {'1': Pin('1'), '2': Pin('2')}
    board.part('J1', 'power', 'Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical', two, At(5, 10), 'power')
    board.part('R1', '330R', 'Resistor_SMD:R_0603_1608Metric', two, At(15, 10), 'indicator')
    board.part('D1', 'red', 'LED_SMD:LED_0603_1608Metric', two, At(22, 10), 'indicator')
    board.components['J1'].pins(**{'1': vcc, '2': gnd})
    board.components['R1'].pins(**{'1': vcc, '2': led})
    board.components['D1'].pins(**{'1': gnd, '2': led})  # LED pad 1 is the cathode
    board.plane(gnd, layer='B.Cu')
    return board
```

With the example in `boards/blinker.py` and KiCad’s library paths set in [`pcbdc.toml`](docs/quick-start.md#4-your-own-project),
`pcbdc run blinker` routes the board with three seeds. Each should report `0 opens`. KiCad may flag footprint
differences because pcbdc adds silkscreen markings to the library footprints.

The [design guide](docs/guide.md) covers placement regions, power budgets, requirements and reusable circuits.

## Agent-generated examples

Two complete example projects include board sources, routed KiCad boards and preview images:

- [USB-C breadboard power supply](examples/usbc-breadboard-supply/README.md): 5 V and 3.3 V outputs, an on/off
  switch and a power indicator.
- [RP2350B flight controller](examples/rp2350-flight-controller/README.md): a four-layer board with an IMU, barometer, flash,
  power supplies and motor outputs.

An agent generated each design with pcbdc in a single session of about an hour, without human intervention.
**Neither board has been built or tested.** Each example's README documents known issues and unresolved
requirements. The automated checks do not establish that either design works in hardware or is ready to build.

## Requirements

- macOS or Linux with Python 3.11 or newer
- CMake 3.24 or newer, a C++20 compiler, FlatBuffers (`flatc` and headers) and OpenSSL development files
- KiCad with `kicad-cli` and the `pcbnew` Python module (tested with KiCad 10)

The [quick start](docs/quick-start.md) lists installation commands for each platform.

## Build and run the example

```sh
git clone <this repository> pcbdc && cd pcbdc
python3 -m venv .venv && .venv/bin/pip install -e .     # the pcbdc command and its Python dependencies
.venv/bin/pcbdc build                                    # builds the native engine with CMake
.venv/bin/pcbdc --project tests/project run routing_fixture --seeds 1 2 --output runs/first
```

The last command compiles the included `routing_fixture` board, runs placement and routing with two seeds,
and checks each result with KiCad. The output includes one summary line per seed.

```
routing_fixture s1: 0 opens | 0.0 min
routing_fixture s2: 0 opens | 0.0 min
```

The first seed’s KiCad board is
`runs/first/routing_fixture/seed-1/final/routing_fixture-routing-0043-final-kicad.kicad_pcb`.

## Status

pcbdc has routed designs ranging from simple two-layer boards to dense four-layer boards with fine-pitch
packages and differential pairs. Denser boards may need several seeds. If the same connection stays open,
a change in component orientation or more room for traces may help.

KiCad checks the layout and pcbdc checks the declared requirements. Thermal, signal integrity, EMC and
manufacturing review remain the designer’s responsibility.

## Documentation

| Topic | Document |
|---|---|
| Installation, example run and project setup | [docs/quick-start.md](docs/quick-start.md) |
| Floorplanning, placement, power and pin assignments | [docs/guide.md](docs/guide.md) |
| Methods, commands and options | [docs/reference.md](docs/reference.md) |
| Run stages, recipes, seeds and output files | [docs/flow.md](docs/flow.md) |
| SPICE simulation, trace impedance and parasitics | [docs/simulation.md](docs/simulation.md) |
| Compilation, check and routing failures | [docs/troubleshooting.md](docs/troubleshooting.md) |
| Local jobs, VM access and bridge security | [docs/bridge.md](docs/bridge.md) |
| AI coding agent workflow | [.claude/skills/pcbdc/SKILL.md](.claude/skills/pcbdc/SKILL.md) |
| Documentation index and internals | [docs/README.md](docs/README.md) |

## Licence

pcbdc is licensed under the [Mozilla Public License 2.0](LICENSE). Distributed modifications to pcbdc files
remain subject to the MPL-2.0. Original board designs can remain private or use a separate licence.

[CERN-OHL](https://cern-ohl.web.cern.ch/) is one option for open hardware designs. Third-party footprints
and models have their own redistribution terms.
