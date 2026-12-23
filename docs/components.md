# Components: definition and integration

A component packages a circuit for reuse across boards. Its **definition** describes the parts and wiring
they share. An **integration** connects that circuit to a particular board.

Components use the [parts and interfaces](functions-and-parts.md) described in section 7 of the
[board design guide](guide.md). The implementation is in `python/pcbdc/components.py` and the
`Board.integrate` and `Board.component_report` methods in `python/pcbdc/board.py`.
See `tests/test_components.py` for examples.

## Shared and board-specific details

A regulator and its capacitors, a protected USB-C port or a processor module can each form a component.
The table shows which details belong in the library and which depend on the board.

| | Definition | Integration |
|---|---|---|
| Lives in | a library module, shared by boards | the board file |
| Says | what the circuit is and what it offers | how this board uses it |
| Parts | every part, with value and package | reference designators, positions, placement regions |
| Nets | inner nets by local name; terminals by role | the board net on each terminal; names of inner nets |
| Checks | facts that hold on any board: pull defaults, series parts, converter paths, ratings, how close a capacitor must sit | budgets and loads, links, routing policies, pin functions of a processor |
| Layout | the reference layout: cells in the frame of their owner part, pin escape room | where the owner goes; `layout=True` to take the reference layout; cells of its own for fixed parts and connector exits |

A definition holds no reference designator, no board net name and no board coordinate (a reference cell is
written in the frame of its owner part, as a datasheet layout is). An integration adds no
part to the component and changes no value: a different circuit is a parameter of the definition or a
different definition.

## A definition

```python
from pcbdc.components import component

@component(
    'AP22653 current-limited switch',
    terminals=dict(vin='supply input', gnd='ground', en='enable, active high', out='switched and limited output',
                   fault='fault flag, open drain, active low'),
    optional=('fault',))
def limited_switch(c, *, limit, out_cap=('22uF 10V', '0805')):
    """AP22653 load switch: current limit set by one resistor, off by default."""
    n = c.nets
    c.add('U', AP22653).pins(**{'1': n.vin, '2': n.gnd, '3': n.en, '4': n.get('fault'), '5': n.ILIM, '6': n.out})
    c.main('U')
    c.add('R_ILIM', R(limit)).pins(**{'1': n.ILIM, '2': n.gnd})
    c.add('R_EN_PD', R('100k')).pins(**{'1': n.en, '2': n.gnd})
    c.add('C_IN', C('100nF 16V')).pins(**{'1': n.vin, '2': n.gnd})
    c.add('C_OUT', C(*out_cap)).pins(**{'1': n.out, '2': n.gnd})
    c.pulled('U.3', 'down', reason='switch stays off until its enable is driven')
    c.decouple('U.1', 'C_IN', maximum_mm=3.0, reason='input capacitor at the switch input')
    c.power_convert('U', '1', '6')
```

| In the body | Meaning |
|---|---|
| `terminals=` | The nets the component shares with the board, each with a one-line description. `optional=` lists those a board may leave unconnected; `c.nets.get(name)` is then `None`. |
| keyword parameters | Values and options. `limited_switch(limit='51k')` returns the definition with them set; an unknown name is an error. |
| `c.add(local, part)` | A `pcbdc.functions.Part` under a local name (`U`, `R_ILIM`). Returns the placed instance, as `Board.add` does. |
| `c.nets.NAME` | A terminal's board net if `NAME` is a terminal, otherwise an inner net, created on first use. Convention: terminals lowercase, inner nets uppercase. |
| `c.main(local)` | The part the component is built around. The integration's `pins`, `use`, `unused` and port attributes go to it. |
| `c.export(name, port)` | Offers a typed port of an inner part (`j.usb`) as a port of the component, for `Board.connect`. |
| `c.integrate(definition, name, connect=...)` | A component inside this one. Its terminals connect to this component's nets by name. |
| `c.pulled`, `c.series`, `c.decouple`, `c.pin_proximity`, `c.rated`, `c.dissipation`, `c.power_convert`, `c.power_series`, `c.limit_resistor`, `c.owns`, `c.exclude`, `c.fanout`, `c.allow_via_in_pad`, `c.allow_overhang`, `c.hand_assembled` | The `Board` call of the same name, with local part names and local `PART.PAD` pins. Requirement ids carry the instance name, so two instances never collide. |
| `c.reference_cell(owner, slots, reason=..., area=..., ...)` | The circuit's own layout around one of its parts, with the arguments of `Board.cell` in local names. Recorded; applied when the board integrates with `layout=True`. |
| `c.reference_escape_room(local, reason=..., depth_mm=..., sides=...)` | Pin escape room a part needs on any board (`Board.escape_room`). Applied with the reference cells. |
| `c.board`, `c.ref(local)`, `c.pin('U.3')` | For any other `Board` call. |

