# The board author's guide

A board design starts with the outline and the parts that have fixed positions. The remaining placement
and routing choices depend on pin assignments, power requirements and the space available for traces.

The examples below show individual parts of a board definition. The [README](../README.md) has a complete
example, and the [quick start](quick-start.md) explains how to run it. See the [reference](reference.md)
for method signatures, [run stages](flow.md) for placement and routing, and [troubleshooting](troubleshooting.md)
for common failures.

Related topics include [reusable circuits](components.md), [pin functions](functions-and-parts.md),
[circuit checks](circuit/README.md), [parts and assembly costs](parts-and-cost.md),
[manufacturing](manufacturing.md) and [remote jobs](bridge.md).

Contents:
1. Design workflow
2. Floorplan before code
3. Fixed and flexible placement
4. Cells and relative placement
5. Pin assignment, rotation and swaps
6. Power: budgets, limits and copper
7. Reusable circuits and parts with functions
8. Scoped layout strategies
9. Reading a failed run
10. Common design mistakes
11. Checklist for a new board
12. From a routed board to manufacturing files

---

## 1. Design workflow

Each run saves a copy of the source alongside its results. Make design changes in the project so they
carry over to the next run.

1. Check locally after every edit (seconds, no engine, no KiCad). `pcbdc check BOARD`, `pcbdc circuit BOARD`
   and `pcbdc receipts BOARD` decide the netlist, function, power-tree and limit checks without a layout, so a
   failure here never needs a routing run to find. `pcbdc check` prints every Hard row that fails or is
   unverified on one line with its id and reason, the same rows the compiler would block on, and one line per
   board with the circuit coverage: which parts, supplies and modes the circuit checks look at and which areas
   check nothing (`--fail-unchecked` turns an unchecked area into a failure;
   [circuit/README.md](circuit/README.md)).
   With analyses declared (a supply impedance target, a droop limit), `pcbdc sim BOARD --budgets` should run
   before the floorplan is fixed. It reports how far each capacitor may sit from the pin it serves and which nets
   have the least room (criticality: the fewest layout steps before an expectation fails). Those nets are
   floorplanned first, with the proposed `decouple` lines pasted in, or tighter ones.
2. Placement check before the first routing run after a floorplan change:
   `pcbdc place BOARD --seeds 1 2 3 4` (seconds per seed). Every seed legal, every distance limit met, every cell
   member at its slot; add `--cell-copper` to see whether the cells' own copper is refused.
3. Try four to six seeds with the same recipe, for example `pcbdc run BOARD --seeds 1 2 3 4`.
   This gives several placements to compare before spending time on a larger run.
4. Tally failures across seeds by net and location, not seed by seed (section 9).
5. Change one cause per run. When a run combines a floorplan change, a pin remap and new parts, no failure
   can be attributed and the next run starts from a guess.

Runs that are compared use the same recipe (`small` by default, `dense` for crowded boards; see
[flow.md](flow.md)). A recipe option changes only as an experiment of its own, and a setting that proves itself goes
into a `[recipe.NAME]` table of `pcbdc.toml` rather than a command line.

Budget time by stage: a small board takes one to two minutes per seed, a dense one a few minutes. A seed that
takes more than five to eight minutes usually has a stage that is struggling (repeated feedback rounds, a stuck
repair); `timing` in its `case.json` shows where the time went, before waiting longer or adding seeds. Old runs accumulate
quickly; `pcbdc clean` lists the run, panel and export directories that nothing current uses and
`pcbdc clean --delete` removes them (retention rules: [reference.md](reference.md)).

---

## 2. Floorplan before code

Area arithmetic comes before coordinates: the widths along each edge and across the board are added up, covering
modules, connector depths (a card socket or audio jack can be 15 to 18 mm deep), power cells and the routing lanes
between them. If the sum exceeds the board, the floorplan fails however the zones are drawn.

Order of decisions:

1. Connectors (set by the enclosure): edge, position, mouth direction.
2. Large parts with many pins (modules, processors, codecs): beside the connectors and parts they talk to most,
   turned so their pin sides face their partners (section 5).
3. Power conversion in the order current flows: input protection, charger, converter, loads. Each high-current hop
   stays on one layer and short (section 6).
4. Leave enough room between blocks for each bus or high-current trace, including clearances.
   Use `board.exclude(...)` to keep smaller parts out of these lanes.
5. Reserve space for support parts near the components they serve.

Check component dimensions and pin locations before swapping two blocks. Shortening one set of routes
can force a bus around a module or leave too little space in a crowded corner.

If the populated face points away from the viewer when installed, the fabrication view is mirrored against the
user's view; every position should state which view it refers to. Coordinates in a board source are KiCad's:
millimetres, y grows downward.

---

## 3. Fixed and flexible placement

pcbdc offers a spectrum. Pick per part, not per board. The placement types are in `pcbdc.board` and are imported
with `from pcbdc import At, InRegion, ...`.

