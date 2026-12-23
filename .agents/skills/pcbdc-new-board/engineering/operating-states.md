# Operating states and fault analysis

Most first-board failures happen outside the state the designer pictured: the USB cable plugged in with the battery
absent, a bench supply on the output, a charger that offers less current than assumed. Do this analysis before you
choose parts. It decides the topology.

## 1. List what can put energy into the board

- Every power input: USB, battery, barrel jack, a BEC or ESC lead, PoE.
- Every output that someone could drive from outside: a breadboard rail fed by a bench supply, a servo header, a
  5 V pin on a receiver port, a debug header's 3V3.
- Every signal line from equipment with its own supply: UART TX from a powered GPS, ESC telemetry, a sensor that
  stays powered, USB D+/D- from a host.
- Stored energy: bulk capacitors, inductors, a battery, a motor that keeps spinning.

## 2. List the states

Combine each source as absent, present and, where the connector allows it, reversed or over-voltage. Add:

- the transitions: plug and unplug in each order, hot-plug with long cables, brown-out, a battery running flat;
- the load extremes: open, maximum on all outputs at once, each output shorted;
- the environment: minimum and maximum ambient, the enclosure.

Drop a combination only with a reason ("the connector is keyed": then say which one).

## 3. For each state, trace where current can flow

Draw no conclusions from the intended path. Follow every path that conducts, including these hidden ones:

| Hidden path | Typical case |
|---|---|
| MOSFET body diode | A P-FET high-side switch passes current from drain to source with the gate off: an external voltage on the output back-feeds the input |
| Buck high-side body diode | VOUT held up by another source feeds VIN through the inductor and the high-side FET's body diode: USB power reaches the battery and ESC lead |
| LDO output to input | Many LDOs conduct from output to input when the input is lower: read the datasheet's reverse-current statement |
| ESD and TVS arrays | The array's VBUS/VDD pin and its steering diodes power a rail from a data line |
| IC input clamps | A signal into an unpowered IC raises its supply through the I/O clamp diodes (phantom power) |
| Pull-ups to another rail, LEDs, dividers | A battery-sense divider drains the battery when "off"; a pull-up to 5 V drives a 3.3 V pin |
| Connector contacts | VBUS present on a USB-C sink when no source is attached, which the Type-C specification forbids |

## 4. Write the table into the spec

```
| State | USB | Battery | ESC/other | Must be true | Paths found | Check | Severity if wrong |
| 2 | on | off | connected | no current into VBAT | L1 -> U5 high-side body diode -> VBAT | m.expect.current | Critical |
```

Each row names how it is checked. Where no check exists, it becomes a `board.requirement` with its severity.

## 5. Turn states into checks

Look up the exact arguments in `docs/circuit/reference.md` (contracts, section 1) and `docs/circuit/guide.md`
(modes, section 6) and `docs/circuit/reference.md` section 5. The tools that fit:

| To establish | Use |
|---|---|
| no conduction from A to B, with named parts off (body diodes still conduct) | `board.expect.no_path(a, b, off=(...))`; `breakdown=True` also counts diodes in reverse breakdown (TVS, Zener) |
| two sources do not feed each other | `board.expect.supply_or(sources=, devices=, output=)`, or `ideal_diode` per source |
| reverse protection, also with a charger holding the output | `board.expect.reverse_polarity(..., backfed=True, guard=REF)` |
| what one state does: rails present, pins driven or released, switches | `m = board.circuit.mode('usb-only', reason=...)`, then `m.rail`, `m.drive`, `m.release`, `m.state` |
| the current through a part in that state | `m.expect.current('Q1', max_ma=...)` |
| a transistor on or off in that state | `m.expect.on('Q1')`, `m.expect.off('Q1')` |
| a FET's Vgs and Vds within limits in that state | `m.expect.ratings('Q1')` |
| every pin an outside voltage reaches survives it, in every state | `board.circuit.scenarios()`: `outside`, `supplies`, `never` |
| a clamp protects what it should | `board.expect.clamp(...)`, `board.expect.clamp_rating(device=, line=, v_max=, protects=)` |

Example: an external 5 V on the breadboard rail with USB unplugged. This row fails on a P-FET switch, because the
body diode conducts. The failure is the point: the design must then block that path, or the spec must say in
numbers why the back-feed is acceptable. `example_board.py` was changed for this reason: its switch blocks in reverse.