The body runs when a board integrates the definition, so it may branch on its parameters and on which
optional terminals are connected.

## An integration

```python
host = board.integrate(
    limited_switch(limit='51k'), 'HOST', nets,
    connect=dict(vin='5V_SYS', gnd='GND', en='HOST_5V_EN', out='HOST_VBUS'),
    place={'U': At(90, 30, 0)}, where=InRegion((80, 25, 99, 45)), module='usb/host',
    group='Host port switch with its support parts')
host.cell('U', {'C_IN': (-3.0, -0.47, 270), 'R_ILIM': (1.14, 3.2, 270)}, reason='capacitor and limit resistor at their pins')
host.limit_resistor('R_ILIM', lambda ohms: 25500 / ohms, load='J_USB_HOST.A4', reason='limit matches the declared load')
```

| Argument | Meaning |
|---|---|
| `name` | Instance name. Local part `CLASS_ROLE` becomes reference `CLASS_NAME_ROLE` (`R_ILIM` in `HOST` is `R_HOST_ILIM`, `U` is `U_HOST`); inner net `ILIM` becomes `HOST_ILIM`. An inner component adds its own name (`U_HOST_SW`). |
| `nets` | Mapping from a net name to the board net, creating it if needed (a board's own namespace object). Default: board nets by plain name. |
| `connect` | `{terminal: net or net name}`. A missing required terminal or an unknown one is an error. |
| `place`, `where` | `{local part: placement}` and the placement of every other part. Dotted names reach inner components (`'SW.U'`). A part with neither is an error. |
| `refs`, `net_names` | Explicit reference or net name for a local part or inner net (`{'J': 'J_USB_HOST'}`). |
| `module` | Module label of the parts; `c.add(..., module='bypass')` appends a sub-group. |
| `group` | A reason makes the parts one functional group for placement. |
| `layout` | `True` applies the definition's reference layout, inner components included: its cells (the members then follow their owner anywhere on the board, whatever `where` says) and its escape rooms. Default `False`: the layout is only recorded in the manifest. |

The returned object answers `ref`, `pin`, `net`, `part`, `refs()`, gives ports as attributes (`host.usb`),
inner components by index (`port['SW']`), and takes the board-specific statements in local names: `place`,
`cell`, `escape_room`, `pins`, `leave_open`, `use`, `unused`, `limit_resistor`, `power_load`, `group`.

A processor shows the division most clearly. Its definition adds the module, the bulk capacitor, the boot
resistor and the test pads, and binds supply, USB and debug pads. The board then gives it a pin map:

```python
mcu = board.integrate(mcu_module, 'MCU', nets, connect=..., place={'U': MCU_AT}, where=...)
mcu.pins(**{f'GP{gpio}': nets[net] for gpio, net in MCU_GPIO.items()}).leave_open()
spi = mcu.use('spi', SPI.controller(miso='GP0', cs='GP1', sck='GP2', mosi='GP3'), instance=0)
```

## Component checks

Each integration, inner ones included, is one requirement `component:NAME` (class Hard, check `netlist`),
evaluated with the function checks at compile time and by `Board.component_report()`:

| Rule | Example it catches |
|---|---|
| Every connected terminal is used by a pad of the component. | A definition that declares `fault` but never wires it; a board that connects a terminal the chosen parameters do not use. |
| Every inner net touches only pads of the component. | A board part attached to `HOST_ILIM` by name. What the board needs must be a terminal. |
| Every inner net reaches at least two pads. | A misspelt inner net name in a definition. |
| A terminal is not bound to one of the component's own inner nets. | `connect=dict(out='HOST_ILIM')`. |

Unknown or missing terminals, unknown parameters, duplicate instance names and parts without a placement
are errors when the board is built. The parts' own function checks (`part:REF`, `function:NAME`) apply
unchanged, and every check a definition declares is an ordinary requirement of the board.

The manifest gains `design_intent.components`: per integration its definition, parameters, parent, parts
(local name to reference), terminals and inner nets (to board nets) and ports. `pcbdc.components.markdown(board)`
renders that as a table. Parts are also tagged for the functional view (`functional_block`) by instance path.

## Choices and limits

- A definition is a Python function. It can loop over channels or omit parts for an unused terminal.
- The definition adds each decoupling capacitor explicitly. The part model’s
  [datasheet requirements](circuit/datasheets.md) check its value and connections on every board
  that uses the part.
- A definition ships its layout as reference cells; a board opts in per integration (`layout=True`), so
  boards that lay the same parts out themselves keep working. A board cell and a reference cell for the same
  part are both passed on; do not declare both.
- Terminals are named nets with a description. Voltage and current of a terminal are not typed, so a
  component on the wrong rail is caught only by the `rated` checks its definition declares.
- Purchasing choices are not part of a definition. The board (or project) assigns candidates by value and
  footprint.
- An integration lowers onto the authoring calls of `Board`; cells and escape rooms are what the placer sees.

## Reference layout: cells and pin escape room

A definition can carry the layout its circuit needs on any board: cells (members at exact offsets from an owner)
and pin escape room.

```python
@component('TPS61023 boost', terminals=...)
def tps61023_boost(c, ...):
    ...
    c.reference_cell('U', {'L': (0.0, 3.9, 0), 'C_IN': (-2.9, 1.3, 180), 'C_OUT1': (-0.1, -2.3, 180)},
                     area=(-6.8, -4.3, 5.3, 5.5), reason='inductor between VIN and SW, capacitors at their pins')

boost = board.integrate(tps61023_boost(...), 'BOOST', nets, connect=..., layout=True,
                        place={'U': InRegion(POWER_COLUMN, rotations=(0, 90, 180, 270))}, where=InRegion(POWER_COLUMN))
```

A cell is one rigid body. The native placer gives a free owner a pose (position and rotation) only where
every slot of its cell is legal: on the board, clear of cutouts, exclusions and the parts already placed. The
members are attached in the same step, so parts placed later meet the real cell and not a reserved ring, and
the cell moves and turns with its owner during annealing. Inside a cell no halo and no courtyard margin
applies. The cell of a fixed owner is attached before any free part is placed. If no pose in the owner's
domain takes the whole cell, the owner is placed alone, the slots that fit are attached, and the placement
report names each refused slot with its blocker (`joint.cells.refusals`, for example
`C_CHG_REGN @ U_CHG: courtyard or reserve of U_MCU`); those parts fall back to the slot solver.

Pin escape room (`Board.escape_room(ref, reason=..., depth_mm=None, sides=None)`) is a band in front of
each pad row of a part. The compiler derives one band per row from the footprint: a row is the connected pads
whose outer end lies on the bounding box of the pads (so a centre pad asks for nothing); the default depth
lets half the row leave sideways at track width plus clearance, between 0.5 and 2 mm (six pads at
0.15 / 0.15 mm: 0.9 mm). The bands are anchored component exclusions with a reason that starts with
`escape:`. For the placer a band is closed to every part except the anchor's own (owned parts, cell members),
and the whole band must lie on the board and outside cutouts. It is part of legality from the first legal
placement on, not only a cost during annealing.

Who may stand in a band: the anchor's own parts (owned parts, cell members) and any part joined to it by a
small signal net (at most six pads, not a plane net): the protection array at a port, a series resistor.
`Board.escape_rooms(reason=..., min_pads=8, exclude=())` gives every part with that many connected pads a
room it has not declared, at the default depth or, if deeper, the ring zone of its declared fanout. For a
fixed part a default band that would leave the board or meet another fixed part is dropped and listed.

Derived cell areas and compile-time checks (`intent.py`). `area='auto'` on a cell lets
the compiler reserve the box around the owner's and the members' courtyards at their slots, plus one lane
(the copper grown by the clearance) for each track or via of the cell that leaves that box. The compiled
manifest lists, under `layout`, what is already wrong before any placement:

| Finding | Severity |
|---|---|
| two bodies of a cell overlap at their slots | error |
| a slot of a fixed cell leaves the board or overlaps another fixed part | error |
| a declared escape room of a fixed part meets the edge or another fixed part | error |
| copper of a movable cell outside the area and lanes the cell reserves | warning |
| a default escape band dropped on a fixed part | info |

A derived area is exactly the cell. If a hand-drawn area was wider on purpose (room beside the cell for
parts that are not members), `auto` gives that room up; keep the drawn area then.

| Limit | |
|---|---|
| Bands of two parts may overlap each other | Two packages can face each other at one band depth. |
| Routing | The band reserves room for parts, not copper: foreign tracks may still cross it. |
| Rows inside the pad bounding box | Inner rows of a two-row package get no band of their own. |
| A fixed part whose band leaves the board | Reported as `fixed-anchor-conflict:REF`, like any illegal fixed pose. |
