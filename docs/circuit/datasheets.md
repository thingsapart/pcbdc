# Datasheet requirements for supporting components

This guide uses supporting components to illustrate how datasheet requirements become board checks.
A regulator can have the right connections and still have the wrong output capacitor. A netlist alone
cannot tell whether 100 nF is enough, whether a bulk capacitor is close enough to the regulator, or
whether two chips can share a local capacitor.

## 1. Requirements on the device model

A **need** records a datasheet requirement against specific pads on a device model. It cites the relevant
section under the same `Evidence` as the pad map. Every board that uses the part inherits the check,
even if the circuit definition omits the supporting component. The board designer chooses the component,
its value within the specified range and its location.

The [parts library](../library.md) includes models with these requirements. Section 19 of the
[reference](reference.md) lists the declarations and section 16 of the [internals guide](internals.md)
covers their implementation in `python/pcbdc/circuit/support.py`. The tests in
`tests/test_circuit_support.py` use `tests/project/designs/circuit_support_fixture.py`.

![From datasheet requirements to board checks](../diagrams/datasheet-needs.svg)

| Source | Information | Defined in |
|---|---|---|
| part | which pad has which role, its limits, its evidence | `Device` in the part library |
| need | required supporting components and their limits | `Device.needing(...)`, the same model |
| wiring | which pad is on which net, what is fitted | the netlist |
| intent | what this board's circuit must do | contracts, modes, `Board.requirement` |

## 2. Recording requirements from a datasheet

1. Identify the part: manufacturer, exact ordering code, package; keep the PDF with its hash. That is the
   `Evidence` (section 3 of [reference.md](reference.md)); a need on an unreviewed model is unverified.
2. Write the pad map as device roles (`ic(ports)` for a chip, see [guide.md](guide.md) section 1). Needs name
   roles or pad numbers.