```python
board.expect.no_path(n['5V'], n['VBUS_F'], off=('Q1',),
                     reason='state 5: bench supply on J2, USB unplugged: nothing gets back past Q1')
```

### Scenarios: the voltage at every pin in every state

Start with these; the other checks refine them. For each connector contact, state what the other equipment can put there:

```python
s = board.circuit.scenarios()
s.outside('J2.1', 'pack', normal=(6.6, 25.2), absent=None, reversed=-25.2, surge=45.0, reason='6S pack, hand-soldered lead')
s.outside(['J3.3', 'J3.4'], 'receiver', absent=None, drives=(0, 5.25), reason='5 V receiver on its own supply')
s.outside('J1.A4', 'usb', normal=(4.5, 5.5), absent=None, reason='USB-C, 5 V only',
          cannot=dict(reversed='the plug fits either way round', surge='no PD request is made'))
s.supplies('on', {n['5V']: 5.05, n['3V3']: 3.3}).supplies('off')
```

- `None` is not connected; a pair is a range. `surge` is the clamp's voltage at the expected pulse current, or the
  source's worst transient where nothing clamps.
- Leave out the net behind an input diode: it is worked out from the contact.
- A pin that fails only in a surge names the time its filter holds it ("for the first 1.4 ms of pack surge"). Compare that
  with the event. Say `lasts_s={'surge': seconds}` only with a source for the duration (a measurement, a standard, the
  clamp's rated pulse); a hot-plug or motor surge nobody measured has none. Else change the divider or its capacitor. That
  the clamp survives the pulse is a check of its own: its rated pulse power against the event.
- `cannot=` and `never(...)` take a reason that would convince the reviewer. "Unlikely" is not one.
- Take each pin's limits from the absolute maximum table with its footnotes: "VDD + 0.5 V" is `abs_max_over_supply=0.5`,
  a 5 V tolerant pin is often tolerant only while powered (`abs_max_unpowered`).
- An unverified pin names the fact it lacks. Look it up; do not replace it by the value that makes the row pass.

### Back-feed crosses rails: say `via_rails=True`

pcbdc's conduction graph lets a path start and end at a rail, but by default never pass through one. Every net
declared with `board.rail(...)`, or found in the power tree, is a rail. So `no_path(n['5V'], n['VBUS'])`
**passes** on the board above even though 5V reaches VBUS through Q1's body diode, the rail VBUS_F and F1.

- **Check back-feed with `via_rails=True`**: `no_path(n['5V'], n['VBUS'], off=('Q1',), via_rails=True)` may cross
  every supply rail (never ground), so it finds the whole chain and names each element on it. Check from each rail
  that something else can drive (an output header, a battery) back to each source.
- When the result is a fail you accept, the hop at the element that must block it (`5V -> VBUS_F` with Q1 off)
  says where to fix it.
- The `backfeed` area of `pcbdc circuit BOARD` lists each pair still unchecked: every supply rail a power source
  or a connector model can drive, against each other power source. Model output headers with `connector(...)` so
  their rails count. `pcbdc check BOARD --require-covered backfeed` fails while one is left.
- **Model every part on the path.** A fuse, ferrite or inductor without a model (`link()`) gives unverified, or
  hides the path when it sits beyond a rail.
- **State the body diode of every supply**: `linear_supply(..., body_diode=)`, `switching_supply(..., body_diode=)`.
  True: it conducts when the output is held up from outside (nearly every buck with an internal high-side FET, from SW
  to VIN; many LDOs, from OUT to IN). False: the datasheet states reverse blocking. Left out, a `no_path` that depends
  on it is unverified and names the part.
- **A power-switch IC modelled as `ic(...)` needs `passes=`**: `passes=[dict(a='vin', b='out', control='en',
  active='high', ohms=...)]`, and `off=('U2',)` in the check when the datasheet states reverse blocking in shutdown.
  Without `passes` the graph has nothing between its two rails, and a path check across it passes on what it cannot see.

## Gate

Every state in the table has a check or a severity-graded requirement. Every Critical path found is blocked in the
design. Every Major one is blocked too, or a person has accepted it by name (`board.risk(..., accepted_by=)`). Finding
such a path sends the work back to the architecture: a diode, an ideal diode, a converter or switch that blocks
reverse current.
