# Circuit intent checks in a board design

This guide uses `main()` in `tests/project/designs/circuit_docs_fixture.py`. On this board, Q1 holds
load switch U2 off. R2 biases the gate to 3V3 and R1 pulls up to 5V. Radio module U3 generates its own
3.3 V supply on an unconnected pad. Other parts include processor U1, an LED circuit, an encoder,
test pad TP1 and connector J1. See the [quick start](quick-start.md) and [reference](reference.md).

## 1. Device models and evidence

A device model maps pads to roles. Set it in the library with `Part(..., device=)` or on the board with
`board.device(ref, device)` for parts added through `Design.part`. The board call accepts one reference,
several references or a predicate on `Component` and takes precedence over the library model.
Two-pad parts of kind `resistor`, `capacitor`, `inductor`, `ferrite` or `fuse` get a symmetric default.
Diodes require explicit polarity. pcbdc never infers roles from a reference, value or footprint.

<!-- example: guide-evidence -->
```python
from pcbdc.circuit import connector, diode, encoder, ic, port

REVIEW = 'A. Reviewer 2026-11-23'
EV_MCU = Evidence('Maker', 'MCU-10', 'QFN-10', source='MCU-10 datasheet rev 3: table 2 pinout, table 9 DC levels',
                  reviewed=REVIEW, checked=('pads', 'electrical'), lcsc=('C9001',))
EV_SWITCH = Evidence('Maker', 'LSW-1', 'SOT-23-5', source='LSW-1 datasheet: p.2 pinout, p.4 EN thresholds, p.9 outline',
                     reviewed=REVIEW, checked=('pads', 'electrical', 'mechanical'))
# The fitted RADIO-B borrows the pad map of its sibling RADIO-A; two of its pads are not compared yet.
EV_RADIO = Evidence('Maker', 'RADIO-A', 'LGA-6', source='RADIO-A datasheet rev 2: p.5 pinout, p.9 DC levels',
                    reviewed=REVIEW, checked=('pads', 'electrical', 'mechanical')).also(
    'RADIO-B', source='RADIO-A data; RADIO-B datasheet not obtained', reviewed=REVIEW, checked=('pads',),
    open={'pads': ('5', '6')}, lcsc=('C9002',))

LEVELS = dict(supply='vdd', vih=2.0, vil=0.8, leak_ua=1)
DRIVE = dict(voh=(2.9, 0.004), vol=(0.4, 0.004))
MCU = Part('MCU-10', 'Interop:Quad', range(1, 11), untyped=range(1, 11), device=ic(dict(
    vdd=port(1, 'supply'), gnd=port(2, 'ground'), en_n=port(3, 'tristate', **LEVELS, **DRIVE, i_short=0.05),
    rx=port(4, 'input', **LEVELS), tx=port(5, 'push_pull', **LEVELS, **DRIVE), sense=port(6, 'analog'),
    led=port(7, 'push_pull', **LEVELS, **DRIVE), rx2=port(8, 'input', **LEVELS),
    enc_a=port(9, 'input', **LEVELS, pull=('up', 50e3)), enc_b=port(10, 'input', **LEVELS, pull=('up', 50e3))),
    evidence=EV_MCU))
LOAD_SWITCH = Part('LSW-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(dict(
    vin=port(1, 'supply'), gnd=port(2, 'ground'), en=port(3, 'input', supply='vin', vih=1.2, vil=0.4, leak_ua=1, c_in=5e-12),
    vout=port(4, 'supply')), evidence=EV_SWITCH, height_mm=(1.0, 1.1)))
RADIO = Part('RADIO-B', 'Interop:Quad', range(1, 7), untyped=range(1, 7), device=ic(dict(
    vin=port(1, 'supply'), gnd=port(2, 'ground'), vout=port(3, 'supply'),
    tx=port(4, 'push_pull', supply='vout', voh=(2.8, 0.002), vol=(0.3, 0.002)),
    irq=port(5, 'open_drain', vol=(0.4, 0.003)), rst=port(6, 'input', supply='vout', vih=2.3, vil=1.0)),
    evidence=EV_RADIO))
```

What the evidence fields mean:

- A claim is one of `pads` (the pad map), `electrical` (limits and values) or `mechanical` (height). A claim is
  verified for the part fitted only when the evidence entry for that exact MPN or LCSC code is `reviewed`, lists the
  claim in `checked`, and has none of the pads or properties the check uses in `open`.
- `reviewed` is free text stating who compared the model with `source`, and when, and is set only after that
  comparison. A model copied from a schematic comment or another tool is evidence without `reviewed`, so every row
  that rests on it stays unverified and says so.
- `source` cites the document and pages. Every value in the model comes from it; a value the datasheet does not state
  for the board's conditions is left out rather than interpolated, and the row that needs it names the property.
- `open={'pads': (...)}` keeps pads of a checked claim unresolved. Only rows that use those pads are downgraded, so a
  contract on U3 pad 4 passes while pads 5 and 6 are open.