| Placement | Use when | Avoid when |
|---|---|---|
| `At(x, y, rot)` (fixed) | The part is a connector, a module with board cutouts, a dense IC whose pins were assigned by side, or a part whose authored exit copper assumes a pose. | The best spot of the part depends on where its neighbours land. |
| `InRegion(rect, rotations=...)` | The part is a support passive or a small IC that may take any orientation. | The part has side-assigned pins, in which case the rotations are restricted instead. |
| `InRegion(..., rotations=(r,), preferred=(x, y))`, or `Slack(x, y, dx)` | A converter should stay near a known good spot but may slide. | - |
| `Near(anchor, offsets)`, `AlongEdge(edge, inset_mm, start_mm, end_mm)`, `OnSegment(start, end)`, `Envelope(polygon)` | The part takes one of a few offsets from another part, or lies along a board edge, on a line or inside a polygon. | - |
| `relative_placement(id, a, b, dx_mm=, dy_mm=)` | The part must lie within a window of another part, such as a fuse at a connector exit, a series resistor at its driver pin or battery pads in front of the charger. | The window is so tight that it is a fixed pose in disguise, which is then fixed or widened. |
| Cell slot (section 4) | The part must sit at an exact offset from an owner, as decoupling or a switching loop does. | The relation is "near" rather than "exactly here". |

Lessons from earlier boards:

- Rotation is part of a pin assignment. If an IC's pins were assigned by the side they face, free rotation lets the
  placer turn the IC, and every assigned line then crosses the package. The position is freed and the rotation
  fixed: `InRegion(zone, rotations=(0,))`.
- A limit between two free parts is a pull rather than a rule. A `decouple`, `pin_proximity` or `relative_placement`
  between two parts that both move is something the placer pulls towards without holding it, and only the saved
  board checks it (a capacitor meant for a memory chip can end 4 to 24 mm away). `pcbdc check` and `pcbdc compile`
  print a note for each such rule (`note decouple:U2.4: U2 and C7 are both free: ...`). A limit to a fixed part, or
  between members of one cell, is held. For other limits the part goes into a cell of the other (section 4), or one
  of the two is fixed.
- A distance in `relative_placement(max_distance_mm=)` is held as a square. The placer keeps a window per axis while
  the saved board measures the distance as a radius, so the placer receives the square inside the circle, with each
  axis within limit / sqrt(2) (3 mm becomes +-2.12 mm), intersected with any `dx_mm` / `dy_mm` given. Every position
  it allows then passes the check, and the check's row says which window was held. Full reach along one axis needs
  `dx_mm` / `dy_mm` windows instead of a distance.
- A freed part loses what the fixed pose implied, such as a fuse moved off its connector's exit copper or a series
  resistor drifting past its distance limit. Freeing a part therefore needs the relation that the fixed pose was
  carrying (`relative_placement`, `pin_proximity` or a cell slot).
- Zones are not narrowed run after run. Shrinking a zone to dodge one collision is hand placement by another name,
  and the next seed collides somewhere else. The cause is a missing relation, a missing cell, an over-full area or a
  wrong rotation, and that is what gets fixed.
- Small pockets fail for fine-pitch parts. A 0.4 mm-pitch controller in a pocket between a connector, a fuse and a
  jack has nowhere to escape. It needs a zone with room on the sides its pins face, a declared escape room
  (`board.escape_room(ref, reason=...)`, or `board.escape_rooms(reason=...)` for every part with many pins), or a
  scoped placement trial (section 8).
- Fixed poses interlock. Fixed parts are placed first and checked against each other's clearance and escape halos,
  so moving one fixed part a millimetre can conflict with a neighbour's halo rather than its body. `pcbdc place`
  reports fixed-anchor conflicts in seconds, which is cheaper than routing time.

Example: a freed position with a fixed turn, and a relation instead of a pose.

```python
charger = board.integrate(charger_circuit(), 'CHG', nets, connect=dict(vbus='VBUS_F', bat='BAT', vsys='VSYS'),
                          place={'U': InRegion(POWER, grid_mm=0.25, rotations=(270,), preferred=(51, 40))},
                          where=InRegion(POWER), layout=True)
board.relative_placement('fuse-at-exit', 'J_PWR', 'F_PWR', dx_mm=(-4.5, 3.0), dy_mm=(7.5, 12.0),
                         reason='Fuse where the connector VBUS exit ends')
```

---

## 4. Cells and relative placement

A cell fixes members at exact offsets from an owner, in the owner's frame; the whole cell turns with the owner and
is placed as one rigid body. It is declared in the component definition (`reference_cell`) when it is a property of
the circuit (any board using this converter wants this loop), and apply it with `integrate(..., layout=True)`.
Declare it on the board (`board.cell`, or `cell` on an integration) only for board-specific arrangements.

Good uses:

