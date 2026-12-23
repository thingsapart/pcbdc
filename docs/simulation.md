# Simulation: `pcbdc sim`, trace impedance and layout parasitics

The first simulation uses ideal connections. After routing, the same checks can run again with the
resistance, inductance and capacitance of the actual traces.

| Check | Measurement | Inputs | Command or stage |
|---|---|---|---|
| 1. Netlist simulation | Transient and frequency response with ideal wires | ngspice and models for diodes, transistors and ICs | `pcbdc sim BOARD` |
| 2. Trace impedance | Impedance for a given layer, trace width and pair spacing | Layer thicknesses and permittivity from the stackup | Compiler for declared widths, KiCad check for routed widths |
| 3. Layout simulation | Circuit response with parasitics from routed copper | Saved board, KiCad and ngspice | `pcbdc sim BOARD --layout PATH` or a run with `layout_sim` |

[Level 2](#level-2-trace-impedance-from-the-cross-section) can determine trace width before routing without
a simulator. [Level 3](#level-3-spice-with-layout-parasitics) reports the results for the routed board
separately from the netlist results. Each report identifies the limits of its model. These checks do
not replace a field solver.

## Level 1: SPICE on the netlist

`pcbdc sim BOARD` checks what a circuit must do over time or over frequency: a latch that holds after the button
is released, a rail that never overshoots, a filter whose corner lies where it should, a supply whose impedance
stays low. The expectation is declared with an operating mode of the board. pcbdc writes the circuit as a SPICE
deck, runs ngspice on it as an outside program, measures the expectation at every corner and reports it as a row:
pass, fail, or unverified with the reason. Code: `python/pcbdc/circuit/analyses.py` (what a board declares),
`python/pcbdc/sim/spice.py` (decks, ngspice, measurements, verdicts); tests `tests/test_sim_spice.py`, the example
below `tests/project/designs/circuit_latch_sim.py`.

Simulation is opt-in. Boards without analyses compile exactly as before, and compiling, `pcbdc check`, placement
and routing never start a simulator. Compiling and `pcbdc check` report the stored verdict of each expectation, or an
unverified row that names the command to run.

### Scope

Simulation answers questions the static checks cannot: a DC mode ([circuit/guide.md](circuit/guide.md)) knows the
voltages once everything has settled, and a contract knows how parts are wired; neither knows whether the hold node
rises before the button is released, or how far a resonance peaks. A simulation does.

It is not a guarantee. It checks declared expectations on models, and a simulation is exactly as good as its
models. A diode or MOSFET model that nobody compared with the datasheet says nothing about the fitted part, so
such a model never makes a row pass: the row is unverified and names the model to review. This level works on the
netlist, before layout, and knows nothing of traces: every net is one ideal node.

### Installing and locating ngspice

Where KiCad is installed there is nothing to install: KiCad ships ngspice as a shared library, and pcbdc drives it
(`/Applications/KiCad/KiCad.app/Contents/Frameworks/libngspice.0.dylib` on macOS; Linux KiCad packages depend on
the system's `libngspice.so.0`). pcbdc looks, in this order, at

1. `PCBDC_NGSPICE`: the path of an `ngspice` program or of a `libngspice` library;
2. the `ngspice` program on `PATH` (`brew install ngspice`, `apt install ngspice`);
3. KiCad's library and the usual system library locations.

Either way ngspice runs in a separate process with a time limit, so a crash or a hang in it cannot take pcbdc
down, and its licence stays its own. The solver's way, path and version are recorded in every result.

### Declaring a transient

The example is a soft-power latch: a p-channel switch Q1 from the battery VBAT to the load VOUT, its gate GATE
held high by R1; the button SW1 pulls the gate down, VOUT charges HOLD through R2 into C1, and Q2 then keeps the
gate low after the button is released.

```python
from pcbdc.circuit import ideal, nmos, pmos, spice_model, with_model

PFET_CARD = '.model PFET_TEXTBOOK PMOS(LEVEL=1 VTO=-1.5 KP=20 LAMBDA=0.01)'
PFET = Part('PFET-L', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=with_model(
    pmos(g=1, s=2, d=3, vgs_th=(1.0, 2.0), vgs_on=3.0, rds_on=0.05, evidence=EV_PFET),
    spice_model(PFET_CARD, source='maker model rev B, from the product page', reviewed='A. Reviewer')))
NFET = Part('NFET-L', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=with_model(
    nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.0), vgs_on=3.0, rds_on=2.0, evidence=EV_NFET),
    ideal('only its threshold matters: it pulls a 100k gate pull-up low')))

def build():
    ...                                                           # parts and nets as usual
    board.device('C1', capacitor(tol=0.1, derating=0.2))          # corners: 10 % tolerance, 20 % lost at bias
    on = board.circuit.mode('on', reason='battery in').rail(n['VBAT'], 3.7, tol=0.1).rail(n['GND'], 0)
    t = board.circuit.transient('latch', mode=on, stop_s=0.2, step_s=1e-4, start='zero')
    t.pulse('SW1', at_s=0.01, for_s=0.05)                         # the button, held for 50 ms
    t.expect.reaches(n['VOUT'], 3.0, within_s=0.01, after_s=0.01, reason='the load is up while the button is held')
    t.expect.above(n['VOUT'], 3.0, after_s=0.1, reason='stays on after the button is released')
    t.expect.settles(n['HOLD'], band=(3.0, 4.2), by_s=0.1)
    t.expect.value(n['GATE'], at_s=0.005, between=(3.0, 4.2), reason='off before the button is pressed')
    return board
```

The mode gives the conditions at time 0: its rails, driven and released pins, switch states. The stimuli change
them: `t.state(ref, 'closed', at_s=)` for a switch, `t.drive(pin, 'high', at_s=)` for a pin of a part without a
model, `t.rail(net, volts, at_s=, rise_s=, from_v=)` for a rail that moves (a power-up: `from_v=0, at_s=0`), and
`t.pulse(ref or pin, at_s=, for_s=)` there and back. `t.load(net or pin, amps=, to_a=, at_s=, rise_s=, for_s=,
reference=)` draws a current from a net (or, on routed copper, from one pad) into `reference` (default: the common
return of the rails): constant with `amps` alone, a step to `to_a` reached `rise_s` after `at_s`, or a pulse that
comes back to `amps` after `for_s`. A load step on a supply is the way to write a droop expectation:

```python
t = board.circuit.transient('load-step', mode=on, stop_s=2e-3, step_s=1e-7)
t.load(n['3V3'], amps=0.01, to_a=0.3, at_s=1e-3, rise_s=1e-6, reference=n['GND'])   # 10 mA to 300 mA in 1 us
t.expect.above(n['3V3'], 3.2, after_s=1e-3, reason='droop at most 100 mV on the load step')
```

An AC analysis takes `load(net, amps=)` too, constant only: it sets the operating point the sweep is made around
(the small-signal source itself is `ac(..., inject=)`). `start='zero'` begins with every capacitor empty (here: a
bistable circuit has two DC solutions, and a battery just connected has empty capacitors); the default starts from
the mode's DC solution. Expectations: `below`, `above`, `reaches`, `settles`, `value`. Every expectation takes
`id=`, `cls=` (default `'hard'`) and `reason=`, and its row is `circuit:sim:<analysis>:<expectation>:<net>`.

```text
$ pcbdc sim circuit_latch_sim
PASS       circuit:sim:latch:reaches:VOUT  VOUT reaches 3 V within 10 ms at 9 corners: measured 597.6 ns..1.232 us; Q2 is simulated as an ideal approximation (...)
PASS       circuit:sim:latch:above:VOUT  VOUT stays above 3 V after 100 ms at 9 corners: measured 3.33 V..4.07 V; ...
PASS       circuit:sim:latch:settles:HOLD  HOLD settles within 3.0..4.2 V by 100 ms at 9 corners: measured 21.99 ms..33.12 ms; ...
FAIL       circuit:sim:latch:below:VOUT  VOUT stays below 3.45 V: at most 4.078 V at corner all high.
PASS       circuit:sim:latch:value:GATE  GATE lies within 3.0..4.2 V at 5 ms at 9 corners: measured 3.33 V..4.07 V; ...
5 expectations: 4 pass, 1 fail, 0 unverified
```

### Declaring an AC analysis

An AC analysis sweeps a small signal around the mode's DC solution. `drive=` puts a 1 V source on a net (at 0 V
DC unless the net is a rail of the mode), so gains are relative to it; `inject=` pushes 1 A into a net, so the
voltage there is its impedance:

```python
f = board.circuit.ac('filter', mode=on, drive=n['IN'], start_hz=10, stop_hz=1e6)   # 20 points per decade
f.expect.corner(n['LP'], within_hz=(950, 1050), reason='1 / (2 pi R C) = 1001 Hz')
f.expect.gain(n['LP'], at_hz=1e4, min_db=-20.5, max_db=-19.5)
f.expect.phase(n['LP'], at_hz=1001, min_deg=-46, max_deg=-44)

z = board.circuit.ac('pdn', mode=on, inject=n['3V3'], start_hz=1e3, stop_hz=1e8)
z.source_impedance(n['3V3'], ohms=0.02, henries=5e-9)          # the regulator is no ideal source here
z.expect.impedance(max_ohm=0.1, band=(1e4, 1e7), reason='decoupling target')
```

`gain` and `impedance` take `at_hz=` or `band=`; `corner` is the first frequency at which the gain has moved
`drop_db` (default 3) from its value at `start_hz`.

#### Impedance at a supply pin

The impedance seen by a supply pin is the usual way to judge decoupling. `supply_impedance` declares it from three
facts: the pin asked about, the pin where the supply enters (a regulator's output or a connector pin) with the
source's output impedance, and the return.

```python
z = board.circuit.supply_impedance('iovdd', at='U1.42', source='U5.3', volts=3.3, ground=n['GND'],
                                   ohms=0.02, henries=5e-9, start_hz=1e5, stop_hz=1e8)
z.expect.impedance(max_ohm=0.5, band=(1e5, 1e8), reason='50 mV over a 100 mA step')
```

It declares a mode named like the analysis (`source` at `volts`, `ground` at 0 V), injects 1 A at `at` and puts
the source impedance behind `source`. What belongs to the deck: a rail of the mode is normally an ideal node, so a
part across two rails changes nothing and is left out, and the search for parts ends at the rails. A rail with a
source impedance is no ideal node: everything on it that conducts or stores is written, the capacitors to the
return with their ESR and ESL, series ferrites and resistors and the capacitors behind them (followed even onto a
filtered rail the mode does not state), with the source behind its impedance. A branch that leads nowhere, such as
a pull-up to a signal whose other parts are not simulated, is left out. On the netlist the whole rail is one node,
so every capacitor sits in parallel with the source at the pin, and the row says so (`3V3: on the netlist its 26
capacitors (...) and its source sit in parallel at one node`); a 1 uF capacitor 30 mm away counts as much as one
at the pin. That is the question the netlist can answer: whether the capacitors and their parasitics are enough at
all. Where they sit is the layout's question ([level 3](#level-3-spice-with-layout-parasitics), and
[budgets](#before-layout-budgets) before there is a layout).

### Models and evidence

A SPICE model is a fact about the part, like its pad map, and is held the same way: `spice_model(text or file=,
source=, reviewed=, pins=, valid=)` stores the text of one `.model` card or `.subckt`, its SHA-256, the document it
is from, who compared it with the datasheet, and the range its source states it valid in. A file is read from the
project's assets directory. `with_model(device, model)` attaches it to a device; the model then travels with the
part library and into the compiled design.

| Part | Needs |
|---|---|
| resistor, capacitor, inductor (`link(henries=)`), jumper, switch | nothing: the value of the part, its tolerance where declared |
| capacitor with parasitics | `capacitor(esr_ohms=, esl_henries=)` or `srf_hz=` in place of the inductance: written as C, L and R in series; their values rest on the capacitor's evidence (electrical claim) |
| diode, MOSFET, BJT | a SPICE model, or `ideal(reason)`: an approximation built from the device's own stated data (a junction from `vf`, a level-1 MOSFET from `vgs_th`, `vgs_on`, `rds_on`), named in every row it affects |
| integrated circuit | a `.subckt` model with `pins=`; without one it is not simulated and its pins take the states the mode gives them: driven (through the resistance its `voh` or `vol` states), released (with its internal pull), or a rail |

The rules: a model with an empty `reviewed` leaves the row unverified; so does a mode outside the model's `valid`
temperature range, a part that needs a model and has none, and a pin of a part without a model whose state the
analysis depends on and the mode does not give. A failing measurement stays failing whatever the evidence. An IC
without a model draws no supply current in the simulation, and released pins leak nothing; where that matters,
give it a model.

A capacitor without `esr_ohms`, `esl_henries` or `srf_hz` is ideal: its impedance keeps falling with frequency.
That is why an impedance expectation can pass in simulation and miss on the bench: above its self-resonance a real
ceramic capacitor is an inductor of about 0.3 to 1 nH (0402 and 0603 packages), and its ESR sets the floor. Every
`impedance` row says which capacitors it treated as ideal, in its notes and its reason. State the parasitics from
the maker's impedance curve or model for the capacitors that carry the decision; `srf_hz` gives the inductance as
1 / ((2 pi srf)^2 C) at the nominal capacitance.

Models in pcbdc's own tests are textbook parameter sets written for the tests. A hardware project keeps the
vendors' model files among its assets, with the source of each.

### Corners

The corners come from the board, not from guesses: each rail's tolerance in the mode (it scales every level the
rail takes), each resistor's `tol`, and each capacitor's `tol` and `derating` (`capacitor(tol=0.1, derating=0.4)`;
its low end is `farads (1 - tol) (1 - derating)`). A thermistor's spread at the mode's temperature counts too.
pcbdc runs the nominal corner, each spread quantity at its low and at its high end alone, then all low and all high:
`2 n + 3` decks for `n` quantities. More than 41 decks (19 quantities) would be too many to run on every change:
then only nominal, all low and all high run, and the row's notes say so. This is not a full factorial search; in a
strongly nonlinear circuit the worst case can lie between corners.

### Reading the rows

| Status | Says |
|---|---|
| `pass` | the expectation holds at every corner; the reason gives the measured range and names every approximation |
| `fail` | the corner that fails worst and what was measured there, against the limit |
| `unverified` | why nothing can be said: not simulated for this content (run `pcbdc sim BOARD`), ngspice not found, a model missing or not reviewed, a pin state the mode does not give, the numerics check moved, ngspice did not finish |

The evidence of a row holds a table of every corner (measured, refined, status, slack), the notes of the deck, and
the solver. `pcbdc sim` prints one line per expectation and exits with status 1 when a hard row does not pass;
`--analysis NAME` runs one analysis, `--json` prints the rows. After `pcbdc sim`, the circuit report
(`pcbdc circuit BOARD`) and the compiled design carry the stored verdict of each expectation for the current
content; a change to the netlist, a part, a model or the declaration makes it unverified again until the next
`pcbdc sim`.

### The numerics check and the cache

Numbers from a simulator are checked, not trusted. Every deck runs twice: as declared and with a ten times finer
time step (AC: four times the points per decade and a tighter relative tolerance). If a measurement moves by more
than a quarter of its slack (its distance from the limit), or the verdict changes, the row is unverified and says
to declare a smaller `step_s` or more `points`.

Results are cached by content: the deck text (which holds every model's text), the solver's way, path, version and
size, and the settings (`spice.SETTINGS`). A cached result is reused silently; the row's evidence counts how many
(`reused`). Where they are kept: [formats.md](formats.md), "Simulation results".

## Level 2: trace impedance from the cross-section

A USB pair needs 90 ohm differential, an antenna feed 50 ohm. Whether a track has that impedance depends on its
width, its copper thickness, the dielectric between it and its reference plane and the permittivity of that
dielectric. pcbdc computes it from published closed forms, with no simulator, and decides the requirement twice:
before routing from the declared width, and after routing from the saved width.

```python
stackup = Stackup(4, copper_oz=(1, 0.5, 0.5, 1), dielectric_mm=(0.2104, 1.065, 0.2104),
                  dielectric_er=(4.05, 4.6, 4.05))                  # from the board house's stackup table
board = Board('usb', outline=..., stackup=stackup, fabrication=Fabrication(track_width=0.1, clearance=0.1))
board.plane(n['GND'], layer='In1.Cu')
board.route_net(n['DP'], layers=['F.Cu'], width_mm=0.33)
board.route_net(n['DM'], layers=['F.Cu'], width_mm=0.33)
board.diff_pair(n['DP'], n['DM'], gap_mm=0.15, max_skew_mm=0.5, max_uncoupled_mm=3, reason='USB 2.0')
board.impedance((n['DP'], n['DM']), ohms=90, tolerance_pct=10, reason='USB 2.0: 90 ohm +- 10 %')
```

The compile-time row `impedance:DP/DM` passes, with the reason `DP/DM target 90 ohm (81.0..99.0): F.Cu at 0.33 mm /
gap 0.15 mm: 90.0 ohm (84.6..95.4, edge-coupled microstrip (Garg-Bahl 1979))`. With 0.2 mm declared it fails and
says what to change: `F.Cu at 0.2 mm / gap 0.15 mm: 112.0 ohm (105.3..118.7, ...); 0.33 mm would give the target at
gap 0.15 mm`; with 0.25 mm (96.0..108.2 ohm) the range crosses the window's edge and the row is unverified, with the
same advice. That is the way back from impedance into routing:
the router lays a net at its declared width and a pair at its declared gap, so a declaration that meets the target
is what makes the routed board meet it. Fix `route_net(width_mm=)` or the pair's `gap_mm`, or restrict `layers=` to
the layers where the width fits. When no width from the board's minimum track width gives the target, the row says
so: change the gap, the layer or the stackup.

On the saved board the KiCad check measures every track of the net: its width, for a pair its distance to the
partner (farther than 1.5 x the gap counts as two single lines, 2 x Z0), and the reference planes whose fill really
lies under it (the same fill test as `reference_continuity`). The requirement passes when at least `min_fraction`
(default 0.9) of the routed length lies in the window; the row names the worst place with its layer, position,
width and gap. Pad necks and short escapes are why the default is not 1.

The models, each with the range it is stated for (outside it: no number, the row is unverified):

| Line | Formula | Range | Accuracy taken |
|---|---|---|---|
| surface microstrip | Hammerstad and Jensen 1980, with their thickness correction | 0.01 <= w/h <= 100, er <= 128, t/h <= 0.5 | 1 % |
| stripline | Wheeler 1978 (Wadell 3.5.1); for t = 0 it meets Cohn's exact 1954 form | 0.05 <= w/(b - t) <= 10, t/b <= 0.25 | 1 % |
| offset stripline | two half-lines in parallel (Wadell 3.5.3, IPC-2141A) | nearer plane at least a tenth as far | 3 % |
| edge-coupled microstrip | Garg and Bahl 1979 | 0.2 <= w/h <= 2, 0.05 <= s/h <= 2 | 4 %, 6 % with thickness |
| edge-coupled stripline | Cohn 1955 (exact for t = 0), thickness as Wheeler's single-line ratio | t/b <= 0.1, w/b >= 0.05 | 2 % |

The tests check them against published values: Pozar's worked examples for microstrip (50 ohm at W/d = 3.081,
er 2.2) and stripline (50 ohm at W = 0.266 cm, b = 0.32 cm), Cohn's exact stripline, and a coupled microstrip from
Kirschning and Jansen's more accurate fit (even 101.85 ohm, odd 45.09 ohm). A verdict passes only when the whole
range, value +- accuracy, lies in the window; a range across an edge is unverified.

#### Solder mask

A mask over an outer track lowers its impedance, by how much depends on its thickness in a way no
closed form gets right. pcbdc bounds it instead of guessing: the bare line on one side, the line with mask filling
the whole space above it on the other (Wheeler's filling factor). With `Stackup(mask_mm=, mask_er=)` stated the row
carries that range, which is wide (a 50 ohm line: about 44 to 51 ohm), so a tight window on an outer layer can stay
unverified; the net can be routed on an inner layer, or the board house's computed value accepted as evidence. Without
`mask_mm` the line is computed bare and the row says so.

#### Source of the stackup numbers

The board house's stackup table gives the copper weight per layer, the thickness of each prepreg and core, and the
permittivity used for impedance at the signal's frequency (FR-4 is 4.0 to 4.7 and falls with frequency). Most houses
publish an impedance calculator for their stackups, and its result for the routed width is a useful cross-check. The trap is a default: a permittivity of 4.5 typed in because it is "FR-4" can move a 90 ohm
pair by 5 ohm. Without `dielectric_er` pcbdc gives no number at all, and the row says which field to set.

#### Limits of the cross-section model

The model contains only what a cross-section has. Vias, pads, connector launches and bends are not
in it; a reference plane that changes layer under the track, a gap in the plane or a plane farther than the next
layer of a 6-layer board with an unusual stackup are taken as the formulas see them. An inner layer with a plane on
one side only (an embedded microstrip) is not modelled. Frequency effects (dispersion, loss, roughness) are not
included: these are the static values, good to a few GHz on FR-4.

## Level 3: SPICE with layout parasitics

The netlist records that C1 is on 3V3 next to U1. It does not record that the copper from U1's supply pin to C1 is
20 mm long and has 9 nH in it, so that above 5 MHz the capacitor no longer helps. Level 3 runs the same analyses with the
copper of the saved board in the circuit: every pad becomes its own node, and the routed tracks, vias and planes of
each net become a small network between them.

```sh
pcbdc sim decouple --layout out/decouple/seed-1          # a run's seed directory, or a .kicad_pcb
```

```python
on = board.circuit.mode('on', reason='supply pins').rail('U1.2', 0)     # ground at the IC's own ground pin
z = board.circuit.ac('pdn', mode=on, inject=n['VDD'], at='U1.1', start_hz=1e5, stop_hz=1e9)
z.expect.impedance(max_ohm=0.1, at_hz=1e8, reason='decoupling target at 100 MHz')
```

```text
$ pcbdc sim decouple                                   # the netlist
PASS       circuit:sim:pdn:impedance:VDD  VDD impedance at 100 MHz <= 0.1 ohm at 1 corner: measured 15.92 mohm
$ pcbdc sim decouple --layout out/decouple/seed-1      # the routed fixture of the tests
FAIL       circuit:sim:pdn:impedance:VDD:layout:29a0b66d6f30  VDD impedance at 100 MHz <= 0.1 ohm: 9.916 ohm at corner nominal at U1.1.
```

The layout row is a second evaluation of the same expectation, with its own id: `<id>:layout:<first 12 hex digits of
the board file's SHA-256>`. It is not stored as the netlist verdict; it belongs to that file. Here the netlist sees
an ideal 100 nF capacitor, the layout a series resonance at 1 / (2 pi sqrt(L C)) with the extracted loop inductance
(16 nH in the test fixture: 4.0 MHz predicted by hand, 3.98 MHz simulated).

Attachment points. A part attaches at its pads. A source needs a pin: a rail the mode states at a pin
(`m.rail('U2.5', 3.3)`, `m.rail('U1.2', 0)`) is fed there and its copper is laid out; a rail stated by net stays one
ideal node, and the notes say so. An AC source takes `at=` ('REF.PIN' on its net) for the same reason, and an
expectation on that net is measured at that pin; on any other laid-out net it is measured at every pad, and the
worst pad and corner decide (the corners table says which pad, as `nominal at R1.1`). For a decoupling question,
state ground at the IC's ground pin and inject at its supply pin: the loop between them is then the loop that
matters. A supply rail stated at a pin (`m.rail('U5.3', 3.3)`, or `supply_impedance(source='U5.3')`) is fed at that
pad even when the AC source sits at another pin of the same net, and the capacitors on the rail are written at
their own pads: the extracted copper between the source, each capacitor and the pin is what separates them, so a
capacitor by the regulator matters less at the pin than one beside it (tested on a routed fixture: three
capacitors along the track, the near one's removal moves the impedance at 50 MHz more than twice as much as the
far one's).

What the network holds, per net:

| Copper | Element | From |
|---|---|---|
| track | R = rho L / (w t), at the mode's temperature | the power audit's formula |
| track over a plane | L' = Z0 / v, C' = 1 / (v Z0) per length, C to that plane | level 2's line parameters |
| track without a plane | partial inductance of a bar (Rosa, Grover); no C | an estimate: the row says so |
| via | the power audit's barrel and ring resistance; barrel inductance (Goldfarb and Pucel 1991) | an estimate |
| filled zone | one node | not a resistance or inductance |

Series runs between junctions are merged into one branch. A branch whose delay reaches a sixth of the fastest edge
of the analysis (0.35 / stop_hz in an AC sweep, the time step or the fastest declared rise in a transient) is
written as an ngspice transmission line with its series resistance; a shorter one as lumped R and L with half its
capacitance at each end. A net whose pads the saved copper does not join leaves the rows unverified with the groups
it falls into.

The checks behind it, as tests (`tests/test_sim_layout.py`, on a routed fixture): the DC drop SPICE finds on the
extracted resistances against the power audit's bound for the same copper (107.3 against 115.0 mohm: SPICE may only
be lower, since the audit charges every pad and neck in full); a straight 35 mm net over a plane against the closed
forms (R, L, C and delay agree to 1e-6); and the resonance above.

Results are cached as at level 1, by deck text; the deck names the board's hash, so a changed board gives new keys.
The extracted copper is cached by the board's hash too ([formats.md](formats.md), "Simulation results"). In a run,
the recipe option `layout_sim` evaluates the declared analyses on each seed's routed board after its KiCad check and
adds the layout rows to the check's requirements: a hard expectation that does not pass there blocks the seed.
Without ngspice those rows are unverified, and a hard one blocks too.

What a layout row does not account for, listed in every row's notes:

- coupling between nets: crosstalk and the mutual inductance of neighbouring tracks;
- return paths: a plane is one node, so its spreading resistance and inductance, a split or slot in it and the
  detour of a return current around it are not seen;
- skin and proximity effect: resistances are DC values;
- pads and contacts: a pad is one node at its centre, reached from where a track meets it by a straight piece as
  wide as its narrow side, and copper touching away from centre lines by such a piece (the power audit charges
  them, as a bound);
- inductance without a reference plane, and via inductance, are closed-form estimates;
- dielectric loss and dispersion: the line parameters are static.

So a layout row that fails is worth believing (the copper has at least that much in it); one that passes with a
small margin at high frequency is not proof. Field solving in three dimensions is not part of pcbdc today.

## From results to layout

![Simulation results and layout changes](diagrams/simulation.svg)

Beyond pass and fail, pcbdc reads three further quantities from every result and turns them into something the
layout can act on. The governing rule is that a
simulator never sits in the placement or routing loop. A result becomes a limit on a quantity the engine already
understands (a distance between two pins, a track width, a placement pull) or a proposal that is accepted by pasting a
line. Only declared expectations drive anything, and only scalar measurements with a limit are interpreted
(droop, overshoot, time to reach, settling, value at a time, gain, phase, corner frequency, impedance, a pin's
current); waveforms stay evidence. Code: `python/pcbdc/sim/feedback.py`; tests `tests/test_sim_feedback.py`.

### Slack

Every simulated row stores its slack (`evidence.slack`): at its worst corner, how far the measurement is from
the limit, in the expectation's own unit (`margin`) and as a share of the limit (`fraction`; of half the window
for a two-sided one such as `value(between=)` or `corner(within_hz=)`). Negative slack is a failure; `fraction`
0.94 on an impedance target of 0.25 ohm means the circuit measures 15 mohm there. A limit of 0 (a phase of 0 deg)
has no fraction. Slack is what the rest compares: how much one millimetre of copper costs, and which connection
can least afford it.

### Before layout: budgets

```sh
pcbdc sim BOARD --budgets [--analysis NAME]
```

The netlist knows nothing about copper, so `--budgets` adds the copper a layout will bring as unknowns: on every
net an analysis reaches, a series resistance and a series inductance in each pad's connection to its net, and a
capacitance from each net to the reference (the mode's 0 V rail, whose source is always written). A supply rail
stated at a pin or with a source impedance is laid out like any other net: its source enters at its pin, and each
capacitor's pads are connections of their own. Each unknown is rerun once with one typical
layout step (1 nH, 10 mohm, 10 pF) at the analysis's worst corner; the change in slack per step is its
sensitivity. The four that cost the most get a budget by bisection: the value at which the tightest
expectation just fails, the others at zero. Then each budget is put in layout terms with the formulas pcbdc
already has: line inductance and capacitance per millimetre from the stackup (level 2, `pcbdc.transmission`) at the
net's declared width and layer over its nearest plane, track resistance from the power audit's formula.

The test fixture: a regulator stand-in U2 (its output: 50 mohm and 50 nH to ground), a load U1 at the other end of
the board, its capacitor C1 (1 uF) and a target of 0.25 ohm at U1's supply pin at 10 MHz:

```text
$ pcbdc sim simfb --budgets
pdn (ac at U1.1), worst corner nominal, models reviewed
  VDD impedance at 10 MHz <= 0.25 ohm (circuit:sim:pdn:impedance:VDD): slack 234 mohm (94 % of the limit)
    inductance C1.1 - U1.1 below 4.209 nH: within 13.0 mm of C1.1 at 0.3 mm on F.Cu over In1.Cu (0.322 nH/mm)
      board.decouple('U1.1', 'C1', maximum_mm=13, reason='from sim budget circuit:sim:pdn:impedance:VDD')
    inductance C1.2 - U1.2 below 4.209 nH: U1.2 to the GND plane on In1.Cu: a via at the pad (one is about 0.02 nH)
criticality (layout steps of 1 nH, 10 mohm or 10 pF before the tightest expectation fails):
  VDD                   7.6  via L U1.1
  GND                   7.6  via L U1.2
50 decks run, 5 reused; budgets are proposals: nothing was added to the board
proposals: .cache/sim/proposals/simfb-budgets.json
```

For an impedance analysis injected at a pin (`supply_impedance`, or `ac(inject=, at=)`), the budget of that pin's
own connection always gets a line of its own: on the netlist every capacitor on the rail is reached through it, so
it is the distance the capacitors may have. Each distance the board declares from that pin follows, with whether
the simulation's limit holds it:

```text
  decoupling distance at U1.1: its capacitors may sit up to 13 mm away (4.209 nH in its connection: within 13.0 mm
  of C1.1 at 0.3 mm on F.Cu over In1.Cu (0.322 nH/mm); the return to ground is counted separately)
    declared cap-2mm: C1.1 within 2 mm holds it
```

The ground side has its own budget (a via from the pad to the plane, how many in parallel). A variation ngspice
does not finish (a node left floating, no convergence) is skipped and listed (`skipped L C3.1: ...`); the rest of
the budgets still count, and only the run without any parasitics is required.

The result reads as follows: the target holds while the copper between U1.1 and C1.1 stays under 4.2 nH, which on this stackup is
13 mm of 0.3 mm track over the In1.Cu plane; the line to paste is printed. The two pads of one track give the same
budget, so a connection is shown once. How each kind of budget is translated:

| Budget | Becomes | Annotation |
|---|---|---|
| inductance between a pin and a capacitor | a distance | `board.decouple(pin, cap, maximum_mm=)` |
| inductance between two other pins (a pin and a source) | a distance | `board.pin_proximity(id, a, b, maximum_mm=)` |
| inductance on the reference net | a via from the pad to its plane, and how many in parallel | none: a proposal in words |
| resistance in a connection | a width over the connection's distance budget | `board.route_net(n[...], width_mm=)` |
| capacitance of a net | a routed length at its declared width | none: no annotation limits a net's length |

Where the board already declares a distance for the pair, the row says whether it already holds the budget or how
far to tighten it. Without the stackup's materials there is no number: the row names the field to set
(`Stackup(dielectric_er=...)`) or asks for a plane (`board.plane(...)`). Each row says whether it rests on reviewed
models; a budget from an unreviewed model is still printed, marked so.

Every net gets one number: how many layout steps on its worst connection its tightest expectation
can take before it fails (the slack fraction of each expectation the net influences divided by the loss one step
there costs, the smallest). Small numbers first: those connections are the ones to place first and route short.
On a dense controller with several supply pins on one rail, the list says which pin group and which capacitors the
floorplan must serve first.

Budgets are proposals. Nothing is added to the board; the proposals file (`<cache>/sim/proposals/
<board>-budgets.json`, [formats.md](formats.md)) holds every row with its annotation line. Bounds: one rerun per
unknown for at most 64 unknowns per analysis (inductances first, then capacitances, then resistances; the rest are
listed as left out), then at most 4 bisections of at most 12 doublings and 10 halvings each, all at one corner and
without the numerics check, all through the result cache.

### After layout: attribution

`pcbdc sim BOARD --layout PATH` attributes every layout row that fails, or passes with less than a tenth of its
limit as slack, to the copper that caused it. Every extracted branch of the nets in the analysis is scaled by 10 %
once (one rerun each, at most 64 branches, at the row's worst corner); a branch's share of the shortfall is its
first-order contribution (sensitivity times the branch's own value) against the sum of all branches that cost
slack. The three largest are rerun with their R, L and C scaled separately, which says what about them matters and
so which action helps:

| The branch | Action | Proposal |
|---|---|---|
| a track between pads of two parts, its inductance or capacitance dominant | bring the parts closer | `decouple` or `pin_proximity` with the length that recovers the slack |
| a track whose resistance dominates | widen the track | `route_net(..., width_mm=)` |
| a via to a plane, or a branch that is mostly vias | add a via in parallel | in words |
| a track with no plane under it (an estimated inductance) | move to a layer over a plane | `route_net(..., layers=[...])` in words |

On the fixture with C1 placed by the regulator, 47.8 mm from U1:

```text
circuit:sim:pdn:impedance:VDD:layout:c5c9b6e82649: VDD impedance at 10 MHz <= 0.25 ohm: slack -792.5 mohm
(-317 % of the limit) at nominal at U1.1
  U1.1 to the junction by U2.1 (toward C1.1): 15.41 nH over 47.9 mm on F.Cu at 0.3 mm accounts for 92 % of the
  impedance excess at 10 MHz
    -> bring the parts closer: U1.1 within 8.9 mm of C1.1
    board.decouple('U1.1', 'C1', maximum_mm=8.9, reason='from sim attribution circuit:sim:pdn:impedance:VDD')
```

The router took VDD from U1 straight to U2 and C1 hangs off it there, so the copper to blame runs from U1.1 to the
junction beside U2.1. A branch that ends at a junction is named by the pad nearest the junction and, where a
capacitor lies beyond it, the capacitor a pull would act on. The distance proposed (8.9 mm) is the length that
recovers the shortfall if this branch alone shrinks; the budget before layout said 13 mm for the whole loop. Only
branches with at least a tenth of the shortfall are listed after the first (here the ground via of U1.2 has 2 %). The proposals go to `<cache>/sim/proposals/<board>-layout-<hash>.json`.

### Inside a run: the simulation feedback round

`pcbdc run BOARD --layout-sim --sim-feedback 2` (recipe options `layout_sim` and `sim_feedback`, off by default;
at most 3 rounds) closes the loop with the placement channel the power feedback already uses. When a seed's
layout simulation leaves a Hard expectation failing (or, with `sim_feedback_slack`, below that share of its
limit), the layout stage attributes it; the next round turns each dominant branch that says "bring the parts
closer" into a stronger placement pull between the pads at its ends (1 + 3 x its share per round, compounding up
to 1000x), places and routes the seed again, simulates again and keeps the better pass (fewest opens, then fewest
failing Hard layout rows, then the largest least slack). The fixture, seed 1:

```text
seed 1 sim round 1: pulls C1.1-U1.1 x3.758; before 1 failing, least slack -317 %, after 1 failing, least slack -72 %; kept
seed 1 sim round 2: pulls C1.1-U1.1 x14.051; before 1 failing, least slack -72 %, after 0 failing, least slack 10 %; kept
```

C1 moved from 47.8 mm to 9.2 mm from U1, inside the 13 mm budget, and the row passes (223.8 mohm). Seed 2 of the
same test, which routed VDD differently, needed the same two rounds (-349 %, -69 %, then 7 %). The case report records each
round under `sim_feedback_rounds` ([formats.md](formats.md)): what was found, the pulls changed, what was skipped
and why, the slack before and after, whether the pass was kept.

What is automatic and what is not:

- Automatic only in a run with `sim_feedback`, and only a placement pull, from a row that rests on reviewed
  models (no unreviewed model, no ideal approximation) and from a branch whose inductance is an extracted line
  parameter, not an estimate (a via or a track without a plane is an estimate), with at least a tenth of the
  shortfall. A pull never changes a declared distance: its hard maximum is the author's and stays.
- Proposals everywhere else: every budget, every width, layer and via action, every attribution from
  unreviewed models or estimated copper. A round with nothing it may act on is skipped with the reason, and the
  proposals are still written (`sim-proposals.json` in the case directory).

What the engine cannot do in a run, and so stays a proposal: a width per branch (the router takes one width per
net from the bundle), a layer choice per connection, an extra via at a given pad, and a tighter target distance
for a pair the board already declares (the target is compiled into the bundle; a pull added by a round always aims
at 3 mm).

### Declared power loads against simulated currents

`power_load(pin, amps, peak_a=)` is typed by hand, and those numbers set copper widths. Where a transient analysis
reaches a declared load's pin, `pcbdc sim BOARD` also measures the current into that pin (a 0 V source in series
with it, at the nominal corner) and adds an advisory row `power-load:<pin>:<analysis>`: the average over the
analysis against the continuous current, the peak against the peak. Within 0.5 to 1.2 times the declaration it
confirms it; above, the row is a Soft warning that names the declaration and the simulated value; below, it is
unverified (a part without a model draws nothing in the simulation, so a low current proves nothing). The declared
budget is never changed.