- `evidence.also(mpn, ...)` claims the same model for a sibling part, with its own review state, and verifies exactly
  the claims that entry lists in `checked`. Here RADIO-B has a reviewed pad map, but its electrical data is borrowed
  from RADIO-A and not checked, so a mode that reads U3's levels is unverified.
- Symmetric two-terminal parts (resistor, link, unpolarised capacitor, crystal, one-pole switch, one-pad test point)
  need no `pads` claim. Their electrical claims still need evidence.

The fitted identity comes from `board.sourcing(ref, manufacturer=, mpn=)` and `board.supplier(ref, lcsc=)`, or in a
report run from the project's `selections.json` (`selections=`, `--selections`). An MPN is never inferred. The
model also carries what the datasheet asks for around the part, such as a capacitor per supply pin; see
[datasheets.md](datasheets.md).

## 2. Declare contracts on a board and inside a component

`board.expect.CONTRACT(...)` declares one registered contract and returns its row id. Expected nets are written from
the design notes and never read back from the part they are checked against.

<!-- example: guide-declare -->
```python
from pcbdc.board import Unknown

CABLE = connector(range(1, 5), evidence=Evidence('Maker', 'CBL-4', 'header', source='CBL-4 drawing', reviewed=REVIEW,
                                                 checked=('pads',)))
KNOB = encoder(1, 2, 3, evidence=Evidence('Maker', 'ENC-1', 'encoder', source='ENC-1 drawing: terminals A, B, C',
                                          reviewed=REVIEW, checked=('pads',)))


def declare(board):
    """What the circuit must do, written from the design notes, never read back from the wiring."""
    n, e = board.nets, board.expect
    board.device('J1', CABLE)                             # parts added with Design.part carry no model of their own
    board.device('TP1', connector((1,)))                  # a one-pad test point: no claim needed
    board.device('ENC1', KNOB)
    e.open_drain_pulldown(device='Q1', control=n['EN_N'], output=n['LOAD_EN'], return_net=n['GND'],
                          reason='load off unless the processor pulls EN_N low')
    e.pull('Q1.g', to=n['3V3'], max_ohm=220e3, reason='gate high, load off, while the processor is in reset')
    e.pull('U2.en', to=n['5V'], min_ohm=4.7e3, max_ohm=47e3)
    e.divider(top=n['VLOAD'], tap=n['SENSE'], bottom=n['GND'], ratio=0.5, tolerance=0.02)
    e.series_element(a='U1.tx', b='J1.2', through=('R7',), min_ohm=22, max_ohm=47)
    e.pin_on('U3.tx', n['RX'], reason='radio transmit pad on the processor RX line')
    e.pin_on('U3.irq', n['IRQ'], cls=Unknown, reason='pad 5 of RADIO-B is not compared with its own datasheet yet')
    e.test_access(n['RST'])
    board.circuit.encoder('knob', 'ENC1', a='U1.enc_a', b='U1.enc_b', common=n['GND'])
    return board
```

- A pin is written `REF.ROLE`, which rests on the pad map (`U3.tx`), or `REF.PAD`, which needs no claim (`J1.2`).
  Parts in `through=`, `avoid=`, `on=` and `off=` are references, and `REF.MEMBER` names one member of an `array`.
- Parameters given as `SUPPLY` or `RETURN` (`return_net=`, `supply=`, `rail=` of `i2c_bus`) make their nets rails of
  the board. Rails are declared, through these, `Net.rail`, `board.rail(...)` or power-tree nets, never matched by name.
- A named contract (`open_drain_pulldown`, `reverse_polarity`, `clamp`, ...) is preferred where one fits, because it
  checks roles, both switch states and the body diode; `path`, `no_path`, `pin_on` and `not_fitted` cover the rest.
- `reverse_polarity(..., backfed=True, guard=REF)` covers a supply line that a charger can hold up; `guard` names the
  p-channel FET that lifts the protection FET's gate, with its levels checked in modes.
- Declarations are validated immediately: an unknown part, net, parameter or choice raises `DesignError`.

Inside a component definition, `c.expect` and `c.device` take the definition's local names: parts by local name and
nets by terminal or inner-net name. Rows land under board references, so two instances never collide (the instance
`LED` gives `circuit:diode-orientation:D_LED`):

<!-- example: guide-component -->
```python
from pcbdc.components import component

EV_LED = Evidence('Maker', 'LED-R', '0603', source='LED-R datasheet: p.1 polarity mark, p.2 VF', reviewed=REVIEW,
                  checked=('pads', 'electrical'))
LED = Part('LED-R', 'Interop:Quad', (1, 2), untyped=(1, 2), device=diode(a=2, k=1, style='led', vf=(1.8, 2.2), evidence=EV_LED))


@component('indicator', terminals=dict(drive='driving pin', gnd='ground'))
def indicator(c):
    """An LED behind its series resistor, lit while the drive pin is high."""
    n = c.nets
    c.add('R', R('680R')).pins(**{'1': n.drive, '2': n.MID})
    c.add('D', LED).pins(**{'2': n.MID, '1': n.gnd})
    c.expect.diode_orientation(device='D', anode='MID', cathode='gnd')
    c.expect.series_element(a='R.1', b='D.a', through=('R',), min_ohm=330, max_ohm=1e3)
```