- Decoupling at the supply pin: `{'C_VDD': (-0.1, -2.3, 0)}` next to pin 12 of a QFN.
- Switching loops: inductor, input and output capacitors of a converter at their pins.
- A load switch with its input and output capacitors and limit resistor.

```python
c.reference_cell('U', {'L': (0.0, 3.9, 0), 'C_IN': (-2.9, 1.3, 180), 'C_OUT': (-0.1, -2.3, 180)},
                 reason='Boost loop: inductor between VIN and SW, input and output capacitors at their pins',
                 area='auto')
```

`area='auto'` reserves exactly the box around the cell's bodies at their slots plus a lane for every track that
leaves it; the compiler reports overlapping slots and slots off the board before any placement. A cell's own
`keepouts=` (lanes for its copper, a via's ring) keep other parts out, not the owner's own parts: a member may sit
in them. A keep-out anchored to the owner with `board.exclude(..., anchor=owner)` is closed to every other part,
members included; the compiler warns when a member's slot lies inside one (`C1 at its slot in the U1 cell lies
0.30 mm inside the keep-out "..."`), since the placer would refuse it.

Some layouts need copper kept *away*: a datasheet that wants no inner-layer copper under a switching node, an
antenna's clear area. `copper_keepouts=[(polygon, layers)]` declares it in the owner's frame, or
`(polygon, layers, member)` in a member's own frame (its footprint origin): no tracks, vias or plane fill on those
layers, for any net. Each becomes a copper exclusion anchored to its part, so it moves with the cell, and the
router and KiCad's rule area both follow it:

```python
lx_cut = ((-2.45, -1.75), (-0.05, -1.1), (-0.05, 1.1), (-1.45, 1.1), (-2.45, -0.875))
board.cell('U1', slots, reason='RP2350 core regulator', copper_keepouts=[(lx_cut, ('In1.Cu', 'In2.Cu'), 'L1')])
```

A rule area drawn inside a footprint (a module's antenna keep-out, a socket's no-copper zone) is honoured the same
way: the compiler turns one that forbids tracks or vias into a copper exclusion anchored to the part on its layers
(flipped with a bottom-side part), and one that forbids footprints into a component exclusion. A rule area that
forbids neither (only the pour) stays in the footprint for KiCad and is noted in the report.

A net tie keeps two nets apart for routing and checking while they meet in copper at one place: a regulator's
feedback taken from its output capacitor's pad and nowhere else, a ground joined at one point.
`board.net_tie('NT1', 'DVDD', 'VREG_FB', 'MyLib:NetTie_2', At(...) or a cell slot, 'supply', reason=...)` puts a
part on a KiCad net-tie footprint (one with `net_tie_pad_groups` naming its pads 1 and 2 and the joining copper
drawn between them); pad 1 takes the first net. The router routes each net to its pad and never across the tie;
the tie stays out of the BOM and the position files, and the circuit sees a 0 ohm link. The router does not see
the footprint's joining copper, so draw it in a gap between the pads narrower than a track plus twice the
clearance.

Some practices cause trouble:

- Authored copper that assumes a neighbour breaks when the neighbour moves. A cell track that runs 8 mm toward
  "where the boost usually sits" fails the day the boost moves, and its stub then blocks other parts. Copper inside
  a cell ends at the cell's own edge, and cells are connected with `link` (section 6) or by the router.
- Slots of different cells can collide. Two cells whose slots land on the same spot push members off their slots,
  which the placement check reports as "off slot" and refused authored copper. These are fixed before routing.
- Fanout rings and decoupling slots conflict. A fine-pitch package with a declared fanout ring (`board.fanout`)
  reserves a halo, and a decoupling slot inside it is pushed outside its distance limit. The choice is a ring (when
  every pad must escape) with the capacitor just outside it, or no ring with the capacitor close.

Keeping authored tracks and vias in cells at all is a project decision. Fully generated copper is easier to trust and
maintain, while authored copper can join paired pins or fix a loop shape that the router would not find. If authored
copper is removed, the paired-pin case (section 6) needs checking.

Distances are decided before routing where the geometry is fixed. A `decouple` or `pin_proximity` limit between two
parts fixed with `At(...)`, between an owner and a member of its cell, between two members of one cell, or between
parts bound by a `relative_placement` window is computed from the footprints when the board compiles, including
rotation and board side. `pcbdc check` and `pcbdc compile` fail a limit that the slot or position cannot meet
("U1.8 to C3.1 is 3.42 mm (...): it cannot be met") and pass one that it always meets, with the note "decided from
fixed geometry". The slot is therefore fixed before a long route. Anything that can still move is left to the saved
board, which measures every pair again and stays the final word.

## 5. Pin assignment, rotation and swaps

In dense areas, look for traces that cross the package to reach the other side, or fine-pitch pins
with too little room for a trace or via. Where possible, assign signals to pins facing the component
they connect to. Hardware peripherals such as SPI, I2C, UART, PWM and ADC have pin multiplexer
constraints. GPIO assignments usually allow more flexibility.

With `board.mcu_pins`, each signal’s requirements are declared once. pcbdc selects compatible pins from
the processor’s pin-function table, binds the nets and creates the peripheral functions. It keeps the
declaration for later pin swaps.

```python
from pcbdc.functions import I2C, IN, OUT, SDIO, SPI, UART

pins = board.mcu_pins(mcu, table='rp2350')                 # mcu: a part instance or a component integration
pins.bus('link', SPI.controller, sck=n['SCK'], mosi=n['MOSI'], miso=n['MISO'], cs=n['CS'])
pins.bus('bus', I2C, sda=n['SDA'], scl=n['SCL'], prefer=dict(sda='GP8', scl='GP9'))
pins.bus('midi', UART, tx=n['MIDI_TX'], rx=n['MIDI_RX'], instance=1)
pins.lines('inputs', IN, irq=n['IRQ_N'], det=n['HP_DET'], within=[f'GP{i}' for i in range(16)])
pins.lines('outputs', OUT, en=n['EN_5V'], fixed=dict(en='GP22'))
pins.lines('backlight', OUT, kind='pwm', bl=n['BL_PWM'])
pins.adc('sense', vbat=n['VBAT_SENSE'])
pins.block('sd', SDIO.host, clk=n['SD_CLK'], cmd=n['SD_CMD'], dat=(n['D0'], n['D1'], n['D2'], n['D3']), prefer='GP18')
port = pins.assign()                                        # {group: Port}; before leave_open()/connect()
board.connect('i2c', port['bus'], sensor.i2c)
board.permit(pin_swaps=True)                                # let the run move signals to shorter legal pads
```

- The table is a module `mcu/<name>.py` in the project's board directory (`table='rp2350'` reads `mcu/rp2350.py`)
  that provides `HEADER_GPIO`, `allows(gpio, kind, instance, role)`, `pwm_output(gpio)` and optionally `adc_channel`
  and `gpio_name`. The lead-in of `python/pcbdc/pin_plan.py` describes it.
- `prefer=` is the starting point, and the result when pin swaps are off, but never a hold: the swap stage moves a
  signal to any shorter legal pad. Without it pcbdc still finds a complete, deterministic legal assignment. `fixed=`
  pins a signal and `within=` narrows its candidates. Fixed, replayed and block signals are not swap slots.
- `bus` places every role on one peripheral instance, one bus per instance. `block` takes consecutive GPIOs in
  declaration order (`order='descending'` reverses) and stays at its `prefer` or `fixed` start.
- Unused pads are free slots, and the more spares there are, the better the result.
- Multi-pin PIO buses must not swap when firmware needs consecutive pins (I2S, SD, USB on PIO, quadrature pairs).
  They are declared as a `block` or left where the source puts them.
- Every bundle of such a board gets `pin-map.csv` and `pin-map.json` from the final, possibly swapped design.
  Firmware must read that map, since a fixed pin table in firmware breaks when pins swap.
  `board.replay_pin_map(path)` before `assign()` reuses an earlier map exactly.

Plain swap groups, `board.placement_guidance(pin_swap_groups=...)`, are for interchangeable lines (matrix rows,
ADC channels) of parts without a function table. A package cannot be in both mechanisms.

Rotation comes before remapping when a whole side faces the wrong way: one rotation fixes every line on it. Fix that
rotation afterwards (section 3).

Fine-pitch power pins: a sense pin (VBUS detect) on a power net inherits the net's width rule. A 0.3 mm
minimum cannot enter a 0.2 mm pad with neighbours at 0.4 mm pitch. Size the net's minimum width so it still fits
the narrowest pad it must reach, or give the sense branch its own net through a resistor.

---

## 6. Power: budgets, limits and copper

### Budgets

Declare sources, converters, loads per mode and drop limits; pcbdc derives the power tree and checks every mode's
peak against its source.

```python
board.power_source('J_USB.A4', volts=5.0, capacity_a=1.5, name='usb')
board.power_source('J_BAT.1', volts=3.7, capacity_a=2.0, name='battery')
board.power_convert('U_BOOST', '1', '5', volts=5.0, efficiency=0.9)
board.power_load('J_LED.1', {'leds': 0.55, 'host': 0.25}, sources=('usb',))
board.power_load('U_AMP.7', {'play': (0.3, 0.6), 'idle': 0.01}, sources=('usb',))
board.power_capacity_margin(20, reason='USB port budget')
board.load_tolerance(net='5V_LED', max_drop_v=0.5, requirement='led-drop', reason='LEDs need 4.5 V')
```

- The budget is re-derived whenever the product changes, because figures copied from an earlier revision go wrong
  silently (more LEDs, a smaller pack, a new radio). Each load figure needs a source: a datasheet, a measurement or
  an explicit planning value marked "measure at bring-up".
- A source whose limit depends on the state takes a table: `capacity_a={'before': 0.1, 'enumerated': 0.5}` for a USB port. The
  loads then name the same modes.
- Easily forgotten loads include LED idle current, backlights, a radio's average and burst current, every
  processor and the quiescent current of regulators.
- The battery is rated by its supplier's continuous rating rather than a generic figure. When that rating is
  unknown, a conservative value is declared and a requirement stays open.
- A weak source is modelled explicitly. A default-current USB port (0.5 A) with a charger that supplements from the
  cell needs no extra parts, but the firmware must apply the battery limits, which is recorded as a requirement.
- Converters have silicon limits (switch or valley current) that bound the output at low input voltage, so the
  worst mode is checked at the lowest cell voltage rather than at nominal.

### Limits set by parts

Current-limit switches and charger limits are resistor choices. They are stated with `limit_resistor`, either against
the load they protect (`load=`) or as an explicit value (`amps=`) when the limit is deliberately looser than the
load. Raising a limit is a resistor change, after which the upstream converter and source need checking again.
`rated` checks a pin's voltage in every tree, `dissipation` a converter's temperature and `pulled` a pull resistor.

Circuit intent covers further limits ([circuit/README.md](circuit/README.md)). The mode expectation `ratings(ref)`
checks a FET's |Vgs| and |Vds| against its limits at every solved corner. `reverse_polarity(..., backfed=True,
guard=REF)` also checks gate protection where a charger can hold the protected line up, and the guard's drive in
the operating modes.

A part's datasheet needs (a bypass capacitor per supply pin, a series inductor, a pull-up) are stated on its device
model and checked on every board that fits the part ([circuit/datasheets.md](circuit/datasheets.md)). A need can
also bound the routed copper to its provider with `path_mm`, `loop_nh` and `returns`. `pcbdc run` measures the saved
copper and blocks a seed whose Hard rows fail or stay unverified. A path through a plane is not measured and stays
unverified.

### Copper

- **Width rules** (`board.route_net(net, width_mm=, preferred_width_mm=)`): `width_mm` is the hard minimum and
  `preferred_width_mm` is what the router aims for. `power_width` requires a share of the net at its preferred width,
  and `power_width_current` and `ampacity` judge the saved copper against the current it carries (IPC-2221).
- **Links** (`board.link(id, a, b, layer=..., reason=...)`) route a high-current hop first, on one layer and
  without vias. They suit converter-to-converter and connector-to-converter hops. A link can fail, for example when
  one end has no copper on the link's layer, and the router then routes the net normally; the case report shows which
  happened.
- **One layer for high-current paths.** Every layer change adds vias, and routed vias are laid at signal size first.
- **Via sizes by current** (`board.via_current_table`) enlarge vias after routing where they fit. A via that cannot
  grow stays small, so the ampacity rows for small vias on power nets need a look.
- **Shared trunks.** The power audit adds the currents of every branch through a piece of copper, per mode, so two
  loads that are never on together are not added. `board.power_trunk(net, amps=... or diversity=..., reason=...)`
  states the trunk current when the real figure is known; it never goes below the largest single branch.
- **Inner layers.** Thin inner copper carries about half, so a neck that passes on an outer layer can fail ampacity.
  `route_net(..., neck_min_mm={'In1.Cu': 0.8})` makes a width a hard minimum on that layer, necks included. Where it
  does not fit, the router takes another layer or leaves the connection open, never thinner.
  `trunk_min_mm={'F.Cu': 0.8}` replaces the minimum the compiler derives from the power budget for the copper away
  from pads. Both are per layer.
- **Paired power pins** (VBUS, VSYS, BAT or SW on two adjacent pins of a charger or converter) share the current
  only if both are joined to wide copper, so a pin left on a thin escape needs attention.
- **Short necks** (a pin stub between a pad and wide copper) are rated by conduction, not as long traces, while a
  long thin run still limits. An ampacity failure at a short stub is resolved by looking at the copper beyond it
  before widening anything.
- A track inside a cell that cannot be widened because the IC's own pad is in the way indicates that the current is
  too high for the package. The remedy is a lower current or another part, not more copper.
- **Ground planes.** `board.plane(gnd, layer='B.Cu')` pours a net over the whole board. On boards with pours on
  several layers, `prefer_access_vias=True` asks package access for vias into the pour instead of relying on the
  bare pad. `route_net(gnd, require_explicit_copper=True)` demands a real track and via tree among the terminals, so
  a filled zone alone never counts as the connection.

### Pairs and controlled impedance

- **Pairs** (`board.diff_pair(a, b, gap_mm=, max_skew_mm=, max_uncoupled_mm=)`): the router splits the pair into
  two tracks at the declared gap, and the KiCad check measures skew and the length where they run apart.
- **Critical nets** (`board.net_class(net, kind, max_length_mm=, max_area_mm2=, max_vias=, layers=, away_from=,
  pair=)`): a switch node, a crystal line, a feedback trace or a sense input is classified with the limits its part's
  layout section or reference design gives, and the KiCad check measures the saved tracks against each one. The
  class does not steer the router: `route_net(layers=, priority=)` and a cell holding the parts at their reference
  offsets do that. The circuit coverage line counts the nets on a `switching_supply` `sw` or `fb` pad, a
  regulator's feedback port and a crystal's pads that have no class yet (`critical_nets`), and `summary.md` shows a
  table of each classified net per seed.
- **Signals through series parts** (`board.signal_path(name, driver, receiver, through=['R_DP'], source_within_mm=3,
  max_length_mm=, max_vias=, pair=)`): a class and a pair see one net, so the copper on the driver's side of a
  termination resistor escapes them. A path measures all its nets together and holds the resistor at the driver
  (`source_within_mm`) or a filter at the input it serves (`sink_within_mm`).
- **Pads to their plane** (`board.plane_path(['U1.81'], min_vias=9, min_width_mm=0.3, reason=)`): KiCad calls a pad
  connected when one thin track takes it to one via, and the width checks see only declared rails. This counts the vias
  each pad really has to a filled zone on another layer. Declare it for the ground pads of ICs and converters, the catch
  diode and the TVS. To get the copper: `board.cell(ref, {}, vias=[...])` with `allow_via_in_pad` for an exposed pad,
  a ground pour on the parts' layer, or `route_net(gnd, preferred_width_mm=)`. The circuit coverage lists the IC ground
  pads without one (`ground_pads`).
- **Vias under solder paste.** An open via inside a paste aperture drains the solder of the joint. The check measures it on
  every board and lists them in the soft row `paste-vias`: put the vias between the apertures of a split paste pattern, or
  order them filled and capped and say so with `allow_via_in_pad(ref, pins, treatment='filled-capped')`, which
  `pcbdc export` writes into the package as `ORDER-INSTRUCTIONS.txt`.
- **Nets kept away from a part** (`board.keep_nets_out('U3', [vbat, sw], margin_mm=1, reason=)`, or a polygon): no track, via
  or pour of these nets under a sensor or in another region, while the ground plane may pass. The router obeys it and the
  saved board is checked; the placer does not know it.
- **Where a sense track joins** (`board.sense_tap('U5.5', 'C_OUT.1', reason=)`): a feedback or Kelvin pin shares its net with
  the current it measures, so a track that joins on the way is connected and wrong. The check takes the copper at the named
  pad away, and the sense pin must then reach no other pad (`also=` names those of the sense line itself).
- **Impedance** (`board.impedance(net, ohms=50)`, or `board.impedance((a, b), ohms=90)` for a declared pair) is
  declared for every net whose impedance a standard or datasheet states, such as USB, Ethernet, an antenna feed or a
  fast clock over a long run. Slow signals do not need it, since it only costs layer and width freedom. It is decided
  twice: at compile time from the declared width and gap on each layer the net may use, reporting the width that
  would meet the target when the declared one does not, and again on the saved board from the widths actually laid.
  Changing `route_net(width_mm=)`, the pair's `gap_mm` or `layers=` until the compile row passes lets the router
  lay the net correctly.
- **Stackup numbers come from the board house.** `Stackup(dielectric_mm=, dielectric_er=, mask_mm=, mask_er=)` takes
  the prepreg and core thicknesses and the permittivity the house uses for impedance at the frequency in use, from
  its stackup table rather than a generic FR-4 value. A permittivity typed in as a default moves a 90 ohm pair by
  several ohm, and pcbdc cannot tell. Without `dielectric_er` the rows are unverified and name the field. Every such
  message (compile-time impedance, `pcbdc sim --layout`, `pcbdc sim --budgets`) names the exact argument and a
  typical value as an example, and pcbdc never applies one by itself. The typical values below help to recognise a
  board house's figures and are not to be copied:

  | `Stackup(...)` argument | Typical | Varies with |
  |---|---|---|
  | `dielectric_mm` | 1.51 (2 layers, 1.6 mm); 0.2104, 1.065, 0.2104 (4 layers, 1.6 mm) | the house's prepreg and core choice |
  | `dielectric_er` | FR-4 4.2 to 4.6 at 1 GHz (prepreg often lower than core) | glass style and resin content, frequency |
  | `loss_tangent` | FR-4 about 0.02 | laminate grade |
  | `mask_mm`, `mask_er` | 0.01 to 0.03 mm; 3.3 to 4 | mask type and the house's process |

- **Solder mask widens the answer.** With a mask stated, the impedance of an outer-layer line is a bound of about
  13 % width rather than a value, so a tight window there stays unverified. Inner layers between two planes
  (stripline) give a narrow answer. The formulas, their ranges and what they ignore are in
  [simulation.md](simulation.md), level 2.

---

## 7. Reusable circuits and parts with functions

**Components** ([components.md](components.md)) are reusable circuits: a definition in a library module (parts,
values, inner nets, checks that hold on any board, a reference layout) and its integration on a board (reference
designators, positions, the board nets on its terminals). A component suits anything that would otherwise be copied between
boards: a regulator with its capacitors, a USB port with its protection, a processor module with its support parts.
Each integration is checked (`component:NAME`): every terminal used, no inner net reached from outside.

**Parts with functions** ([functions-and-parts.md](functions-and-parts.md)) declare which pads carry which signal
of which interface (`SPI`, `I2C`, `UART`, `USB2`, `Supply`, ...). Boards then wire ports with
`board.connect(...)`, and the check verifies from the netlist alone that each function is completely wired, that
mated ports meet signal for signal, and that implied circuitry (I2C pull-ups, decoupling) exists.
`pcbdc receipts BOARD` writes what it looked at.

A one-off two-pin part is fine declared pad by pad with `board.part`. Functions pay off for parts with buses and
multiplexed pins, where the check catches real mistakes such as TX wired to TX or a pin that cannot carry SPI0.

**Simulation** ([simulation.md](simulation.md)) is for the few questions that depend on time or frequency: does a
power latch hold after the button is released, does a rail overshoot at plug-in, where is an RC or active filter's
corner, is the supply impedance low enough over a band. A contract answers "is it wired as meant", a mode "where
does it settle"; a transient or AC expectation answers "what happens on the way". It is declared on a mode
(`board.circuit.transient`, `board.circuit.ac`) and run with `pcbdc sim BOARD`. The cost is models: each diode and
transistor involved needs a SPICE model whose source someone compared with the datasheet, or a declared `ideal`
approximation. A model that nobody reviewed is the trap: its pass would mean nothing, so pcbdc never gives one, and the row stays
unverified (a Hard row then blocks). A question that a mode already decides (a level, a margin, a current) is better
left to the mode, which is exact over every tolerance corner and needs no models.

Simulation also says where copper matters ([simulation.md](simulation.md), "From results to layout"). Before
layout, `--budgets` turns each expectation into budgets on the connections it depends on, in millimetres at the board's
stackup. The criticality list is read top down: the first nets are those whose pins and capacitors the floorplan
must put together. After routing, `pcbdc sim BOARD --layout <seed>` names the tracks that account for a failure,
with the action that helps; `--sim-feedback 2` in a run moves the parts automatically when the cause is distance and
the models are reviewed. Everything else it finds is a proposal to paste or ignore.

---

## 8. Scoped layout strategies

`board.layout_strategy(kind, parts=/groups=/region=/nets=, ..., reason=)` turns a placement or routing strategy on
for part of the board only. A recipe option of the same name applies to the whole board.

| Kind | What it does | Use when | Cost and limits |
|---|---|---|---|
| `placement-trials` (`trials=K`) | Re-places the scope K-1 more times with everything else frozen, costs each placement by a quick plan and keeps the cheapest one that breaks no distance limit. | One crowded area keeps failing while the rest of the board is fine. | A trial takes about 20 to 40 s. It does not fix an over-full area, where every trial fails. |
| `congestion-feedback` (`rounds=N`) | Re-runs the whole case with placement halos around opens inside the scope. | Opens cluster in one area that has some slack. | Each round re-runs the whole case, which takes minutes, and it rarely helps. Fixing the cause is preferable. |
| `power-feedback` (`rounds=N`) | Re-runs with placement pulls on failing power legs in the scope. | A power leg fails drop or ampacity because of distance. | The cost is the same as above, and it does not fix a missing link or a wrong layer. |
| `fanout-first` | Escapes the scoped fine-pitch parts before routing. | Fine-pitch parts must escape before anything else claims the space. | The built-in recipes already do this for packages they judge fine-pitch. |
| `free-module` | Places a module in a region, with its `attached_cutout` travelling with it as a keep-out and then becoming a real hole. | Choosing the module position is part of the problem. | Anything defined in absolute coordinates around the module, such as patches and zones, stays behind. |

```python
board.layout_strategy('placement-trials', trials=4, parts=port.refs() + midi_in.refs(),
                      reason='Corner with a 0.4 mm controller, a source switch and two connectors')
board.attached_cutout('U_MOD', MODULE_CUTOUT, reason='Module underside parts')
```

Notes:

- Placement trials rank by plan cost only, and their guard rejects trials that break a hard distance limit. A trial
  plan with no conflicts does not guarantee a routed board.
- Freezing everything else makes a trial's cost difference attributable to the scope.
- Feedback rounds are expensive, so at most one round is used, and only when the failing area lies inside the scope.

---

## 9. Reading a failed run

Start with the summary for each case. The [run guide](flow.md) explains the summary and `case.json`.
[Troubleshooting](troubleshooting.md) lists common symptoms and remedies.

1. Group opens by net and pad. For each failed hard requirement, record the worst location and count
   how often it occurs across seeds. Repeated failures in one area suggest a problem with the design.
   If locations vary, a few more seeds may help.
2. Inspect the affected pads and nearby copper in the final `.kicad_pcb` file or the `unresolved` PNG
   beside it. Compare the available space with the route each pad needs. Common problems include
   a pin wedged between a neighbour and a corner pad with no via room, a width rule that cannot enter the pad, a
   lane blocked by parts that wandered into it, a part turned so that its assigned pins face away, and copper
   fragments that stop short of a pad because an escape or stub was removed.
3. Placement is checked before routing. Off-slot cell members, refused authored copper and fixed-anchor conflicts all
   show up in `pcbdc place`, and `no-legal-pose-found-in-sampled-domain:REF` means that the part's zone is full.
4. Timings are checked. Placement time that rises across runs means that trials or feedback rounds are re-running
   cases.
5. The lesson is written into the source next to the decision ("free rotation turned this IC: 10 opens"), so that the
   next person or agent does not undo it.

A run is stopped early when the first seed's placement or the pin-swap stage fails, because the remaining seeds fail
the same way.

### Saved run data

The recipe option `artifacts` (flag `--artifacts`) sets how much a run keeps; the default is `lean`:

| Level | Kept |
|---|---|
| `lean` (default) | A seed that ends complete without stage failures is pruned to its result: `case.json`, the final board with its KiCad project, check, connectivity, DRC, rules, request and review evidence, its `.pcst` state and pictures, and the placement checkpoint. What was pruned is listed under `artifact_pruning` in `case.json`. Failed or partial seeds keep everything. |
| `stages` | Every stage's checkpoint, check and pictures, and a copy of the sources (at `lean` only with `--replay`). |
| `planner` | `stages` plus the planner's internal geometry. |
| `all` | Every stage view, planner and access diagnostic. |

`lean` also writes compactly: a check row refers to its `<stem>.connectivity.json` by name and SHA-256; read
either form with `pcbdc.artifacts.load_check`. Identical files are hard links.

---

## 10. Common design mistakes

- A floorplan swap is proposed without checking widths, connector depths and pin sides.
- A part is freed without carrying over what its fixed pose implied (relation, exit, rotation).
- Zones are narrowed run after run to dodge collisions.
- Escape copper is hand-drawn for one stubborn pin. It tends to disagree with the router's own model and fails the
  final check, whereas the pin's side, rotation, room or width rule can be fixed instead.
- Touching rectangles of the same net and priority lie on one layer (patches of plane). KiCad rejects intersecting
  zones, so they need a gap or a merge.
- Plane patches cover a module's ground pins, and the vias around the patch starve the pins' thermal relief.
- Feedback rounds are the default, at minutes per round for rare gains.
- Several changes go into one run.
- Budgets are copied from an earlier product.
- Zero opens is read as "ready to order". It means routed, and hard requirements, DRC warnings, the parts and the
  datasheets still need a person's review.

---

## 11. Checklist for a new board

- [ ] Area arithmetic done; lanes reserved for trunks and buses.
- [ ] Connectors fixed by the enclosure; modules beside their partners, cutouts attached.
- [ ] Dense ICs turned so pin sides face their partners; rotation fixed where pins are side-assigned.
- [ ] Processor pins declared with `mcu_pins` (multi-pin PIO buses as blocks or fixed); pin swaps permitted.
- [ ] Reference cells for every converter loop, switch and decoupled IC; no cell copper reaching outside.
- [ ] Links for each high-current hop on one layer; via table declared; paired power pins considered.
- [ ] Power budget re-derived: every load sourced, battery at its continuous rating, weak-source mode stated.
- [ ] Local checks pass; `pcbdc place` clean (legal, at slot, nothing refused).
- [ ] 4 to 6 seeds; failures tabulated; one change per run; lessons recorded in the source.

---

## 12. From a routed board to manufacturing files

A routed seed that KiCad has checked is exported with `pcbdc export SEED_DIR --output OUT`. The export refuses a board
whose stored check does not belong to the exact file, has an open or DRC error, or has a blocking requirement.
`--quote-only` writes a package for a price quote anyway and records why; it is never a release. Several boards go
onto one panel with `pcbdc panel` and are exported from the panel directory. [manufacturing.md](manufacturing.md)
describes the files and the manifest, and the points of the source that the export depends on:

- Purchased parts come from the selection database (`selections.json`). Parts the source declares can be imported
  with `--add-source-assignments`; the selection database is otherwise never changed by an export
  ([parts-and-cost.md](parts-and-cost.md)).
- The assembly house places parts by its own footprints. `pcbdc parts orient BOARD` measures the rotation and offset
  correction for each part and footprint into `orientations.json`, and a full export needs a decided record for
  every assembled part.
- Every board carries pad-1 marks on the silkscreen beside parts whose orientation matters, which help to verify the
  house's placement preview. `pad1_marks: false` in the request turns them off.
- Zero opens and a passing export gate do not establish production readiness: undeclared requirements, part
  suitability and mechanics remain a person's review.
