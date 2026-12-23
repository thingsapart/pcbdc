# Pin functions and interfaces

`Board.part` connects pads to nets. A `pcbdc.functions.Part` also records the signal each pad carries.
For example, pad 6 on a flash chip might carry the SPI clock. With the interface defined, pcbdc can
check the source netlist for wiring errors and missing components such as I2C pull-ups before layout.

See [reusable components](components.md) for circuits built from these parts and section 5 of the
[design guide](guide.md) for processor pin selection. The implementation is in `python/pcbdc/functions.py`
and the tests are in `tests/test_functions.py`.

## Interfaces

An interface is a named set of signals with a direction for each, as seen from its first role. The standard ones,
imported from `pcbdc.functions`:

| Interface | Signals | Roles | Mates | Implies |
|---|---|---|---|---|
| `SPI` | `sck`, `mosi`, `miso`, `cs` (`miso`, `cs` optional) | `controller`, `peripheral` | a bus: one controller, any number of peripherals | - |
| `I2C` | `sda`, `scl` (open drain) | one | a bus | pull-ups of at most 10 kOhm on both |
| `UART` | `tx`, `rx` (either optional) | one | two ends, crossed: TX meets RX | - |
| `USB2` | `dp`, `dm` | `host`, `device` | two ends | a declared differential pair (`diff_pair`) |
| `SDIO` | `clk`, `cmd`, `dat` (4 bits) | `host`, `card` | two ends | pull-ups of at most 100 kOhm on `cmd` and `dat` |
| `I2S` | `mclk`, `bclk`, `lrclk`, `dout`, `din` | `controller`, `peripheral` | a bus | - |
| `SWD` | `clk`, `dio` | `probe`, `target` | two ends | - |
| `ADC` | `ch` (analog) | one | - | - |
| `Supply` | `vdd`, `gnd` | one | - | a decoupling capacitor on `vdd` |
| `Ground` | `gnd` | one | - | - |
| `Lines(direction, swappable=False, **pins)` | loose signals of one direction: enables, sense inputs | - | - | - |

An interface in a role on named pads is a function: `SPI.peripheral(cs=1, miso=2, mosi=5, sck=6)`,
`I2C(sda=1, scl=2)` (an interface with one role is called directly). The role `wire` exists on every interface
for pass-through contacts with no direction of their own, such as a connector or a protection array:
`USB2.wire(dp=('A6', 'B6'), dm=('A7', 'B7'))`, two pads per signal. Keyword arguments that are not signals
(`volts=`, `i_ma=`, `max_hz=`) are recorded for reports and not checked. A new interface is one
`Interface(name, signals, roles=, fanout=, cross=, optional=, implies=)` call; see its docstring.

## Parts

A part is a package plus functions that claim its pads. Every pad is claimed exactly once, by a function or by one
of the lists `nc` (no internal connection), `untyped` (bound on the board, function not modelled) or `mux_pads`
(pads whose function the board chooses). That is checked when the part is defined, before any board uses it.

```python
from pcbdc.functions import I2C, SPI, Part, Supply

FLASH = Part('W25Q128', 'Package_SO:SOIC-8_3.9x4.9mm_P1.27mm', range(1, 9), nc=(3, 7),
             functions=dict(bus=SPI.peripheral(cs=1, miso=2, mosi=5, sck=6), supply=Supply(vdd=8, gnd=4)))
SENSOR = Part('SHT40', 'Sensor:DFN-4', (1, 2, 3, 4), functions=dict(i2c=I2C(sda=1, scl=2), supply=Supply(vdd=3, gnd=4)))
R = Part('4.7k', 'Resistor_SMD:R_0603_1608Metric', (1, 2), kind='resistor', untyped=(1, 2))
```

