# Quick reference

The [design guide](guide.md) shows how to use the board methods, and the [run guide](flow.md) explains
how commands and options affect placement and routing.

`python3 tests/test_docs.py --tables` generates the method, command, option and engine tables from the
code. The documentation tests check for missing and obsolete entries.

## The board file

```python
from pcbdc import At, Board, InRegion, Outline, Pin, Stackup   # every name a board file needs

def build(**arguments):                                        # --build-arg NAME=VALUE of pcbdc run passes them
    board = Board('name', outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))), stackup=Stackup(4))
    ...
    return board
```

`Board(name, width_mm=None, height_mm=None, layers=None, *, outline=None, stackup=None, fabrication=None, root=None)`
creates a board called `name`. It takes either `outline=` or `width_mm` and `height_mm`, and either `stackup=` or
`layers=`. Lengths are in millimetres and angles in degrees, and y grows downward as in KiCad. Pins are written
`'REF.PIN'` with the footprint's pad number. A declaration mistake raises `DesignError` at the line that made it.
Most methods return the board, so calls can be chained. A board file may read `board.nets`, `board.components`
and `board.intent`.

## Board methods

The groups follow those in `python/pcbdc/board.py`.

<!-- generated: board -->

**Nets and parts**

| Method | Meaning |
|---|---|
| `net(name, rail=None)` | Declare a net and return it; `rail=PowerRail(...)` marks a supply and gives its voltage range. |
| `part(ref, value, footprint, pins, at, module, side='F', population=None)` | Declare a part and return its `Component`; bind its pins with `.pins(NAME=net)`. |
| `add(part, ref, at, module, *, value=None, footprint=None, side='F', population=None, cls=Hard)` | Declare a part from a part description (`pcbdc.functions.Part`), which knows its pins and what they do. |
| `functions` | The parts declared with add(): board.functions['U1'] is the placed instance with its ports. |
| `connect(name, *ports, reason='', cls=Hard)` | Declare that ports belong together (an SPI controller and its peripheral): pads still unbound get the net their mate is on. |
| `series(*refs)` | Declare two-terminal parts a signal passes through (series resistor, link, ferrite); connect() treats the nets on both sides as one. |
| `integrate(definition, name, nets=None, *, connect=None, place=None, where=None, module=None, refs=None, net_names=None, group=None, layout=False)` | Put a reusable sub-circuit (a definition from `pcbdc.components`) on this board and return its integration. |
| `mcu_pins(target, *, table)` | Start declaring what a microcontroller's signals need and let pcbdc choose the pins (pin_plan.py). |
| `replay_pin_map(path)` | Use exactly the pin assignment recorded in an earlier pin-map.json instead of choosing again. |

**Assets and footprints**

| Method | Meaning |
|---|---|
| `asset(relative)` | The path of an asset file: in the project's asset folders, or under `root` for a board built with one. |
| `footprints_from(folder)` | Register every KiCad footprint under an asset folder as 'Library:Name': folder/<Library>/<Name>.kicad_mod, or folder/<Library>.pretty/<Name>.kicad_mod. |
| `footprint_asset(identifier, source)` | Register one KiCad footprint file (.kicad_mod) as 'Library:Name' and return that identifier. |
| `step_model(ref, file, *, offset=(0, 0, 0), rotation=(0, 0, 0), policy='replace')` | Attach a STEP file from the asset folder 'models' (assets/models under `root`) to one part, for the 3D view only. |
| `step_models_for(footprint, file, **transform)` | Attach the same STEP file to every part that uses a footprint (see step_model). |
| `frozen(relative, *, section, pin_map=None)` | Load recorded data from an asset file into the board's input: JSON {provenance, <section>: {...}} with section 'placement' (guidance for the placer) or 'routing' (for example a power tree). |

**Sourcing and assembly**

| Method | Meaning |
|---|---|
| `sourcing(ref, *, manufacturer='', mpn='', datasheet='', alternates=(), reviewed=False, kind='component', note='', **metadata)` | Declare what to buy for a part: manufacturer, exact part number, datasheet, alternates. |
| `supplier(ref, *, lcsc, jlc_class, **extra)` | Declare the assembly house's own part number (LCSC code) for a part and its class there: 'Basic', 'Preferred' or 'Extended'. |
| `part_spec(refs, *conditions, function=None, subcategory=None, package=None, reason)` | Declare what a part must be, independently of the part chosen: the card it is bought against. |
| `assembly_flags(ref, *, exclude_from_bom=False, exclude_from_position_files=False)` | Declare that a part stays out of the bill of materials or the pick-and-place file (a part soldered by hand, a pad that is only copper). |
| `net_tie(ref, a, b, footprint, at, module, *, reason, side='F')` | Declare a net tie: two nets that stay separate for routing and checking but meet in copper at one place, inside the tie's footprint (a sense line taken from a capacitor pad, a ground joined at one point). |

**Fixed poses**

| Method | Meaning |
|---|---|
| `pin_poses(poses)` | Fix parts at given poses {ref: (x_mm, y_mm, rotation_deg)}, replacing their placement domain. |

**Relative placement**

| Method | Meaning |
|---|---|
| `relate(kind, a, b=None, *, target_mm=None, weight=None, reason='')` | Declare that two parts or pins belong close together, and in what role. |
| `relative_placement(id, a, b, *, dx_mm=None, dy_mm=None, max_distance_mm=None, slack_mm=0.0, reason)` | Declare where part b sits relative to part a (footprint origins, board axes). |

**Cells**

| Method | Meaning |
|---|---|
| `cell(owner, slots, *, reason, tracks=(), vias=(), keepouts=(), copper_keepouts=(), area=None, exits=(), follow=False)` | Declare a placement cell: parts at exact positions around an owner part, as {ref: (dx_mm, dy_mm, rotation_deg)} in the owner's own frame at rotation 0. |

**Exclusions and mechanical allowances**

| Method | Meaning |
|---|---|
| `exclude(region, *, anchor=None)` | Declare a keep-out region (`pcbdc.physical.Exclusion`: no parts, no copper, or a height limit). |
| `cable_corridor(ref, *, width_mm, depth_mm, mouth_offset_mm, reason)` | Declare a rectangle in front of a connector's cable mouth that stays free of parts, on both sides. |
| `attached_cutout(ref, polygon, *, reason)` | Declare a board cutout that belongs to a part (the clearance under a module), as a polygon in the part's own frame (footprint origin, rotation 0). |
| `allow_overhang(ref, *, maximum_mm, reason)` | Declare that a part may reach past the board edge by up to maximum_mm (an edge connector). |
| `geometry(ref, geometry)` | Declare the real body of a part (`pcbdc.physical.PackageGeometry`: outline, height, source). |

**Groups and ownership**

| Method | Meaning |
|---|---|
| `owns(owner, *members)` | Declare that parts belong to an owner part (its decoupling capacitors, its pull-ups): the placer keeps them with it. |
| `group(name, *references, kind='circuit')` | Declare parts that form one group the placer keeps together. |
| `functional_group(name, *references, reason)` | Declare parts that should sit together as one functional group (a regulator with its capacitors and its load, a connector with its driver and protection), beyond what pin relations ask for. |
| `functional_block(path, *refs)` | Declare which functional block parts belong to, as a path such as 'power/input'. |
| `connector(*references)` | Declare parts that are connectors: no owner is derived for them from the nets they share with one device. |
| `rail(*nets)` | Declare supply nets for the derived placement relationships, in addition to the nets with a plane, in the power tree or with a power routing policy. |
| `placement_guidance(**items)` | Declare named hints for placement and pin assignment, stored as given: escape_clearance ({reference: mm} of free room around a part), pin_swap_groups (pins the workflow may exchange). |