## 3. Classes: what blocks acceptance

Every declaration takes `cls=`, one of `Hard`, `Soft`, `Conditional` and `Unknown` from `pcbdc.board`. Contracts and
mode expectations default to Hard. `part_evidence`, the baseline row `circuit:part-evidence` and mode preconditions
default to Unknown. A Hard row that is not `pass` is listed in `blocking_requirements` of the board check, whether it
fails or is unverified. A board that accepts an evidence gap for the time being says so with a class and a reason,
as for U3 pad 5 above. There is no `accepted=`: a known conflict stays a failing row, and its class decides whether
it blocks.

## 4. Read the report and close unverified rows

`show(main())` (the helper of the quick start):

<!-- output: guide-rows -->
```text
pass       circuit:open-drain-pulldown:Q1  6 checks hold
...
unverified circuit:pin-on:U3.irq  U3 pad 5: pad map open (RADIO-A data; RADIO-B datasheet not obtained).
...
unverified circuit:mode:reset:preconditions  Mode reset rests on preconditions the hardware cannot show: firmware: EN_N stays released until the supervisor reports power good.
...
unverified circuit:mode:radio:margin:U1.rx  U3: electrical not checked for RADIO-B.
unverified circuit:part-evidence  U3 pad 5: pad map open (RADIO-A data; RADIO-B datasheet not obtained) (affects circuit:pin-on:U3.irq); U3: electrical not checked for RADIO-B (affects circuit:mode:radio:margin:U1.rx)
```

The report, written by `report.write(board, directory)` or `python -m pcbdc.circuit BOARD`, contains the
counts and blocking ids, the wiring each board was evaluated on, one table of rows, the evidence gaps, the conflicts
(failing rows), one section per plug-in (`modes`, `clearances`, `mates`, `maps`), and every row that does not pass
with its checks and the parts it names. The gaps table is the work list, one line per gap with the rows it affects:

<!-- output: guide-gaps -->
```text
| Part | Claim | Gap | Affects |
|---|---|---|---|
| U3 | pads | U3 pad 5: pad map open (RADIO-A data; RADIO-B datasheet not obtained) | `circuit:pin-on:U3.irq` |
| U3 | electrical | U3: electrical not checked for RADIO-B | `circuit:mode:radio:margin:U1.rx` |
```

A gap is closed in its own evidence entry: the document is obtained and compared, the claim is added to `checked` (or
the pads are removed from `open`), and `reviewed` is set. A gap's class is not raised to clean up the report, and no
value is copied from a sibling part. Gaps group by MPN, so one review closes every row of that part (messages:
section 12). `pcbdc check --fail-unchecked` fails a board whose coverage has an `unchecked` area.

## 5. Several boards as a system

A `System` joins board instances at mated contacts. Its expectations name two endpoints and never a contact, so they
hold whatever map lies between:

<!-- example: guide-system -->
```python
from pcbdc.circuit.system import System, straight


def system():
    unit = System('unit')
    core = unit.board('main', main())
    probe = unit.board('probe', sensor())                         # U8: a second sensor, fitted, left unpowered
    unit.cable('cable', core['J1'], probe['J2'], straight(4))     # contact k meets contact k
    e = unit.expect
    e.connects('tx-to-sensor', core.pin('U1.tx'), probe.pin('U9.rx'), max_ohm=100, through=core['R7'])
    e.connects('sensor-to-rx', probe.pin('U9.tx'), core.pin('U1.rx2'))
    e.connects('sensor-supply', probe.pin('U9.vdd'), core.net('3V3'))
    e.not_fed('spare-unpowered', probe.pin('U8.vdd'), reason='second sensor stays off until its firmware exists')
    return unit
```

<!-- output: guide-system -->
```text
pass       system:unit:mate:cable  3 checks hold
pass       system:unit:connects:tx-to-sensor  3 checks hold
...
pass       system:unit:not-fed:spare-unpowered  2 checks hold
```

- `unit.board(name, source, variant=, dnp=, rotated=, mirrored=, design=)`: a source is a Board, a board module
  name, a `Netlist` or a compiled design; `dnp=` leaves parts of this instance unfitted. `unit.unit(name, other)`
  nests a copy of another system (`pair['A']['right']` is a board inside it).
- `mate` (plugged), `cable` and `joint` (pads soldered or pressed together) take connectors of kind `connector` and
  a map: `straight(n)`, `reversed_(n)` (same-side flat cable), `mapping({1: 3, ...})` or `facing(n, flip=)`.
  `facing` derives the pairing from each connector's `order` and the instances' `rotated=180` / `mirrored`, so a
  board turned the other way fails. A stated map on a `mate` (and `joint(..., stated=)`) is compared with the
  orientation model in `system:<name>:mate:<mate>`; a cable decides its own map.