3. Walk the sections that ask for parts: the pin table ("connect a 0.1 uF or greater ceramic capacitor from IN
   to GND"), the power-supply section, the typical application circuit, component values and layout guidelines.
   Each sentence that asks for a part is one need.
4. Use the document's own wording for the level. "Must", "shall", or a section the document calls strict is
   `level='must'` (a Hard requirement: it blocks). "Should", "recommended", and values shown only in a typical
   circuit are `level='should'` (Soft: a warning). A recommendation is not raised to a requirement to make a report stricter.
5. Take bounds from the text. "At least 4.7 uF" is `(4.7e-6, None)`; "4.7 uF +-20 %" is `(3.76e-6, 5.64e-6)`.
   A bare figure value has no tolerance: the band assumed is written out and named in `source`.
6. Distances are rarely numbers. "As close as possible" has no limit to check. `within_mm` is the acceptance
   limit of the layout, and `source` states where it comes from ("project limit, reference layout"), so the reader
   can tell it is not the manufacturer's.
7. Modes of the part become conditions. A regulator that can be bypassed, a pin used in one interface mode only:
   `when=` (applies when those pads are connected to another part) and `unless=(pad, other)` (does not apply when
   the pad sits on the other pad's net, such as a feedback pin tied to ground to disable a regulator). A condition
   on connectivity alone would let a forgotten part switch its own need off, so `unless` on the strap that selects
   the mode is preferred.
8. What a need cannot say goes elsewhere (section 6) and is not dropped silently.

## 3. The three kinds

| Kind | Provider | Shared? |
|---|---|---|
| `bypass(pads, to=, farads=, each=True, own=True)` | a capacitor directly between each pad and `to` | `own=True`: no, one of its own per pad. `own=False`: any capacitor there, also one an adjacent pin uses ("100 nF close to the pin": `within_mm` does the work). `each=False`: the capacitors there summed |
| `series(a, b, kind=, value=)` | one `capacitor`, `resistor` or `link` (inductor, ferrite) directly between the two pads | no |
| `pull(pad, to=, ohms=)` | the resistor network between the pad and `to`, whoever fitted it | yes, by nature |

All take `name=`, `level=`, `source=` (required), `text=`, `when=`, `unless=`; `bypass` and `series` also `props=`
(bounds on further properties of each provider: `esr_ohms`, `i_max`, a link's `ohms`), `within_mm=`, and where the
distance is measured from: the need's own pad, `near=` another pad of the part, or `beside=` the provider of another
need of the part (an output capacitor beside the inductor: `beside='lx'`). A provider is found in the wiring, never
named: nets joined through a zero-ohm link (a net tie, a 0R) count as one node, so an output capacitor that a
feedback net tie joins to the feedback pin is at that pin.

With `beside=`, the pad distance and the routed copper are measured from the pad of the other need's provider that
lies on the capacitor's net. The inductor's output pad is then the anchor, although the feedback pin sits on a
different net behind the tie. A capacitor that has no pad on the pin's net, and no `beside=` provider to measure
from, is not measured (section 5).

<!-- example: ds-part -->
```python
from pcbdc.circuit import Evidence, bypass, ic, port, series
from pcbdc.functions import Part

EV_BUCK = Evidence('Maker', 'BUCK-1', 'QFN-16', source='BUCK-1 datasheet rev B: 4 pinning, 8.2 component values',
                   reviewed='A. Reviewer 2026-12-01', checked=('pads', 'electrical'))
BUCK = Part('BUCK-1', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=ic(
    dict(vin=port(1, 'supply'), lx=port(2, 'analog'), fb=port(3, 'analog'), gnd=port(4, 'ground')), evidence=EV_BUCK,
).needing(
    bypass('vin', to='gnd', farads=(4.7e-6, None), name='cin', within_mm=2.0,
           source='8.2: CIN at least 4.7 uF, close to VIN (2 mm: project limit)'),
    series('lx', 'fb', kind='link', value=(2.64e-6, 3.96e-6), props=dict(ohms=(None, 0.25), i_max=(1.5, None)),
           name='lx', unless=('fb', 'gnd'), source='8.2: 3.3 uH +-20 %, DCR <= 250 mohm, Isat >= 1.5 A'),
    bypass('fb', to='gnd', farads=(3.76e-6, 5.64e-6), name='cout', unless=('fb', 'gnd'), beside='lx', within_mm=1.6,
           source='8.2: COUT 4.7 uF +-20 % at the inductor output (1.6 mm: project limit)'),
))
```

`board.add(BUCK, 'U2', ...)` declares `circuit:support:U2:cin`, `...:lx` and `...:cout`. A model given with
`board.device(ref, model)` declares its needs the same way; a later model at that reference with needs replaces
them, one without needs leaves them in place.

## 4. Board requirements and reports

The fixture's processor asks for a capacitor at each of its two VDD pins, its regulator for an input capacitor at
the same 3V3 rail and an output capacitor at its feedback node. With one 100 nF changed to 10 nF and the output
capacitor left out:

<!-- output: ds-rows -->
```
fail       circuit:support:U1:vdd  U1 vdd: no capacitor of its own between U1.2 (3V3) and U1.3 (GND), 80 nF or more: C1 is 10 nF, needs 80 nF or more; C2 serves another need; C3 serves another need.
pass       circuit:support:U1:sda  U1 sda: SDA to 3V3 is 4.7 kohm through R1
pass       circuit:support:U2:cin  U2.1: C3 (4.7 uF)
...
fail       circuit:support:U2:cout  U2 cout: no capacitor of its own between U2.3 (FB) and U2.4 (GND), 3.76 uF..5.64 uF.
```

The 4.7 uF input capacitor also has 80 nF or more, but it serves the regulator: exclusive providers are matched over
the whole board, and the slot that is short is the one that fails (the most constrained slots are served first).

| Row status | Means |
|---|---|
| pass | every slot has a provider of its own within bounds; the reason names them |
| fail | a slot has none: the reason lists what was there (another value, another kind, serving another need) |
| unverified | a provider without a model, a property nobody stated (`esr_ohms`), an unreviewed claim behind it |
| pass, "does not apply" | the part is not fitted, or a condition excludes the need: the reason says which |

## 5. When it is decided

| Stage | Decides | Code |
|---|---|---|
| any time | the netlist row `circuit:support:REF:NAME`: provider, kind, value, properties, exclusivity | `support.evaluate` |
| compile | pairs each slot of a need with `within_mm` with a provider: first a pair the board relates with its own `pin_proximity` or `decouple`, then the nearest by fixed pose or cell slot; declares the pin proximity `circuit:support:REF:NAME@PAD` and stores the pairing so the netlist row names the same provider | `compiler.bind_support`, `support.bind` |
| saved board | the pad-centre distance of each pair (fixed geometry: already at compile time) | pin-proximity checker |
| saved board, in `pcbdc run` | the routed copper of each pair: measured for every pair, judged where the need states `path_mm` or `loop_nh` (`circuit:support:REF:NAME@PAD:path`, `:loop`) | `flow.measure_support_paths`, `sim.extract.support_paths` |

The placer pulls each pair together like a `decouple`. A pair the board already declares is not declared twice.

### Judging the copper, not the distance

A capacitor 1 mm from its pin can still be joined to it by a long detour, or have its return forced around a gap.
Where that matters, the need states a limit on the routed connection as well:

<!-- example: ds-copper -->
```python
COUT = bypass('fb', to='gnd', farads=(3.76e-6, 5.64e-6), name='cout', within_mm=1.6, path_mm=4.0, loop_nh=3.0,
              source='8.2, 9.1 layout: COUT at the inductor output, short and wide (4 mm, 3 nH: project limits)')
```

| Limit | Measures, on the saved board |
|---|---|
| `path_mm` (`bypass`, `series`) | the routed length from the need's pad to its provider's pad on the same net; for `series` each side (pad `a` to the part, the part to pad `b`) |
| `loop_nh` (`bypass`) | the inductance of that copper plus the return: from the provider's other pad to the device's return pad, the only pad of `to`, or the pad `returns=` names when `to` has several (a part with several ground pads must say which one closes the loop) |

Both apply to a provider of its own per pad (`each=True`). Compiling pairs each slot with a provider as for
`within_mm` and declares, per pair, `...@PAD:path` and `...@PAD:loop` with the need's class (Hard for `must`, Soft for
`should`). After each seed's KiCad check, `pcbdc run` reads the copper of the saved board (the extraction of
[../simulation.md](../simulation.md), through KiCad's Python) and takes the shortest path by length between the two
pads: its length (track centre lines, via barrels), DC resistance and inductance (a track over a plane: the
line's own inductance with that plane; a track without one and a via: closed-form estimates).

| Row | Means |
|---|---|
| pass | all of the copper is measured, and it is within the limit |
| fail | no copper joins the two pads, or the measured copper alone exceeds the limit (also when a plane on the way is not counted: it can only add) |
| unverified | the copper cannot be read (no KiCad), the stackup lacks thicknesses or permittivity (`Stackup(dielectric_mm=, dielectric_er=)`), the provider has no pad on the net of the pin and no `beside=` provider to measure from (the two nets meet through a net tie or 0R, and a path through a part is not measured), or the path runs through a plane |

A filled zone is one node in the extraction: the copper inside a plane is not measured, nor its gaps. So a supply
path through a power plane, and in practice every return through a ground plane, stays unverified under a limit: the
row says so instead of passing. `loop_nh` therefore decides loops whose return is routed copper; with a ground plane
it fails a loop whose measured part is already too long and leaves the rest to a person.

Pairs whose need states no limit get the same measurement as plain numbers, added to their pin-proximity row in the
check report and listed in `summary.md` ("1.3 mm apart, 9.8 mm of copper from U1.1 to C2.1 on 3V3 (2 tracks, 1
via), 8.2 mohm, 6.10 nH"); nothing is judged without a stated limit. `pcbdc check` alone leaves the `routed-path`
rows unverified: they are measured by the run stage.

### Sharing providers

The default follows the kind; a part that needs something else says so in its need.

| Provider | Rule |
|---|---|
| output capacitor, inductor, filter resistor, a capacitor the document names | exclusive: one need, one part (`own=True`, `series`) |
| "100 nF close to the pin" | `own=False`: the nearest capacitor counts, also one an adjacent pin shares; the distance decides |
| bulk bank on a rail | shared: `bypass(..., each=False)` sums what is there |
| bus pull-up, shared fault or interrupt pull-up | shared: `pull` judges the network at the pad, so two devices with a pull need each pass with one resistor, and both fail when parallel pull-ups take the bus below either's minimum |
| one channel of a multi-channel part (ESD array, gate package) | the package's own pads: give the package the needs of its common pins |

## 6. Limits of datasheet checks

| Datasheet asks | State it as |
|---|---|
| a pin on a given net or role, logic levels, an I2C bus | `board.expect.pin_on`, `levels`, `i2c_bus` ([reference.md](reference.md) section 1) |
| a divider ratio, a feedback voltage, a crystal's load | `divider`, `feedback_voltage`, `crystal_load` |
| an enable threshold, a current limit at temperature | an operating mode ([guide.md](guide.md) section 6) |
| a short routed connection to a provider, a small supply loop | `path_mm=`, `loop_nh=` on the need (section 5) |
| a single ground point, nothing under the inductor, its orientation | `Board.requirement(id, Unknown, ...)` with the section, until a checker exists |
| effective capacitance at DC bias | `capacitor(derating=)` and the simulation checks ([../simulation.md](../simulation.md)) |

## 7. Limits

- `within_mm` is a pad-centre distance, not a loop; a pass says the part is near, not that the current path is
  short. `path_mm` and `loop_nh` measure the copper, but a plane is one node: a path through it is not measured
  inside it, and a loop is the sum of the two paths' inductances, not a field solution (no mutual inductance).
- Exclusive matching does not know which capacitor the designer meant until compile time pairs them by geometry; at
  the source stage the row names a feasible pairing.
- Needs name pads, so a pin swap renumbers them like any declaration (`circuit.follow_swaps`); supply pins are not
  swapped in practice.
- A need is checked on the wiring of its own board. A provider on another board (a capacitor on a carrier for a
  module) is not seen: state that as a system expectation ([guide.md](guide.md) section 5).