**Copper rules**

| Method | Meaning |
|---|---|
| `plane(net, *, layer, polygon=None, rect=None, clearance=None, **fields)` | Declare a copper pour for a net on one layer; without polygon or rect it covers the whole board. |
| `route_net(net, *, layers=None, width_mm=None, priority=0, preferred_width_mm=None, require_explicit_copper=False, role=None, pair=None, prefer_layers=None, neck_min_mm=None, trunk_min_mm=None, branch_only_strict=False)` | Declare how a net is routed: the layers it may use, its minimum track width and its priority (nets with a higher priority are routed first). |
| `fanout(reference, *, rings=3, ring_pitch_mm=0.8, fan_pitch_mm=0.0)` | Declare how the pins of a fine-pitch package leave it: each signal pin goes straight outward to a via, staggered over `rings` rings `ring_pitch_mm` apart; pins on a plane net reach their plane at the same place. |
| `escape_room(reference, *, reason, depth_mm=None, sides=None)` | Declare pin escape room: a band in front of each pad row of a part that stays free, wherever the part is placed and however it is turned. |
| `escape_rooms(*, reason, min_pads=8, exclude=())` | Declare pin escape room (see escape_room) for every part with at least min_pads connected pads that has none declared, at the default depth. |
| `allow_via_in_pad(reference, pins, *, treatment=None)` | Declare that vias of the pad's own net may sit inside these pads of a part (an exposed thermal pad). |
| `link(id, a, b, *, layer='F.Cu', reason)` | Declare a connection that must stay on one layer: pins 'REF.PIN' a and b of one net are joined by tracks on `layer` with no via. |
| `bus(name, source, target, *, nets=None, ladder=None)` | Declare a bus between two parts: the given nets, each present on both parts, leave the parts as one group, with staggered vias as `ladder=Ladder(...)` describes. |

**Workflow intent**

| Method | Meaning |
|---|---|
| `requirement(id, cls, text, *, check=None)` | Declare a requirement in words, with how binding it is (Hard, Soft, Conditional or Unknown). |
| `permit(**freedoms)` | Declare what the workflow may change on its own, for example component_movement='within_declared_domains', pin_swaps=False, rule_changes=False. |
| `finishing(**policy)` | Declare the effort of the final routing passes, for example seconds=300, rounds=6, patience=2. |
| `derive(*steps)` | Record which derivations the board asks for: 'adjacency', 'organization', 'relationships', 'power'. |
| `router(**settings)` | Declare router settings that belong to this board (names starting with native_, or directional_layers), so they travel with the design instead of with a command line. |
| `layout(**fields)` | Declare layout profile settings for this board: `pretty` sets how much a tidy layout may cost, `w_<factor>` the mix of what counts as tidy, plus any other field in LAYOUT_FIELDS. |
| `layout_strategy(kind, *, parts=(), groups=(), region=None, nets=(), rotations=None, reason, **params)` | Declare a layout strategy for part of the board. |
| `placement_study(*, seeds=(0, 1, 2), seconds=90, regularize=None, anneal=None)` | Declare how placement candidates are made: one search per seed within `seconds`, optionally refined by annealing (anneal=dict(seconds=, current_scale=, ...), power nets weighted by their branch current) and then tidied (regularize=dict(max_move_mm=, target_gap_mm=)). |

**Circuit intent**

| Method | Meaning |
|---|---|
| `circuit` | The board's circuit declarations (`pcbdc.circuit.spec.Spec`): the device models declared here and one method per registered extension (board.circuit.NAME). |
| `expect` | board.expect.CONTRACT(...) declares what the circuit must do: one requirement 'circuit:CONTRACT:SUBJECT' per call, decided at compile time (contracts: pcbdc/circuit/contracts). |
| `device(refs, device)` | Declare the electrical model (a `pcbdc.circuit` device) of parts added without one: a reference, several, or a predicate on Component. |

**check() and to_dict()**

| Method | Meaning |
|---|---|
| `check(assembly=None)` | Check what can be checked without a layout and return a short summary. |
| `check_physical()` | Check names, placement domains, regions, routing settings and planes against the outline, the stackup and the fabrication limits. |
| `board_spec()` | The board itself as plain data: size, layer count, thickness, stackup and outline. |
| `function_report()` | The verdicts on parts with functions and on connect(), computed now from the board's netlist; the compiler records the same rows. |
| `component_report()` | The verdicts on integrated components, computed now from the board's netlist; the compiler records the same rows. |
| `circuit_report()` | The verdicts on the circuit expectations, computed now from the board's netlist; the compiler records the same rows. |
| `to_dict()` | The whole board as plain data, after check(): nets, parts with their bindings and placement, the physical declarations and, under 'design_intent', everything declared for the workflow and the checkers. |

<!-- end generated -->

## Checked annotations

Checked annotations are also methods of `Board`; they are defined in `python/pcbdc/annotations.py`. Each records a
fact. Apart from the power declarations and the copper requests, each also declares a requirement with an id
(`id=` or a default) that an independent checker decides. A Hard requirement that does not pass is listed in the
check's `blocking_requirements`.

<!-- generated: annotations -->

**Power tree declarations**

| Method | Meaning |
|---|---|
| `power_source(pin, *, volts, capacity_a, name=None)` | Declare where power enters the board: the pin 'REF.PIN', its voltage and the current it can supply (amps, or `{mode: amps}`). |
| `power_convert(ref, input, output, *, volts=None, efficiency=1.0, linear=False, sources=None, input_limit_a=None)` | Declare that current passes through a part from its input pin to its output pin (inside the part, not through copper). |
| `power_series(ref, input='1', output='2', *, sources=None)` | Declare a two-terminal part in a power path (fuse, inductor, ferrite, shunt): current passes from pin `input` to pin `output` at the same voltage. |
| `power_load(pin, amps, *, peak_a=None, sources=None)` | Declare the current drawn at 'REF.PIN': a number of amps (with peak_a if the peak is higher), or {mode: amps} or {mode: (continuous, peak)} for loads that differ between operating modes. |
| `power_environment(**environment)` | Declare the thermal conditions for the copper checks: ambient_c (air inside the enclosure), rise_c (allowed copper temperature rise), max_c (copper temperature used for its resistance; also caps the rise at max_c - ambient_c), via_plating_mm and margin (fraction of the allowed current kept in reserve, e.g. 0.25). |
| `power_trunk(net, *, amps=None, diversity=None, reason)` | Declare the current in copper of a power net that several branches share (its trunk). |
| `load_tolerance(pin=None, *, net=None, loads_at_v=None, max_drop_v, reason, requirement=None, sources=None)` | Declare how much voltage the copper from the source may drop, for exactly one of: a pin ('REF.PIN'), every power-tree pin on a net, or every load at a nominal voltage. |
| `power_tree()` | The power forest derived from the declarations ({'trees': ...}, see derive), or None for a board without a power source. |

**Checks decided at compile time from the netlist**