- `connects`, `pin_map`, `isolated`, `pair_polarity` and `not_fed` are described in the reference. `not_fed` passes
  only when no supply rail and no driver of another part can reach the pin. It counts every driver as enabled, so a
  driver that is off in the state of interest is a mode question (section 6). A failing connection names the mate
  and contacts where the two sides part.
- One report covers boards and systems: `python -m pcbdc.circuit --system MODULE[:FUNCTION]`, where the function
  returns a system or a list of boards and systems.

Control maps trace which processor pin reads which control and compare that with a separately stated map. They are
`scan_matrix(name, switches=, drive=, sense=, expect=, diode=)` (sense pins, or `shift_register(*parts, out=)` for a
chain of parallel-in registers whose bit order comes from their device models) and `encoder(name, part, a=, b=,
push=, common=)`, on `board.circuit` or on a system. `export_maps(directory)` writes each map whose row passes as
`<name>-control-map.json` (schema `pcbdc-control-map/1`) and a C header. For the encoder above:

<!-- output: guide-maps -->
```text
/* circuit_docs_main: control map (pcbdc-control-map/1), written by pcbdc.circuit.system from the checked wiring. Do not edit.
...
/* knob: rotary encoder ENC1 */
#define KNOB_A_PAD "9"  /* U1.enc_a */
#define KNOB_B_PAD "10"  /* U1.enc_b */
```

Firmware should include the header rather than restate pads; it carries the netlist digest it was traced on.

## 6. Operating modes

Scenarios (reference section 5a) judge every IC pin a connector reaches, in every state of the outside; begin with them.
A mode states the conditions of one state of the circuit; its expectations are solved on a DC model of the same
graph at every tolerance corner:

<!-- example: guide-modes -->
```python
def modes(board):
    n = board.nets
    reset = board.circuit.mode('reset', reason='processor in reset: EN_N released')
    reset.rail(n['3V3'], 3.3, tol=0.05).rail(n['5V'], 5.0, tol=0.05).rail(n['GND'], 0)
    reset.release('U1.en_n')
    reset.expect.on('Q1')
    reset.expect.level(n['LOAD_EN'], below='vil', of='U2.en', reason='load switch off in reset')
    reset.assume('firmware', 'EN_N stays released until the supervisor reports power good')

    run = board.circuit.mode('run', reason='processor drives EN_N low: load on')
    run.rail(n['3V3'], 3.3, tol=0.05).rail(n['5V'], 5.0, tol=0.05).rail(n['GND'], 0)
    run.drive('U1.en_n', 'low')
    run.expect.off('Q1')
    run.expect.level(n['LOAD_EN'], above='vih', of='U2.en')
    run.expect.rise(n['LOAD_EN'], within_s=20e-6, to='vih', of='U2.en', reason='load on within 20 us')

    radio = board.circuit.mode('radio', reason='radio powered, its regulator up')
    radio.rail(n['3V3'], 3.3, tol=0.05).rail(n['GND'], 0).rail('U3.vout', 3.3, tol=0.03)   # a pad without a net
    radio.drive('U3.tx', 'high')
    radio.expect.margin('U1.rx', high=0.4)
    return board
```