| Argument | Meaning |
|---|---|
| `value`, `footprint`, `pads` | as for `Board.part`; `pads` lists every pad name of the footprint |
| `functions` | `{port name: function}` |
| `kind` | `'resistor'`, `'capacitor'`, ...: how the check recognises a two-terminal part (a pull-up is a part of kind `resistor`, never guessed from its value) |
| `mux`, `mux_pads` | a pin-function table with `allows(pad, kind, instance, role)` and the pads it governs (a processor's GPIOs) |
| `reviewed` | where the pad map was checked against the manufacturer's data; `None` means not reviewed |
| `device` | the part's circuit model (`pcbdc.circuit`), for the circuit checks |
| `**info` | anything else: `lcsc=`, `datasheet=`, `manufacturer=` |

Keep a project's parts in a library module of its own (for example `boards/parts.py`) and import them in the
board files.

## Wiring on the board

```python
flash = board.add(FLASH, 'U2', At(15, 5), 'memory')        # an Instance; flash.bus is a Port
flash.pins(**{'1': n['CS'], '2': n['MISO'], '3': None, '4': n['GND'], '5': n['MOSI'], '6': n['SCK'],
              '7': None, '8': n['3V3']})
sensor = board.add(SENSOR, 'U3', InRegion(SENSOR_ZONE), 'sensor')
sensor.supply.on(vdd=n['3V3'], gnd=n['GND'])               # bind a port's signals to nets
spi = mcu.use('spi', SPI.controller(sck='P2', mosi='P3', miso='P0', cs='P1'), instance=0)
board.connect('flash', spi, flash.bus)                     # requirement 'function:flash'
board.connect('sensor', mcu.use('i2c', I2C(sda='P4', scl='P5'), via='gpio'), sensor.i2c)
board.add(R_SERIES, 'R1', At(10, 5), 'memory').pins(**{'1': n['SCK'], '2': n['SCK_F']})
board.series('R1')                                         # SCK and SCK_F count as one signal
```

- `board.add(part, ref, at, module)` is `Board.part` for a part with functions; it returns an `Instance`, whose
  attributes are its ports. Bind pads with `.pins(...)` as usual, or a port's signals with `port.on(...)`.
- `instance.use(name, function, instance=N)` gives multiplexed pads a function: the SPI peripheral number
  `instance` of the pin table, or `via='pio'` / `via='gpio'` for signals driven from programmable I/O.
  `instance.unused(name)` declares a port unused: its pads must then stay unbound. Letting pcbdc choose the pads
  instead is `board.mcu_pins` ([guide.md](guide.md), section 5).
- `board.connect(name, *ports)` says which ports belong together. Pads still unbound get the net their mate is on,
  so a board may wire a function without naming every net.
- `board.series(*refs)` names two-terminal parts a signal passes through (series resistors, ferrites,
  flow-through protection); the nets on both sides then count as one signal.
- Raw `.pins(PAD=net)` stays legal everywhere. A board can move to functions one part at a time; references and
  net names do not change.

## Wiring checks

The rows are requirements with `check='netlist'`, decided at compile time and by `board.function_report()`:

| Row | Passes when |
|---|---|
| `part:REF` (one per part with functions) | every function is wired or declared unused; the pads of one signal are on one net; each signal net reaches another part; no-connect pads are unbound; multiplexed pads are bound only with a declared function and can carry it; the circuitry the interface implies exists (pull-ups, a decoupling capacitor, a declared differential pair) |
| `function:NAME` (one per `connect`) | the roles fit the interface (one SPI controller per bus, two ends of a UART) and the ports meet signal for signal by its mating rule, through the parts named in `series()` |
| `function:single-driver` | no net has two push-pull outputs |
| `function:part-data-review` (class Unknown) | lists the parts whose pad map has no `reviewed` source |

A failing row says what it found (with SCK and MOSI swapped on the flash: `... it meets U2.bus.mosi`). Missing
data gives `unverified` or `Unknown`, never a pass.

Receipts are the report of what the check looked at, part by part and link by link, with the pads, nets and
numbers: `pcbdc receipts BOARD` prints it, and `pcbdc receipts BOARD -o docs` writes `docs/BOARD-receipts.md` and
`.json` in the project (`pcbdc.functions.write`).

## Limits

- Voltage levels and currents on functions are recorded, not checked. Supply pads keep the `passive` pin role in
  the compiled design, so the power checks of [guide.md](guide.md), section 6, are declared separately.
- Board-to-board connectors are not checked against each other; declare the bus a cable connector carries as the
  far board sees it (`UART(rx=16, tx=17)`).
- The check reads the source netlist. After pin swaps the run rewrites the recorded processor ports from the
  swapped pads and evaluates the circuit rows again; the function rows themselves are not recomputed.