| Method | Meaning |
|---|---|
| `power_capacity_margin(min_percent, *, reason, id='source-capacity', cls=Hard)` | Require that every power source keeps at least min_percent of its capacity_a spare in every mode. |
| `pulled(pin, direction, *, reason, id=None, cls=Hard, max_ohm=None)` | Require a resistor from the net at 'REF.PIN' to a supply ('up') or to ground ('down'), of at most max_ohm if given. |
| `limit_resistor(ref, formula, *, reason, load=None, amps=None, tolerance=0.1, id=None, cls=Hard)` | Require that a current-setting resistor has the right value: formula(ohms) -> amps, applied to the value of `ref`, matches the power_load declared at `load` ('REF.PIN'), or the given amps, within tolerance (a fraction). |
| `rated(pin, *, minimum_v, maximum_v, reason, id=None, cls=Hard)` | Require that the power-tree voltage at 'REF.PIN' lies within the part's rated range in every tree. |
| `dissipation(ref, *, theta_ja_c_per_w, max_c, reason, id=None, cls=Hard)` | Require that a converter stays cool enough: its loss from the power tree (worst mode) times theta_ja_c_per_w, added to ambient_c, stays at or below max_c. |

**Checks measured on the saved KiCad board**

| Method | Meaning |
|---|---|
| `ampacity(*, reason, id='ampacity', rise_c=None, margin=None, cls=Hard)` | Require that every copper branch of the power tree can carry its peak current: track widths and vias within the IPC-2221 bound (inner layers carry half the current of outer ones) for the allowed rise min(rise_c, max_c - ambient_c), less the margin. |
| `power_width(net, min_fraction, *, reason, id=None, cls=Hard)` | Require that at least min_fraction of the net's track length on the saved board is as wide as the preferred_width_mm of its route_net declaration. |
| `power_width_current(net, min_fraction=0.8, *, reason, id=None, cls=Soft)` | Require that at least min_fraction of the net's track length that carries power-tree current is as wide as that current needs on its layer (IPC-2221 at the ampacity rise and margin; shared trunk copper carries the summed branch current). |
| `pin_proximity(id, a, b, *, maximum_mm, target_mm=1.2, kind='decouples', weight=None, reason)` | Require that two pins ('REF.PIN') end up at most maximum_mm apart, and pull them together during placement (toward target_mm, as a relate() of the given kind). |
| `decouple(pin, cap, *, maximum_mm, reason, id=None, target_mm=None, weight=None)` | Require that a decoupling capacitor sits within maximum_mm of the supply pin 'REF.PIN' it serves: a pin_proximity between that pin and the capacitor pin on the same net. |
| `diff_pair(a, b, *, gap_mm, max_skew_mm, max_uncoupled_mm, reason, id=None, cls=Hard)` | Require that two nets are routed as a pair: their length difference stays within max_skew_mm and the length where they run apart (farther than 1.5 x gap_mm from the partner on the same layer) within max_uncoupled_mm. |
| `net_class(net, kind, *, reason, max_length_mm=None, max_area_mm2=None, max_vias=None, layers=None, away_from=None, pair=None, id=None, cls=Hard)` | Classify a critical net and limit its routed copper: a switch node, a crystal line, a feedback trace. |
| `signal_path(name, a, b, *, through=(), reason, max_length_mm=None, max_vias=None, layers=None, source_within_mm=None, sink_within_mm=None, pair=None, max_skew_mm=None, id=None, cls=Hard)` | Limit a signal from its driver to its receiver as one path, through the series parts that split it into several nets: a termination resistor, a filter, a coupling capacitor. |
| `plane_path(pins, *, min_vias, min_width_mm, within_mm=2.0, reason, cls=Hard)` | Require that each pad reaches the plane of its net through enough copper: the ground pad of a chip or a converter, a TVS or a catch diode. |
| `sense_tap(pin, at, *, within_mm=0.5, also=(), reason, cls=Hard)` | Require that a sense pin has its own copper to the pad where the voltage is to be measured: the feedback pin of a converter to its output capacitor, a Kelvin line to its shunt. |
| `keep_nets_out(where, nets, *, margin_mm=0.0, layers=(), reason, cls=Hard)` | Keep the copper of chosen nets out of a region: a switching or battery net from under a sensor, a noisy one from an antenna's surroundings. |
| `reference_continuity(nets, *, max_uncovered_mm, reason, id=None, cls=Hard, max_distance_mm=None)` | Require that the tracks of these nets run over a filled reference plane on a neighbouring layer, except for at most max_uncovered_mm per net (plane splits, cutouts, holes). |
| `impedance(net, *, ohms, tolerance_pct=10.0, reason, min_fraction=0.9, id=None, cls=Hard)` | Require a characteristic impedance: of a net's tracks, or (net given as (a, b), a pair already declared with diff_pair) the differential impedance of the pair, ohms +- tolerance_pct. |

**Faults the designer knows about**

| Method | Meaning |
|---|---|
| `risk(id, severity, text, *, basis='', alternatives=(), accepted_by=None)` | Declare a fault the design is known to have: what happens, in which state, and how bad it is. |

**Copper asked for by current or heat (not checked)**

| Method | Meaning |
|---|---|
| `via_current_table(rows, *, reason)` | Declare the via size by current, as rows (from_amps, drill_mm, diameter_mm), e.g. [(1.0, 0.4, 0.8)]. |
| `heat_spreader(ref, pin, *, size_mm, layers=('F.Cu',), reason)` | Declare heat-spreading copper for a part: a filled zone on the net of `pin`, a square of size_mm centred on the part wherever it is placed, on the given layers, connected solidly to its pads. |

<!-- end generated -->

The following table shows which check decides each annotation, when it is decided and when it passes.