- Conditions: `rail(net, volts, tol=)` (relative tolerance); `drive(pin, 'high' | 'low')` for push-pull, tristate
  or open-drain ports; `release(pin)` (leakage up to `leak_ua`, plus the port's `pull`); `state(ref, 'on' | 'off'
  | 'open' | 'closed')` for a switch, or a transistor not to be solved; `assume(kind, text)` for what hardware
  cannot show (one Unknown row per mode). A driver port the mode does not state is a gap, not a guess.
- `rail('U3.vout', 3.3)` states the level of a device's own supply pad that the board leaves without a net, such as a
  module's internal regulator. Ports whose `supply=` names that pad then solve, and no board rail is created. Stated
  by role, the rows rest on that role's pad claim.
- Expectations: `level(net, above=, below=, of=)` (volts, or `'vih'` / `'vil'` of a port), `margin(pin, low=,
  high=)` (volts beyond the receiver's VIL / VIH), `contention(net, max_ma=)`, `current(ref, min_ma=, max_ma=)`,
  `on(ref)`, `off(ref)`, `ratings(ref)` (a FET's |Vgs| and |Vds| within `vgs_max` and `vds_max` at every corner).
  Edge times: `rise`, `fall` (from `start=` or the lowest / highest rail) and `settles(net,
  within_s=, to=, after=OTHER_MODE)`; `capacitance(net, farads)` adds what no part states (traces, a cable).
- Edge times are a first-order RC estimate: the resistance the net sees in the settled state times every capacitance
  on the net (`coss`, `ciss` or `qg` of FETs, `c_in` of ports, `cj` of diodes, capacitors), as the row says. A
  missing capacitance leaves the row unverified and names the property.
- Contention is an upper bound only when every driver states `i_short`. With `voh` / `vol` alone it is a lower bound,
  and a figure within the limit is unverified.

The report's `modes` section lists each expectation with its solved value:

<!-- output: guide-modes -->
```text
| mode | expectation | row | status | solved |
|---|---|---|---|---|
| reset | on | circuit:mode:reset:on:Q1 | pass | on |
| reset | level | circuit:mode:reset:level:LOAD_EN | pass | 0.001..0.002 V |
...
| run | rise | circuit:mode:run:rise:LOAD_EN | pass | 87.57 ns |
| radio | margin | circuit:mode:radio:margin:U1.rx | unverified | 3.201..3.399 V |
```

Without R2 the reset rows fail ("EN_N floats (it controls Q1)") although every terminal contract passes; Vgs
between `vgs_th` minimum and `vgs_on` is unverified, not a pass.

Modes give DC, and edge times only as a first-order estimate. For time and frequency, declare an analysis on a mode
(`board.circuit.transient(..., mode=reset)`, `board.circuit.ac(...)`): its expectations are simulated with ngspice
by `pcbdc sim BOARD` and need SPICE models with evidence for the junctions involved
([../simulation.md](../simulation.md); names in [reference.md](reference.md), section 18).

### Supplies, chargers and their enable pins

A regulator or charger is checked against an envelope stated from the design notes. `switching_supply_range`
computes the output from the divider actually on the feedback pin (reference and resistor tolerances included) and
checks it, the input range, the topology, duty and on-time limits and the load; `charge_limits` computes the charge
current from the resistor on the programming pad (I = `prog_k` / R) and checks it, the regulation voltage and the
temperature sensing against what the pack allows (`battery(...)`, with the pack's own evidence):

<!-- example: guide-supplies -->
```python
def declare_supplies(board):
    n, e = board.nets, board.expect
    board.device('U5', switching_supply(
        topology='buck', vin=1, gnd=2, sw=3, fb=4, en=5, vref_v=0.6, vref_tol=0.015, input_min_v=2.7,
        input_max_v=5.5, current_max_a=1.0, headroom_v=0.4, frequency_hz=(1.2e6, 1.8e6), on_time_min_s=80e-9,
        enable_on_v=1.2, enable_off_v=0.4, uvlo_max_v=2.6, evidence=EV_BUCK))
    board.device('U6', charger(vin=1, bat=2, gnd=3, prog=4, ts=5, prog_k=1000.0, prog_tol=0.1, regulation_v=4.2,
                               regulation_tol=0.0075, evidence=EV_CHG))    # I = 1000 V / R within 10 %
    board.device('RT1', thermistor(r25=10e3, beta=3435, tol=0.01, source='NTC-1 datasheet p.2'))
    pack = battery(charge_voltage_max_v=4.25, charge_current_max_a=0.5, temperature_c=(0, 45), evidence=EV_PACK)
    e.switching_supply_range(device='U5', input=n['VBAT'], output=n['3V3'], return_net=n['GND'], input_min_v=3.0,
                             input_max_v=4.25, required_min_v=3.2, required_max_v=3.45, load_a=0.4)
    e.charge_limits(device='U6', supply=n['VBUS'], battery=n['VBAT'], return_net=n['GND'], pack=pack)
    return board
```

<!-- output: guide-supplies -->
```text
fail       circuit:switching-supply-range:U5  U5: a buck cannot deliver 3.4235 V from a VIN minimum of 3 V.
pass       circuit:charge-limits:U6  Pack PACK-1 limits ... R12 (2.4 kohm, 1%) programs 371.3 mA..463 mA, within the pack limit 500 mA. U6 ts senses RT1. ...
```

The buck fails on purpose: a cell at 3.0 V cannot give 3.3 V through a buck, whereas a buck-boost, or a cut-off of at
least 3.82 V (highest output plus `headroom_v`), passes. A bound the datasheet does not guarantee stays unverified,
and loop stability, ripple and thermal behaviour are not inferred. A register-programmed charger is unverified until
its power-up default is stated, and a `ts` pad held by fixed resistors fails as tied off. An `en` pad driven from a
net is checked in a mode with `m.expect.enabled('U5')`, or `on=False` for off.

### The first-power-on sheet

`pcbdc circuit BOARD --bringup DIR` writes `first-power-on.md` and `.json` for the bench: failing rows first ("Do not
power before resolving"), then per mode its setup and what to measure, with probe pads, the solved range and an empty
"Measured" column, and last every unverified row as a checklist. A figure appears only where a decided row solved it
on verified part data; otherwise the line reads "not established: measure and record". The sheet judges nothing, gives
no input current and is not a production acceptance ([reference.md](reference.md) section 11).

## 7. Height under a clearance region

<!-- example: guide-clearance -->
```python
def clearance(board):
    board.circuit.clearance('lid', rect=(34, 0, 42, 10), side='F', max_height_mm=1.2, reason='parts under the lid rib')
```

Every fitted part on that side that can lie in the region is checked, located by its fixed position, the bounds of its
placement domain, or anywhere when the source does not fix it. The height is the device's `height_mm` maximum with a
verified `mechanical` claim, else `board.geometry(...)`. A part over the limit fails whatever the evidence, and a part
without a height is unverified. `allow={ref: mm}` grants one part another limit. A compiled design adds courtyard
outlines and placed poses.

## 8. What-if substitution

When stock forces another part, a what-if substitution shows what changes:

<!-- example: guide-whatif -->
```python
from pcbdc.circuit.options import Substitute

EV_NFET3 = Evidence('Other', 'NFET-3', 'SOT-23', source='NFET-3 datasheet rev A: p.1 pinning, p.3 characteristics',
                    reviewed=REVIEW, checked=('pads', 'electrical'), lcsc=('C9003',))
PARTS = {'NFET-3': Substitute(nmos(g=1, s=2, d=3, vgs_th=(1.5, 3.0), vgs_on=4.5, rds_on=2.0, coss=60e-12, evidence=EV_NFET3),
                              footprint='Interop:Bus3')}
```

`report.collect(main(), substitute={'Q1': PARTS['NFET-3']})` evaluates the board as fitted and substituted, and
leads with the rows that change:

<!-- output: guide-whatif -->
```text
| Key | Fitted | Footprint | Model |
|---|---|---|---|
| `Q1` | NFET-3 (C9003) | Interop:Bus3 | nmos |

4 of 20 rows change status or figures.

| Row | Before | After | Reason |
|---|---|---|---|
| `circuit:mode:reset:on:Q1` | pass (on) | **unverified (not solved)** | Q1: Vgs 3.3 V lies between the threshold minimum 1.5 V and vgs_on 4.5 V: neither off nor fully on |
| `circuit:mode:reset:level:LOAD_EN` | pass (0.001..0.002 V) | **unverified (not solved)** | Q1: Vgs 3.3 V lies between the threshold minimum 1.5 V and vgs_on 4.5 V: neither off nor fully on |
| `circuit:mode:run:rise:LOAD_EN` | pass (87.57 ns; farads 3e-11) | pass (189.7 ns; farads 6.5e-11) | ... |
| `circuit:substitute:Q1` | absent | pass | Q1: NFET-3 (C9003) in place of NFET-1 |
```

The candidate is not stated fully on at 3.3 V gate drive. A substitute is a `Substitute`, a library `Part` or a bare
`Device`; its row `circuit:substitute:<REF>` fails on another footprint or on pads the land pattern lacks, and nothing
is re-derived for it. From the shell:

<!-- command: guide-whatif-cli -->
```sh
python -m pcbdc.circuit circuit_docs_fixture --parts circuit_docs_fixture:PARTS --substitute Q1=NFET-3 -o reports
```

## 9. A routed board, or a new revision

A new board revision declares its devices and contracts in its source, as above. A board that was compiled and
routed before it declared anything adopts them through an overlay applied to what `build()` returns, so its
source hashes and routed outputs stay as they are; the rows are evaluated with the overlay's declarations on the
pads of the routed design, after its pin swaps:

<!-- example: guide-overlay -->
```python
from pcbdc import circuit


def overlay(board):
    """Declarations added to a board that was compiled and routed before they existed."""
    board.expect.pull('Q1.d', to=board.nets['3V3'], min_ohm=4.7e3, max_ohm=47e3, reason='load off by default')
    return board


def adopted(design):
    """The rows of the declarations of today's source, evaluated on the pads of the routed design."""
    return circuit.findings(overlay(build()), design=design)
```

`design` is the compiled design, its `design.json` or its bundle directory. A report takes it with
`report.write(board, directory, designs={board.name: design})`, and its wiring table lists what the design changed
against the source (here a routing run swapped R1's pads):

<!-- output: guide-wiring -->
```text
| Board | Variant | Evaluated on | Netlist sha256 | Against the board source |
|---|---|---|---|---|
| circuit_docs_fixture | - | compiled design (swapped; ...) | ... | 2 pads on another net than in the source: R1.1, R1.2 |
```

The design belongs with the project's retained inputs, since run directories are disposable. `python -m pcbdc.circuit
BOARD --design PATH` does the same for a board whose `build()` already declares.

## 10. Mutation tests with `flips`

A circuit test changes the evaluation input (the netlist with its devices, or a system) and asserts which row
changes, to what, in which words, and that nothing else changes:

<!-- example: guide-flips -->
```python
from pcbdc.circuit.testing import flips, swap_pads, rewire
from pcbdc.circuit.system import on


class Mutations(unittest.TestCase):
    def test_exchanged_drain_and_source_fail(self):
        flips(self, FIXTURE.build, swap_pads('Q1', '2', '3'), 'circuit:open-drain-pulldown:Q1',
              to='fail', says=('drain and source are exchanged', 'body diode'))

    def test_a_fed_spare_sensor_fails(self):
        flips(self, FIXTURE.system, on('probe', rewire('U8.1', 'S_VDD')), 'system:unit:not-fed:spare-unpowered',
              to='fail', says=('U8',))