| Annotation | Check | Decided | Passes when |
|---|---|---|---|
| `power_capacity_margin(percent)` | `netlist` | at compile time | every source keeps the margin in every mode |
| `pulled('REF.PIN', 'up' or 'down')` | `netlist` | at compile time | a resistor from the net to a supply or to ground exists (at most `max_ohm`) |
| `limit_resistor(ref, formula, load= or amps=)` | `netlist` | at compile time | `formula(ohms)` matches the declared current within `tolerance` |
| `rated('REF.PIN', minimum_v=, maximum_v=)` | `netlist` | at compile time | the power-tree voltage at the pin is within the range in every tree |
| `dissipation(ref, theta_ja_c_per_w=, max_c=)` | `netlist` | at compile time | converter loss times theta plus `ambient_c` stays at or below `max_c` |
| `Board.add`, `connect`, `integrate`, `expect` | `netlist` | at compile time | the function, component and circuit rules hold ([functions-and-parts.md](functions-and-parts.md), [components.md](components.md), [circuit/reference.md](circuit/reference.md)) |
| `load_tolerance(..., max_drop_v=)` | `power-audit` | on the saved KiCad board | the copper from the source drops at most `max_drop_v` |
| `ampacity(rise_c=, margin=)` | `power-audit` | on the saved KiCad board | every branch within the IPC-2221 track and via bound (inner layers half the current), shared trunks carrying the summed current |
| `power_width(net, fraction)` | `power-width` | on the saved KiCad board | that share of the net's track length is at `preferred_width_mm` |
| `power_width_current(net, fraction=0.8)` | `power-width-current` | on the saved KiCad board | that share of the current-carrying length is as wide as its own current needs |
| `pin_proximity(id, a, b, maximum_mm=)`, `decouple('REF.PIN', cap, maximum_mm=)` | `pin-proximity` | at compile time where fixed geometry bounds it (both parts `At(...)`, or a `relative_placement` window; parts in a cell are judged by the run's cell-slot report), and on the saved KiCad board | the two pad centres are at most `maximum_mm` apart |
| a datasheet need's `path_mm=`, `loop_nh=`, `returns=` (`bypass`, `series`: [circuit/datasheets.md](circuit/datasheets.md)) | `routed-path` | on the saved KiCad board, by the run stage `measure_support_paths`; the KiCad check alone leaves the row unverified | the routed copper from the pad to its part is at most `path_mm` long, and that copper plus the return to the return pad (the one `returns=` names when `to` has several) is at most `loop_nh` nH; a path through a plane stays unverified |
| `diff_pair(a, b, gap_mm=, max_skew_mm=, max_uncoupled_mm=)` | `diff-pair` | on the saved KiCad board | length difference and uncoupled length within the limits |
| `net_class(net, kind, max_length_mm=, max_area_mm2=, max_vias=, layers=, away_from=, pair=)` | `net-class` | on the saved KiCad board | the net's tracks are within each stated limit (length, length x width, vias, layers, same-layer distance to each `away_from` net, as many vias as `pair`); copper in a filled zone of the net is not measured, so a row within its limits with such a zone stays unverified |
| `signal_path(name, a, b, through=, max_length_mm=, max_vias=, layers=, pair=, max_skew_mm=)` | `signal-path` | on the saved KiCad board | the tracks and vias of every net from pin `a` to pin `b` through the series parts of `through`, together, are within each limit (vias as `pair`, length within `max_skew_mm` of it), and no track ends on nothing; a filled zone on the path leaves it unverified. `source_within_mm` and `sink_within_mm` add `pin-proximity` rows for the first and the last part |
| `plane_path(pins, min_vias=, min_width_mm=, within_mm=2)` | `plane-path` | on the saved KiCad board | each pad has that many vias to a filled zone of its net on another layer: in the pad, or within `within_mm` of its edge by tracks or a straight strip of pour at least `min_width_mm` wide (a plated hole of the pad counts); without such a zone the row is unverified |
| `sense_tap(pin, at, within_mm=0.5, also=)` | `sense-tap` | on the saved KiCad board | without the copper within `within_mm` of pad `at`, tracks, vias and pours join `pin` to no other pad of the net but those of `also` |
| `keep_nets_out(ref or polygon, nets, margin_mm=, layers=)` | `net-keepout` | on the saved KiCad board; the router keeps out as well | no track, via, zone fill or pad of these nets lies in the region (around a part: the rectangle around its courtyard plus the margin) |
| (every board with vias under paste) | `paste-vias` | on the saved KiCad board | Soft: no hole of a via lies under a solder paste aperture, unless `allow_via_in_pad(..., treatment='filled-capped')` states how it is made |
| `risk(id, severity, text, basis=, alternatives=, accepted_by=)` | `netlist` | at compile time | never passes: a critical fault, and a major one no person has accepted, fails; the others are unverified (Soft) and listed |
| `reference_continuity(nets, max_uncovered_mm=)` | `plane-reference` | on the saved KiCad board | tracks run over a filled plane on a neighbouring layer except for that length |
| `impedance(net or (a, b), ohms=, tolerance_pct=)` | `impedance` | at compile time (declared width and gap on the stackup) and on the saved KiCad board (actual widths over the planes found) | the characteristic (or differential) impedance lies in the window; a miss names the width that meets it |
| `Board.relative_placement(...)` | `relative-placement` | on the saved KiCad board | the part sits within its window |
| `power_source`, `power_convert`, `power_series`, `power_load`, `power_environment`, `power_trunk` | - | - | not requirements: the facts the power checks work from |
| `via_current_table`, `heat_spreader` | - | - | ask for copper; not checked |

A requirement class is one of `Hard` (blocks), `Soft` (reported), `Conditional` (depends on something stated in
its text) or `Unknown` (still to be found out), all importable from `pcbdc`. Row statuses are `pass`, `fail`,
`unverified` and `unsupported`, and only `pass` counts as passing ([formats.md](formats.md), "Requirement rows").

## Value types

| Name | Meaning |
|---|---|
| `At(x, y, rotation=0)` | a fixed position (footprint origin) and rotation |
| `InRegion(rect, grid_mm=2, rotations=(0,), preferred=None)` | anywhere on a grid inside a rectangle (x1, y1, x2, y2), at one of the rotations |
| `Slack(x, y, dx=0, dy=None, *, radius=None, rotations=(0,), grid_mm=0.5)` | a nominal position with room to move (an `InRegion` with `preferred`, or an `At`) |
| `Envelope(points, *, rotations=(0,), grid_mm=0.5, preferred=None)` | the largest rectangle inside a polygon, as an `InRegion` |
| `Near(anchor, offsets, rotation=0)` | one of several offsets (dx, dy) from another part |
| `AlongEdge(edge, inset_mm, start_mm, end_mm, pitch_mm=2, rotation=0)` | on a line along a board edge (`north`, `south`, `east`, `west`) |
| `OnSegment(start, end, grid_mm=0.5, rotations=(0,))` | anywhere on a segment |
| `Pin(number, role='passive', minimum_v=None, maximum_v=None, current_ma=None)` | a pin of a part declared with `Board.part`: its pad number and, for power pins, its range |
| `PowerRail(nominal_v, minimum_v, maximum_v, reference='GND')` | marks a net as a supply with its voltage range (`Board.net(name, rail=)`) |
| `Ladder(step_mm=1.2, lateral_mm=1.27, base_mm=2.7)` | how the vias of a bus leave a part (`Board.bus`) |
| `Hard`, `Soft`, `Conditional`, `Unknown` | requirement classes |
| `Outline(outer, cutouts=(), corner_radius=0, cutout_radius=0)` | board outline and cutouts; a vertex (x, y, r) fillets that corner |
| `Stackup(copper_layers, thickness_mm=1.6, routing_layers=(), copper_oz=(), dielectric_mm=())` | the copper layers; leave a layer out of `routing_layers` to keep it for planes |
| `Fabrication(clearance=0.2, track_width=0.2, via_diameter=0.6, via_drill=0.3, ...)` | what the board house can make: the floor for every track, gap, via and hole |
| `Plane(net, layer, ...)`, `Exclusion(polygon, kind, reason, side='both', ...)` | a pour; a keep-out (`component`, `copper`, `rf`, `enclosure`) for `Board.exclude` |
| `PackageGeometry(body, assembly=(), height_mm=None, source='')` | the real body of a part, for `Board.geometry` |

The placement types and requirement classes are defined in `pcbdc.board` and the physical types in
`pcbdc.physical`; `pcbdc` exports all of them. Part descriptions and interfaces (`Part`, `SPI`, `I2C`, ...) are in
`pcbdc.functions`, reusable circuits (`component`) in `pcbdc.components`, and circuit devices and contracts in
`pcbdc.circuit`.

## `pcbdc.toml`

Every key is optional.

```toml
[project]
name = "my-boards"
boards = "boards"              # board files (default boards/, or designs/ when only that exists)
assets = "assets"              # footprints and models of this project
selections = "selections.json" # which purchasable part was chosen for each component

[assets]
global = ["/usr/share/kicad"]  # further asset directories, searched after the project's own

[boards]
main = "main_r2.py"            # short names for board files

[recipe.tight]                 # a run recipe of this project (flow.md)
extends = "dense"
finish_seconds = 300

[bridge]                       # optional path maps and SSH exclusions (bridge.md)
exclude = ["renders/"]         # additional paths omitted from SSH snapshots

[clean]                        # what pcbdc clean looks at and keeps
roots = ["runs"]               # output roots, relative to the project (default ["runs"])
current = "boards"             # "boards": also keep the newest finished run of every board; or "panels"
keep = ["runs/main-r7"]        # always kept (shell patterns)
newest = ["runs/*-stack"]      # of each pattern, keep the newest match
log = "cleaned.md"             # deletion log (default cleaned.md in the first root)
```

The project is the directory given with `--project DIR`, else `$PCBDC_PROJECT`, else the nearest directory at or
above the working directory that holds a `pcbdc.toml`. Besides `pcbdc.toml`, a project may hold
`orientations.json` (house orientation records, [manufacturing.md](manufacturing.md)) and
`panels/<name>.py` panel definitions with an optional `panels/boards.json`.

## Commands

Commands are written `pcbdc [--project DIR] COMMAND ...`, and `pcbdc COMMAND --help` lists the options of each.

<!-- generated: commands -->

| Command | What it does |
|---|---|
| `pcbdc run` | compile, place, route and check boards seed by seed, as a recipe says |
| `pcbdc check` | the check in seconds: netlist, power budget, limits and circuit rows, no engine |
| `pcbdc place` | placement only: distance report and placed KiCad boards (pcbdc.flow) |
| `pcbdc recipes` | list the run recipes and the values they set (pcbdc.flow) |
| `pcbdc summary` | what a run found and what to do next: summary.md of a run directory (pcbdc.diagnose) |
| `pcbdc quality` | route quality of the routed boards of a run, measured from the files (pcbdc.diagnose) |
| `pcbdc compile` | compile a board of the project into a bundle directory |
| `pcbdc circuit` | circuit report of a board or a system (pcbdc.circuit) |
| `pcbdc sim` | simulate the declared analyses of a board with ngspice (pcbdc.sim) |
| `pcbdc receipts` | receipts of the function checks of a board (pcbdc.functions) |
| `pcbdc inspect` | report of a bundle or a saved candidate |
| `pcbdc review` | save, export and render a bundle or a saved candidate |
| `pcbdc route` | place if needed, route exactly, export and check with KiCad |
| `pcbdc global` | place if needed, plan globally, export and render the guides |
| `pcbdc finish` | one finishing case with the default policy; `run` is the full recipe |
| `pcbdc panel` | several checked boards on one panel: tabs, mouse bites, channels (pcbdc.panel) |
| `pcbdc export` | fabrication and assembly files of a checked board or panel, with a manifest (pcbdc.export) |
| `pcbdc handoff` | review pack of a routed board and whether it is complete (pcbdc.handoff) |
| `pcbdc clean` | list or delete generated directories that nothing current uses (pcbdc.clean) |
| `pcbdc benchmark` | time repeated geometry queries on a bundle |
| `pcbdc replay` | pack, inspect or run a self-contained replay package |
| `pcbdc build` | configure and build the native library with CMake |
| `pcbdc selftest` | run the test suite and record machine and source identities |
| `pcbdc bridge` | file-based job queue for the machine with the engine and KiCad (pcbdc.bridge) |
| `pcbdc parts` | JLCPCB parts index: update, status, pick, functions, show, alt, find, compare, bom, easyeda (pcbdc.jlc, pcbdc.pick, pcbdc.easyeda) |
| `pcbdc cost` | JLC assembly cost of board sets grouped by function (pcbdc.jlc) |

<!-- end generated -->

The commands most used by board authors, with their options:

| Command line | Does |
|---|---|
| `pcbdc run BOARD [BOARD ...] [--seeds N ...] [--recipe NAME] [--output DIR] [--OPTION ...]` | the whole run, seed by seed, with one `done n/N` line per finished seed ([flow.md](flow.md)); default seeds 1 2 3 |
| `pcbdc place BOARD ... [--seeds N ...] [--board-files] [--render] [--cell-copper] [--show REF.PIN ...] [--soft-relations] [--moves N]` | placement only, with a distance report; default seed 1, `--moves` default 3 000 000 |
| `pcbdc recipes` | every recipe and the values it sets |
| `pcbdc summary RUN_DIR [RUN_DIR ...] [--print] [--no-pressure]` | writes `summary.md`, `summary.json` and `summary-<board>.png` into each run directory and prints the headline; `--print` prints `summary.md`, `--no-pressure` skips the layout measures |
| `pcbdc quality RUN_DIR [RUN_DIR ...] [--nets] [--json]` | measures `seed-N/final/*.kicad_pcb` from the board text and the bundle's `design.json` (no KiCad, lean runs included): a line per seed with score, worst detour, share at preferred width, width steps, narrow track in the open, passages between pads and signal detours, and the seeds ranked by score; `--nets` adds a line per net, `--json` the whole measurement |
| `pcbdc check BOARD [BOARD ...] [--fail-unchecked] [--require-covered AREA ...]` | the check in seconds, described below |
| `pcbdc compile BOARD --output DIR [--json]` | the bundle only; prints a summary and its findings, or the whole compile report with `--json` |
| `pcbdc circuit BOARD [--variant V] [--design PATH] [--selections] [-o DIR] [--bringup DIR]` | the circuit report, which needs no layout; described below |
| `pcbdc circuit --system MODULE[:FUNCTION] [-n NAME] [-o DIR]` | the circuit report of what a system module returns (several boards and row sources) |
| `pcbdc receipts BOARD [-o DIR]` | receipts of the function checks; `-o` writes `BOARD-receipts.md` and `.json` into DIR of the project |
| `pcbdc sim BOARD [--analysis NAME] [--json] [--layout PATH] [--budgets]` | optional ngspice simulation, described below ([simulation.md](simulation.md)) |
| `pcbdc panel NAME -o DIR` | builds the panel defined in `panels/NAME.py` of the project, or in a `.py` path ([manufacturing.md](manufacturing.md)) |
| `pcbdc export SOURCE -o DIR [--quote-only] [--add-source-assignments] [--fabrication-only] [--assembly NAME] [--selections PATH] [--orientations PATH] [--house jlcpcb] [--json]` | Gerber, drill, BOM and CPL files of a checked board or a built panel, with a manifest ([manufacturing.md](manufacturing.md)) |
| `pcbdc parts orient BOARD ... [--refresh] [--confirm CODE\|FOOTPRINT=DEG[,DX,DY] --note WHY] [--orientations PATH] [--selections PATH]` | measures or confirms the assembly house's orientation of every assembled part and stores it in `orientations.json` ([manufacturing.md](manufacturing.md)) |
| `pcbdc parts verify BOARD... [--json]` | each part card (`Board.part_spec`) against the part its reference is bought as; writes the receipt `pcbdc check` reads ([parts-and-cost.md](parts-and-cost.md)) |
| `pcbdc parts pick FUNCTION [FIELD OP VALUE ...] [--class C] [--max-price $] [--assembly smd\|tht] [--footprint known] [--sort class\|price\|stock] [--json]` | parts by function, with assembly method and the footprint pcbdc knows; `pcbdc parts functions` lists the vocabulary ([parts-and-cost.md](parts-and-cost.md)) |
| `pcbdc parts easyeda LCSC ... --personal-use [--output DIR]` | last resort: a KiCad footprint converted from EasyEDA's record, for personal use, with its source notice ([parts-and-cost.md](parts-and-cost.md)) |
| `pcbdc parts show C25105`, `pcbdc cost --order A=main,panel` | JLCPCB parts and assembly cost ([parts-and-cost.md](parts-and-cost.md)) |
| `pcbdc clean [DIR ...] [--delete] [--min-age HOURS]` | lists or deletes generated directories, described below |
| `pcbdc bridge submit -- pcbdc run ...` | runs the same command on the machine with the engine and KiCad ([bridge.md](bridge.md)) |

**`pcbdc check`** builds each board, runs `Board.check()` and decides the Hard rows that the compiler decides from
the netlist, without the engine or a simulator. It prints one line per problem and per Hard row that fails or is
unverified, one circuit coverage line per board, the layout readiness errors and then the counts. The exit status
is 1 when a board fails to build, a Hard row does not pass or a layout readiness error is found. Coverage does not
change the exit status unless `--fail-unchecked` is given; then a board with an unchecked coverage area fails.
`--require-covered backfeed signal_paths ground_pads` fails a board on which something of a named area is not covered, and prints
each; the areas are in the [circuit reference](circuit/reference.md).

**`pcbdc circuit`** prints the circuit report as Markdown. With `-o DIR` it writes `NAME-circuit.md` and
`NAME-circuit.json` into DIR of the project and prints the summary instead. `--design PATH` evaluates the board on
the wiring of a compiled or routed design (`design.json` or its bundle directory), `--selections` uses the fitted
parts of the project's selection database, and `--parts MODULE[:TABLE] --substitute REF=NAME` reports what changes
if another part were fitted. `--bringup DIR` also writes the first-power-on sheet, `first-power-on.md` and
`first-power-on.json`, into DIR: failing rows first, then the measurements of each operating mode, then a checklist
of the unverified rows; a range not established from verified part data is labelled as such. The exit status is 1
when a Hard row does not pass.

**`pcbdc sim`** simulates the board's declared transient and AC analyses with ngspice. It prints one line per
expectation, stores the verdicts for the circuit report and then prints the `power-load:` rows that compare
declared loads with simulated currents. `--layout PATH` evaluates the analyses on the copper of a saved board (a
`.kicad_pcb` or a run seed directory) as layout rows, which are not stored, and attributes each row that fails or
keeps less than 10 % slack to its copper. `--budgets` instead gives the budget of every connection before layout,
with the lines to paste, and lists the nets by criticality ([simulation.md](simulation.md), "From results to
layout").

**`pcbdc clean`** looks at the directories directly inside the `[clean] roots` of `pcbdc.toml` and lists each as
kept (with the reason), superseded (a run, panel or export written by pcbdc that nothing current uses) or
unrecognised (not written by pcbdc). A directory is kept when a panel definition or `panels/boards.json` names it,
when it is the newest build or export of such a panel or a run it was built from, when a queued or running bridge
job names it, when it changed within `--min-age` hours (default 24), when it holds files tracked by git, or when a
`keep` or `newest` pattern matches it. With `current = "boards"` (the default) the newest finished run of every
board is kept as well. `--delete` deletes the superseded directories, or exactly the named ones, and adds a line
per deletion to the log. Naming a kept directory is an error. Without `--delete`, nothing changes.

`inspect`, `review`, `route`, `global`, `finish` and `benchmark` work on a compiled bundle and are meant for looking
into one engine step; `run` is the command for board authors. Like `compile`, they print a few summary lines, or
the whole report as JSON with `--json`; `benchmark` always prints JSON.

## Recipe options

Recipe options are the fields of `Recipe` in `python/pcbdc/flow.py`. In `pcbdc.toml` an option is written by its
name (`finish_seconds = 300`) and on the command line as its flag (`--finish-seconds 300`); a yes/no option also has
`--no-NAME`. `--engine-option` and `--build-arg` take `NAME=VALUE` and may be repeated.

<!-- generated: recipe -->

**Placement**

| Option | Flag | Default | Meaning |
|---|---|---|---|
| `joint_placement` | `--joint-placement` | `False` | multi-start joint placement with annealing (else the simple placer) |
| `cluster_placement` | `--cluster-placement` | `True` | owner-relative cluster slots with a reserved lane; sets passive levers |
| `cluster_gap_um` | `--cluster-gap-um` | `600` | gap from owner courtyard to member courtyard in the cluster solve |
| `passive_levers` | `--passive-levers` | `False` | passive-component levers in compile and placement |
| `escape_scale_pct` | `--escape-scale-pct` | `0` | pin-density-scaled escape halo (0 = fixed 0.4 mm) |
| `inflation_pct` | `--inflation-pct` | `0` | coarse-congestion halo inflation in annealing (0 = off) |
| `route_demand` | `--route-demand` | `0.0` | cost per mm^2 of part body over congested tiles (0 = off) |
| `bin_density` | `--bin-density` | `0.0` | bin density weight in annealing (0 = off) |
| `bin_target` | `--bin-target` | `0.7` | target bin utilization for bin_density |
| `hard_fanout_halo` | `--hard-fanout-halo` | `False` | keep other parts out of a declared fanout's ring zone |
| `placement_trials` | `--placement-trials` | `1` | place with K sub-seeds, keep the cheapest quick trial plan |
| `pin_locality` | `--pin-locality` | `False` | bounded legal moves toward unmet pin-locality targets |
| `pin_swaps` | `--pin-swaps` | `False` | assign declared pin-swap groups to a first placement, route that netlist |
| `coupling_weight` | `--coupling-weight` | `1.0` | multiplier of the soft relationship weights |
| `build_args` | `--build-arg` | `{}` | keyword for the board's build(); JSON values are parsed |

**Routing**

| Option | Flag | Default | Meaning |
|---|---|---|---|
| `router` | `--router` | `negotiated` | negotiated plan realized as copper, or guided; one of negotiated, guided |
| `planner` | `--planner` | `negotiated` | planner of repair plans and the guided router; one of negotiated, coordinated |
| `global_grid_um` | `--global-grid-um` | `100` | plan pitch; auto = 50 um with pad pitch < 0.5 mm; one of auto, 50, 100, 200 |
| `negotiated_rounds` | `--negotiated-rounds` | `3` | re-plan and realize the remaining opens up to N times |
| `layer_direction_bias` | `--layer-direction-bias` | `0` | cost (% of a step) against a layer's preferred axis |
| `fanout_first` | `--fanout-first` | `auto` | escapes before the plan (docs/flow.md); one of off, small, auto, fine-pitch |
| `trial_reseeds` | `--trial-reseeds` | `0` | retry a rejected fanout trial with up to N other route seeds |
| `fanout_trial_seconds` | `--fanout-trial-seconds` | `120.0` | budget for finding the sides at fault in a fanout trial |
| `fast_fanout_trial` | `--fast-fanout-trial` | `False` | keep all escapes after a rejected fanout trial (quick, more opens) |
| `plane_taps_first` | `--plane-taps-first` | `True` | terminals of plane nets try an exact plane tap first |
| `co_route_power` | `--co-route-power` | `False` | plan power nets at their preferred width with the signals |
| `hard_power_width` | `--hard-power-width` | `0` | power_width nets keep this % of their width (co_route_power) |
| `power_skeleton` | `--power-skeleton` | `False` | route the declared-priority power nets as their own stage first |
| `rails` | `--rails` | `legacy` | power rails as a whole: legacy, or planned at width with refined placement (docs/flow.md); one of legacy, planned |
| `rail_orders` | `--rail-orders` | `None` | planned rails: plan N net orders, keep the cheapest (0 = one order) |
| `rail_refine` | `--rail-refine` | `None` | refine placement of power-net parts by the global plan (default: rails) |
| `rail_refine_orders` | `--rail-refine-orders` | `1` | net orders of each plan that judges a refinement move |
| `rail_refine_plans` | `--rail-refine-plans` | `150` | plan budget of the rail placement refinement |
| `rail_refine_seconds` | `--rail-refine-seconds` | `300.0` | the refinement gives up after this long (a safety net, rail_refine_plans is its budget) |
| `rail_corridors` | `--rail-corridors` | `None` | room for a preferred-width trunk beside power pads (default: rails) |
| `rail_light` | `--rail-light` | `None` | plan near-zero-current pads of power nets narrow (default: rails) |
| `rail_body_pct` | `--rail-body-pct` | `None` | planner: price of a track under a part body, % of a step (0 = off, planned: 200) |
| `rail_root` | `--rail-root` | `False` | planner: grow each power net from its root pad |
| `rail_pad_access` | `--rail-pad-access` | `None` | planner: wide trunks enter power pads along their edges (default: rails) |
| `critical_first` | `--critical-first` | `False` | route pair and plane-reference nets right after the links |
| `pairs` | `--pairs` | `False` | route declared pairs as one fat trace, split into two tracks |
| `pair_cleanup` | `--pair-cleanup` | `True` | clean up copper before a pair is measured and matched |
| `pair_match` | `--pair-match` | `True` | length-match a pair to 60 % of its skew limit |
| `local_connections` | `--local-connections` | `False` | route achieved pin-locality pairs before package access |
| `probe` | `--probe` | `True` | a small-budget routing pass before the finish |
| `polish` | `--polish` | `False` | final polish: straighten runs, widen necks, stitch power vias |
| `copper_cleanup` | `--copper-cleanup` | `boundaries` | prune copper around planning and routing; one of boundaries, off |
| `access_feedback` | `--access-feedback` | `False` | guided router: replace generated access after failures |
| `trial_transition_banks` | `--trial-transition-banks` | `False` | experimental transition refinement in package access |
| `trial_conflict_nodes` | `--trial-conflict-nodes` | `32` | local conflict search in package access (0 = off) |
| `fanout_distance_multiplier` | `--fanout-distance-multiplier` | `1.0` | scale of escape stand-off and tails |
| `search_flags` | `--search-flags` | `0` | 1: connection slice, 2: 128 attachment goals, 3: both |
| `net_order` | `--net-order` | `hash` | order of equal-priority nets; one of hash, density, short |
| `repair_mode` | `--repair-mode` | `blockers` | rip-up of the finish repairs; one of blockers, regional, negotiated |
| `layout_profile` | `--layout-profile` | `None` | layout profile: a JSON path or a name in benchmarks/profiles |
| `pretty` | `--pretty` | `None` | pretty value of the layout profile (0 default look, 1 full) |
| `engine_options` | `--engine-option` | `{}` | engine option for the whole run (engine.options.known()) |

**Work budget**

| Option | Flag | Default | Meaning |
|---|---|---|---|
| `global_seconds` | `--global-seconds` | `0.0` | global plan budget (0 = 120 s negotiated, 30 s guided) |
| `global_iterations` | `--global-iterations` | `0` | global plan iterations (0 = 4; negotiated at least 60) |
| `finish_seconds` | `--finish-seconds` | `10.0` | finish deadline per routing call |
| `finish_expansions` | `--finish-expansions` | `2000000` | finish search budget, shared with repairs |
| `repair_trials` | `--repair-trials` | `0` | coupled-repair transactions in the finish (0 = engine default) |
| `repair_nets` | `--repair-nets` | `0` | nets per repair transaction (0 = engine default) |
| `budget_scale` | `--budget-scale` | `{}` | scale a stage budget, work and time: placement, fanout_trial, global or finish (NAME=FACTOR) |

**Check**

| Option | Flag | Default | Meaning |
|---|---|---|---|
| `kicad_check` | `--kicad-check` | `final` | final: one KiCad review at the end; all: after every stage; one of final, all |
| `checked_links` | `--checked-links` | `True` | repair the opens of the KiCad check from its groups |
| `layout_sim` | `--layout-sim` | `False` | evaluate the declared analyses on each seed's routed board (ngspice) |
| `ffc_entry` | `--ffc-entry` | `True` | fail a placement whose cable connectors do not face a board edge |
| `kicad_priority` | `--kicad-priority` | `None` | KiCad CPU priority (background with workers > 1); one of utility, background, normal |

**Feedback round**

| Option | Flag | Default | Meaning |
|---|---|---|---|
| `power_feedback` | `--power-feedback` | `0` | up to N more passes pulling checked power legs together |
| `sim_feedback` | `--sim-feedback` | `0` | up to N more passes pulling together the parts whose copper a failing layout row blames |
| `sim_feedback_slack` | `--sim-feedback-slack` | `0.0` | a Hard layout row with less slack than this share of its limit also starts a round |
| `congestion_feedback` | `--congestion-feedback` | `0` | up to N more passes with halos around checked opens |
| `escape_feedback` | `--escape-feedback` | `0` | up to N more passes with a halo on the free parts standing in front of stuck pads |

**Output**

| Option | Flag | Default | Meaning |
|---|---|---|---|
| `workers` | `--workers` | `1` | cases run in parallel processes |
| `artifacts` | `--artifacts` | `lean` | what a run keeps (pcbdc.artifacts); one of lean, stages, planner, all |
| `access_diagnostics` | `--access-diagnostics` | `summary` | full: keep package-access alternatives; one of summary, full |
| `replay` | `--replay` | `False` | write replay.pdcr: sources, engine and command of the run |
| `summary` | `--summary` | `True` | write summary.md and summary.json (pcbdc.diagnose) at the end of the run |

<!-- end generated -->

The built-in recipes set these values:

| Recipe | Values |
|---|---|
| `small` (default) | `workers=4`, `joint_placement`, `pin_swaps`, `polish`, `probe=False`, `checked_links=False`, `trial_reseeds=2`, `repair_trials=256`, `finish_seconds=240`, `ffc_entry=False`, `kicad_priority=utility`, `rails=planned` |
| `dense` | `small` plus `co_route_power`, `hard_power_width=50`, `critical_first`, `hard_fanout_halo`, `escape_scale_pct=100`, `inflation_pct=100`, `route_demand=3000`, `bin_density=1000`, `bin_target=0.6`, `ffc_entry`, `repair_trials=128`, `finish_seconds=120`, `rails=legacy`, `rail_orders=4` (used only under `rails = "planned"`) |

## Engine options

Engine options are named settings that the native engine reads (`native/options.hpp`). A run sets the `design`
and `stage` options itself. A `tuning`, `experiment` or `trace` option is set for a whole run with
`--engine-option NAME=VALUE` or with `engine_options = { NAME = "VALUE" }` in a recipe. From Python:

```python
from pcbdc import engine
engine.options.set(maze_labels=500000)          # for the process; None unsets
with engine.options.scoped(route_layer='B.Cu'):  # for one call
    ...
engine.options.snapshot()                        # what is set, for a report or a worker process
engine.options.known()                           # [{name, kind, text}] from the loaded library
```

Names are lower case in Python and upper case in the engine, and an unknown name is an error. Values are text.
Options apply to the whole process, so they should be set while no native call runs. A worker process starts with
none; `pcbdc.engine.init_native_worker` hands it a snapshot.

<!-- generated: engine -->

| Option | Kind | Meaning |
|---|---|---|
| `cells` | design | placement cells: OWNER\|PART\|dx_nm\|dy_nm\|rot_deg;... |
| `relative` | design | hard relative placement: A\|B\|dx_lo\|dx_hi\|dy_lo\|dy_hi;... (nm, B minus A) |
| `net_vias` | design | via size per net from the via current table: net\|diameter_nm\|drill_nm;... |
| `net_exit` | design | exit pad of a cell's net: net\|x_nm\|y_nm;... |
| `net_layer_cost` | design | layer cost per net: net\|layer\|pct;... |
| `area_cost` | design | area cost: layer\|x1\|y1\|x2\|y2\|pct\|net;... |
| `pairs` | design | differential pairs: a\|b\|width_nm\|gap_nm;... |
| `hard_width_nets` | design | nets with a declared power width, comma separated |
| `author_copper` | stage | copper to lay as given: net\|layer\|width_nm\|x1\|y1\|x2\|y2;... (a via: net\|via\|diameter\|x\|y\|drill) |
| `author_only` | stage | polish lays the authored copper and does nothing else |
| `route_layer` | stage | restrict this routing call to one layer (declared links) |
| `route_only` | stage | restrict this routing call to these nets, comma separated |
| `neck_pad_layers` | stage | neck only under pads of the track's own layer |
| `hard_width_floor_pct` | stage | hard width floor as a share of the preferred width (default 100) |
| `plan_power_widths` | tuning | 1: plan power nets at their preferred width; 2: and hold it as a hard floor |
| `maze_labels` | stage | label budget of the maze router for this call |
| `pair_only` | stage | the pair stage routes the listed pair and nothing else |
| `pair_side` | stage | side on which the partner is split from the fat trace |
| `pair_tail_nm` | stage | length of the uncoupled tail at a pair's end |
| `pair_bridge` | stage | nets whose pair ends are bridged in this call |
| `pair_defer` | stage | partner nets left for the split step |
| `pair_split_off` | stage | later polish passes keep pair tracks as laid |
| `pair_match_nm` | stage | polish trombones the shorter net of each listed pair until its skew is within this length |
| `polish` | tuning | the review stages run the copper polish pass after cleanup (read by pcbdc.stages) |
| `passive_levers` | tuning | ownership and typed partner pulls in placement |
| `cluster_placement` | tuning | owner-relative cluster placement (needs PASSIVE_LEVERS) |
| `cluster_gap_um` | tuning | gap from an owner's courtyard to its slot row |
| `cluster_ring_um` | tuning | reserved ring around an owner during legalization |
| `layout_profile` | tuning | path of a layout profile JSON |
| `layer_direction_bias` | tuning | preferred direction per layer in the global planner, percent |
| `stitch_vias` | tuning | parallel vias added per trunk via (0-4) |
| `trunk_via_factor` | tuning | via cost factor for trunks in the planner |
| `plan_from_escapes` | experiment | 0: plan from pad centres instead of escape vias |
| `cluster_solver` | experiment | 0: greedy slot assignment instead of the slot solver |
| `cluster_rotate` | experiment | 1: try each owner rotation before placing its cluster |
| `cluster_overhang` | experiment | allow corner overhang slots (with CLUSTER_ROTATE) |
| `cluster_ring_fixed` | experiment | fixed ring instead of one sized by the owner's passives |
| `cluster_link_exempt` | experiment | exempt linked members from the crossing rule |
| `decouple_order_old` | experiment | pre-fix decoupling order (A/B) |
| `rail_cost` | experiment | 1: planner prices trunk-net steps by resistance and necks only where the wide class is blocked |
| `rail_orders` | experiment | planner tries this many net orders and keeps the cheapest plan |
| `rail_bend_nm` | experiment | planner cost of a bend of a trunk-net path, as a length in nm |
| `rail_light_pads` | experiment | design pads whose connections the planner lays in the narrow class, comma separated |
| `rail_body_pct` | experiment | planner cost of a trunk step under a component body, percent; steps inside the net's own pads cost 25 % |
| `rail_root` | experiment | 1: planner grows each trunk net with an entry pin from its branch root |
| `rail_pad_access` | experiment | 1: planner access nodes along the edges of trunk pads at least the preferred width wide |
| `polish_rails` | experiment | 1: polish shifts power tracks before narrowing them, gives each obstacle one neck and tidies joints |
| `cluster_trace` | trace | reference of an owner whose cell and slot decisions are printed |
| `route_trace` | trace | net whose routing decisions are printed |
| `pair_trace` | trace | pair whose routing decisions are printed |
| `stitch_trace` | trace | print why trunk vias were or were not stitched |

<!-- end generated -->

## Environment variables

| Variable | Meaning |
|---|---|
| `PCBDC_PROJECT` | the project directory, when `--project` is not given and the working directory is outside it |
| `PCBDC_KICAD_PYTHON` (or `KICAD_PYTHON`) | KiCad's Python interpreter, if KiCad is not at its standard place |
| `PCBDC_KICAD_CLI` | KiCad's `kicad-cli`, if it is neither on `PATH` nor at a standard install location |
| `PCBDC_KICAD_PRIORITY` | `utility` (default), `background` or `normal`: CPU priority of KiCad checks |
| `PCBDC_ASSET_PATH` | further asset directories (separated by `:`), searched after the project's and `[assets] global` |
| `PCBDC_ARTIFACTS` | the artifact level outside a run (`lean`, `stages`, `planner`, `all`); a run sets it from its recipe |
| `PCBDC_BUILD_DIR` | where `pcbdc build` puts the native library and where pcbdc loads it (default `build/` of the checkout) |
| `PCBDC_CACHE_DIR`, `PCBDC_ASSET_STORE` | pcbdc's cache directory and its content-addressed asset store |
| `PCBDC_JLC_INDEX` | where the JLCPCB parts index lives ([parts-and-cost.md](parts-and-cost.md)) |
| `PCBDC_HOUSE_CACHE` | where `pcbdc parts orient` keeps fetched house footprints (default `.cache/house-footprints` of the project) |
| `PCBDC_NGSPICE` | the ngspice program or libngspice for `pcbdc sim` ([simulation.md](simulation.md)) |
| `PCBDC_BRIDGE_DIR`, `PCBDC_BRIDGE_PATH_MAP`, `PCBDC_BRIDGE_SSH`, `PCBDC_BRIDGE_RSYNC` | the job queue ([bridge.md](bridge.md)) |
| `PCBDC_CHECKER_DIRECTORY`, `PCBDC_CHECKER_SLOTS` | how many KiCad checks may run at once across processes (search workers) |
| `PCBDC_BRIDGE_REMOTE_DIR`, `PCBDC_BRIDGE_REMOTE_COMMAND` | SSH mirror root and executable for explicit `--remote` commands |
| `PCBDC_BRIDGE_SIGN_KEY` | private signing key path for local or VM job submissions |
| `NO_COLOR` | plain output from the bridge monitor |