```

`flips(case, build, mutation, id, to=, says=(), also=(), variant=None)` requires the row to pass first, and `also`
lists every other row expected to change (the baseline row changes with every new gap). Mutations are `swap_pads`,
`rewire`, `set_value`, `remove`, `fit`, `refit`, `strip_evidence` and `model` (`pcbdc.circuit.testing`); `reverse_map`,
`move_joint`, `reorient` and `on` (systems); `clearance.move`, `to_side`, `package`; and `whatif.substitute(...)`. One
mutation per check that matters is enough: exchanged terminals, a gate elsewhere, a removed bias resistor.

## 11. Boards configured after assembly

A board is often delivered in one state and set up by hand: solder bridges closed or cut, links or DIP switches
set, a part soldered to an empty land. Model each of those parts (`board.device('SJ_A', jumper(default='open'))`, a
bridge closed in copper is `default='closed'`; `board.device('J_NTC', land(1, 2))`), then declare each build option.
The driving case, `tests/project/designs/circuit_option_fixture.py`: a charger reads TS, a divider from REGN, against
thresholds that are shares of REGN (`port(..., thresholds=dict(cold=(0.73, 0.735, 0.74), ...))`); bridges add
resistors, and a 10k NTC goes on J_NTC (`NTC_B3435 = Substitute(thermistor(r25=10e3, beta=3435, ...), value=...)`):

<!-- example: options-declare -->
```python
def options(board):
    n, option = board.nets, board.circuit.option
    option('as-delivered', reason='no bridge closed, nothing on J_NTC: TS reads cold until the board is configured')
    option('no-thermistor', closed='SJ_FIX', reason='fixed 10k from TS: the charger always sees a normal temperature')
    option('ntc-b3435', attach={'J_NTC': NTC_B3435}, reason='10k B3435 NTC soldered to J_NTC')
    option('ntc-b3950', closed=('SJ_A', 'SJ_B'), attach={'J_NTC': NTC_B3950}, reason='10k B3950 NTC with its divider')
    option('b3950-bridges-b3435-part', closed=('SJ_A', 'SJ_B'), attach={'J_NTC': NTC_B3435}, forbidden='hot cutoff moves to 65 °C')
    option('fixed-with-ntc', closed='SJ_FIX', attach={'J_NTC': NTC_B3435}, forbidden='the thermistor no longer sets the window')
    board.circuit.exclusive('SJ_FIX', 'J_NTC', reason='the fixed resistor replaces the thermistor')

    ts = reading(n['TS'], of='U1.ts', cold=('cold', None), normal=('warm', 'cold'), warm=('hot', 'warm'), hot=(None, 'hot'))
    charge = board.circuit.mode('charge', reason='charger on: TS against shares of REGN').rail(n['REGN'], 5.0).rail(n['GND'], 0)
    at = (-8, 5, 40, 50, 66)            # °C
    charge.expect.points('delivered', reads=ts, vary='temperature_c', at=dict.fromkeys(at, 'cold'), options='as-delivered')
    charge.expect.points('fixed', reads=ts, vary='temperature_c', at=dict.fromkeys(at, 'normal'), options='no-thermistor')
    charge.expect.points('ntc', reads=ts, vary='temperature_c', at=dict(zip(at, ('cold', 'normal', 'normal', 'warm', 'hot'))), options=NTC)
    charge.expect.crossings('ntc', reads=ts, vary='temperature_c', within=dict(cold=(-5, 5), warm=(40, 50), hot=(55, 63)), options=NTC)
    board.expect.divider(top=n['REGN'], tap=n['TS'], bottom=n['GND'], ratio=0.841, options='as-delivered')
    board.expect.divider(top=n['REGN'], tap=n['TS'], bottom=n['GND'], ratio=0.589, options='no-thermistor')
    return board
```

The report's `points` section is the truth table: per temperature and option the band TS reads and its margin to
the nearest threshold edge at the worst tolerance corner (resistors, NTC r25 and B value, threshold tolerances):

<!-- output: guide-points -->
```text
| at | as-delivered | no-thermistor | ntc-b3435 | ntc-b3950 | b3950-bridges-b3435-part (forbidden) | fixed-with-ntc (forbidden) |
|---|---|---|---|---|---|---|
| temperature_c -8 | cold +9.8 % | normal +13.1 % | cold +1.8 % | cold +1.4 % | cold +0.3 % | normal -19.6 % FAIL, expected cold |
| temperature_c 5 | cold +9.8 % | normal +13.1 % | normal +1.6 % | normal +1.1 % | normal +2.2 % | normal +6.2 % |
| temperature_c 40 | cold +9.8 % | normal +13.1 % | normal +2.3 % | normal +3.0 % | normal +4.6 % | warm -7.1 % FAIL, expected normal |
| temperature_c 50 | cold +9.8 % | normal +13.1 % | warm +2.5 % | warm +2.4 % | warm -0.3 % FAIL | hot -1.4 % FAIL, expected warm |
| temperature_c 66 | cold +9.8 % | normal +13.1 % | hot +2.4 % | hot +3.4 % | hot -0.6 % FAIL | hot +6.6 % |
```

- Every declaration is evaluated in every option; `as-delivered` always exists, with every jumper in its default state
  and nothing attached. Per row id the worst non-forbidden option counts, as for population variants, and the reason
  names it while `evidence['options']` holds each option's status and figures. `options=` scopes a declaration or a
  whole mode, and the default id of a scoped declaration ends in `@option`.
- `option(name, closed=, open=, fit=, unfit=, attach={land or (net, net): part}, variant=, forbidden=)`. A forbidden
  option is evaluated anyway: its row `circuit:option:<name>` (class Unknown) is the hazard to label on the
  silkscreen and states what fails there (`crossings` gives hot 64.9 °C, 63..67 at the corners). `exclusive(...)`
  fails while an option that is not forbidden meets two of its conditions; `options.sweep(board, jumpers, attach=)`
  reports every combination, declared or not.
- `points` and `crossings` are two views of one reading: the band at chosen values of a condition, or the values
  where it crosses each threshold (here cold -0.7, warm 44.8, hot 60.2 °C nominal for B3435). A point passes only
  when every corner lies inside the band against the whole tolerance of its thresholds; one that straddles fails.
- Conditions are open: `m.condition(temperature_c=45, light_lux=200)`; unstated, temperature_c is 25 °C. Any device
  property can be a behaviour of them: `thermistor(...)` is `resistor(ohms=beta(...))` or `table(...)`; also
  `diode(vf=linear(0.65, -2e-3, spread=0.05))`, `resistor(ohms=table({1: 200e3, 100: 6e3}, depends='light_lux'))`,
  `tempco(...)`, `behaviour(fn, depends=, at=)`. The row says what it rests on ("B-value estimate", "datasheet table").
- The netlist keeps the nets a jumper joins apart; closed, the jumper is a 0 ohm element of the graph. The compiler
  and router route the two nets separately unless the bridge is declared with `Board.net_tie`, so a bridge closed in
  copper joins them only inside its footprint, and the exported KiCad checks judge that copper.
  Tests change an option with `testing.option(name, closed=..., attach={})`.

## 12. Common unverified messages

| Message (as the row says it) | Remedy |
|---|---|
| `Q1 has no device model: declare board.device('Q1', nmos(...))` | Model the part (library `Part(device=)` or `board.device`) |
| `Q1: no fitted part declared: state it with board.sourcing('Q1', manufacturer=..., mpn=...)` | Declare the fitted part, or report with `selections=` |
| `Q1: fitted NFET-9; evidence is for NFET-1: re-review pads, electrical, mechanical, or claim the model for the fitted part with evidence.also(...)` | Review the fitted part's datasheet; add an `also()` entry with what you checked |
| `Q1: the device model has no evidence: give the device evidence=Evidence(...) for the part fitted` | Cite the source of the model |
| `Q1: evidence for NFET-1 is not reviewed` | Compare the model with the source, then set `reviewed` |
| `Q1: pads not checked for NFET-1` | Compare the pad map, then add `'pads'` to `checked` |
| `U3 pad 5: pad map open (RADIO-A data; RADIO-B datasheet not obtained)` | Obtain the part's own datasheet; resolve the pads in `open` |
| `U3: electrical not checked for RADIO-B` | Borrowed data covers only what the `also()` entry checked: check the limits for the fitted part |
| `R2: resistance is not known: state ohms= in its device model` | The value does not parse: give `resistor(ohms=)` |
| `Q1: Vgs 3.3 V lies between the threshold minimum 1.5 V and vgs_on 4.5 V: neither off nor fully on` | Raise the gate drive, fit a part with a lower `vgs_on`, or state `rds_on` at the drive in use, from the datasheet |
| `U2.en: c_in is not stated: state c_in= in port(...) of the device model of U2` | State the property from the datasheet, or `m.capacitance(net, farads)` for what no part states |
| `U2 (at (38, 6), origin only) can lie in lid and has no height` | `height_mm=` with mechanical evidence, or `board.geometry(ref, PackageGeometry(height_mm=))` |
| `Mode reset rests on preconditions the hardware cannot show` | Nothing in hardware: the row (class Unknown) records the assumption |

Two further messages: "U7 is unmodelled and touches both sides (A, B): model it ... or name it in avoid=" comes from a
"cannot conduct" check across the whole graph; the remedy is `ic(ports)`, which does not conduct, or a declared bypass
in `avoid=`. "N quantities with a spread reach ...: more than 12 (2**12 corners) are not solved" comes from a mode;
the remedy is a node in between stated as a rail of the mode.
