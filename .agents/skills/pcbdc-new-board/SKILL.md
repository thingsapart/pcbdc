---
name: pcbdc-new-board
description: Turn a short request ("power my breadboard from USB-C, 5 V and 3.3 V, a switch and a light") into a new, checked pcbdc board, from requirements and parts to a routed, reviewed board and a quote. Use when asked to design a board from scratch or from a sentence. Say DIRECT to let the agent decide everything itself; by default it plans first and asks.
---

# A new board from a sentence

The goal is a basic board that ideally works first time, with every claim it rests on checked by pcbdc.
Board mechanics (checks, placement, routing, the bridge, export) are in the `pcbdc` skill: read it first.
The project's `AGENTS.md` or `README.md` takes precedence over this file. `example_board.py`, next to
this file, is a worked example and starter template: the request above, carried through every stage.

> **For every design decision, establish what must be true for it to work, what could make it fail, and what
> evidence shows that it works on the assembled board.** Write those conditions as checks wherever pcbdc can
> hold them. Where it cannot, name the uncertainty and its consequence.

Passing checks is not the goal, only evidence. A board with zero opens and no failing rows can still back-feed
a battery, put its IMU in the wrong place or route a switch node across the board. The stages below exist to
catch those problems.

## Modes

- **PLAN** (the default). Write the spec (stage 0) with your proposed answers. Ask the user only what
  changes the design: at most about five questions, each with a recommended answer. Ask again only at a
  real trade-off later: cost against a requirement, a part that changes behaviour or size, or a functional
  placement constraint that cannot be met.
- **DIRECT** (the request says DIRECT). Decide everything yourself and ask nothing. Pick the conservative
  default, and record each decision as an assumption in the spec and in a `board.requirement`, so the
  report lists it. Stop and ask only when continuing would be unsafe: mains voltage, a battery chemistry
  without a protected cell, or a current beyond what the parts can be checked for.

In both modes, the end report states what was decided, by whom, and what is still open.

## Reference files

SKILL.md is the procedure. The reference files hold the engineering. Read each `engineering/` file at the
stage that names it. Before stage 1, list the technologies on the board and read each matching `applications/`
file. Each one gives the common failure modes, the calculations, the layout rules and the evidence required.

| File | Read at |
|---|---|
| [engineering/severity.md](engineering/severity.md) | before stage 0: grading every finding |
| [engineering/operating-states.md](engineering/operating-states.md) | stage 1 |
| [engineering/tracing.md](engineering/tracing.md) | stages 1, 4 and 6: finding what no check asks |
| [engineering/budgets-and-ratings.md](engineering/budgets-and-ratings.md) | stages 1 and 3 |
| [engineering/physical-design.md](engineering/physical-design.md) | stages 2 and 6 |
| [engineering/part-specs.md](engineering/part-specs.md) | stage 3 |
| [engineering/critical-nets.md](engineering/critical-nets.md) | stages 5 and 6 |
| [applications/usb.md](applications/usb.md) | any USB connector |
| [applications/switching-regulators.md](applications/switching-regulators.md) | a buck, boost or MCU core regulator with an inductor |
| [applications/mcu-and-clocks.md](applications/mcu-and-clocks.md) | a processor, crystal or external flash |
| [applications/sensors-and-imu.md](applications/sensors-and-imu.md) | any sensor, current sensing |
| [applications/batteries-and-power-paths.md](applications/batteries-and-power-paths.md) | a battery, several sources, outputs others can drive |

For a technology with no file here (RF, analog front ends, motor drivers, mains), apply the same pattern
yourself: find the maker's reference design and application notes, list their failure modes and calculations,
and write them into the spec.

**Reference designs.** For each IC with a datasheet layout section, an evaluation board or a reference design,
start from it: its values, its placement, its layout. Explain each significant deviation in the board source.

## Severity, and what a gate means

Every finding, failing or unverified row and open requirement gets a severity from
[engineering/severity.md](engineering/severity.md): Critical, Major, Moderate, Minor. An unverified row takes the
severity of its consequence.

**A known fault changes the design.** When you find that the design has a Critical or Major fault (USB back-feeds the
battery, a short is not interrupted), go back to stage 1 or 3 and design it out: another topology, another part, a
part added. Writing it down is not a resolution, and grading it lower to get past a gate is worse than the fault.
Declare each known fault with `board.risk(id, severity, text, ...)`: a critical one, and a major one no person has
accepted, fails `pcbdc check` and blocks the hand-off until the design changes.

**A gate passes when no Critical or Major item is open.** Moderate items are quantified and justified in the
spec, and Minor ones are recorded. Writing an item down as "open" does not pass a gate. You may run placement and
routing with Critical or Major items open to explore a floorplan, but you may not pass the review gate, export for
anything but a quote, or call the design complete.

## Common sense: the board must work as a thing

Use common sense, and apply the accepted design rules for each kind of part even when the request does not
mention them. Ask of every part: what does it sense, emit, touch or dissipate, and where must it be to do
that? Many constraints follow from the type of part, not from the spec:

- **Sensors measure where they sit.** An IMU sits at the centre of rotation, on a rigid area. A temperature
  sensor stays away from hot parts. A pressure sensor gets air but not airflow. A current shunt sits in the path
  the current takes, with Kelvin connections.
- **Radio needs space.** An antenna sits at the edge, with the keep-out the datasheet asks for.
- **Heat goes somewhere.** Hot parts get copper and space, away from electrolytics, batteries, sensors and the
  places people touch.
- **People and the outside world.** Connectors face out at an edge, with room for the plug. Controls can be
  reached and LEDs seen. Headers match what they plug into, pin for pin and polarity for polarity. Labels say
  what each pin is.
- **Noise and coupling.** Switch nodes are small, crystals are next to their pins, and analog inputs are away
  from both. Return paths are unbroken under fast or sensitive signals.

Stage 2 turns these into constraints, using [engineering/physical-design.md](engineering/physical-design.md).
If a constraint cannot be met on the chosen board, revisit the floorplan or the part. Do not route around it.

## Stages

### 0. Spec

Write `docs/<board>-spec.md` in the project. Turn every vague word into a number with a tolerance.
Fill this:

```
Request:          the sentence, verbatim
Inputs:           source, connector, voltage range, current available (and how the board learns it)
Outputs:          each rail or signal: voltage +- tolerance, current, connector, pinout, regulated or not
Controls/UI:      switches, LEDs, buttons, labels: what each does, in which state
Operating states: the table of stage 1 (sources, loads, faults, transitions)
Protection:       reverse, overcurrent, ESD, short at an output, back-feed: required behaviour of each
Mechanical:       size limit, mounting, connector positions, height, what it plugs into
Environment:      ambient temperature inside the enclosure, airflow, vibration, hand-soldered or assembled
Manufacture:      house (JLC), layers (2 by default), assembly side, budget per board
Placement:        functional placement answers of stage 2, with their limits
Critical nets:    the classification of stage 5
Assumptions:      every decision not stated by the user, marked (user) or (agent)
Findings:         every open item with its severity
```

Gate: in PLAN, the user has answered or accepted the proposed answers. In DIRECT, every line is filled.

### 1. Operating states, architecture and budgets

- **Operating states** ([engineering/operating-states.md](engineering/operating-states.md)). List every source of
  energy, including outputs and signal lines that other equipment can drive. Then list the states: each
  combination of sources, the transitions between them, load extremes and faults. For each state, trace where
  current can actually flow: body diodes, regulator reverse paths, ESD arrays, I/O clamps. The table goes into the
  spec, with a check and a severity per row. **Do this before choosing the topology.** It decides where the
  diodes, ideal diodes and switches go. For every connector contact also write down, in volts, what it can be put at in
  each state: this becomes `board.circuit.scenarios()` at stage 4. Then trace each source forward and each fragile pin
  backward ([engineering/tracing.md](engineering/tracing.md)).
- **Architecture.** Draw the block diagram in text, as in the docstring of `example_board.py`. Write one line
  per block saying why it exists. **Compare at least two candidates** in a table, as that docstring does, before
  choosing parts: behaviour in each fault (short, reverse, back-feed, weak source), current limiting, start-up,
  heat, part count and Extended types, and what the user has to know. Prefer the simplest candidate that meets the
  numbers and the states. Simpler is not better when it drops a protective function.
- **A protective function never disappears quietly.** When a later change replaces a part (for cost, stock or
  space), list what the old one did: current limit, soft start, reverse blocking, thermal shutdown, detection. Each is
  kept, or its loss gets a new row in the comparison and a severity. A PPTC is not a replacement for an active
  limiter: it holds 1.1 A, trips at 2 A after seconds, and a 1.5 A charger may never trip it.
- **Budgets** ([engineering/budgets-and-ratings.md](engineering/budgets-and-ratings.md)). Do voltage, current and
  thermal for every board, then each other budget that applies: inrush, protection, signal integrity, noise,
  mechanical. Every part in a power path takes part, including fuses, switches, connectors, ferrites, vias and
  copper. Thermal uses the ambient inside the enclosure and the copper the board actually has. As a rule of
  thumb, a linear regulator fits below about 0.5 W in SOT-223. Above that, use a buck, but the thermal budget
  decides.

Gate: the comparison is in the spec with the reason for the choice. Every state has a defined, safe outcome, or a
graded finding that is not Critical or Major. The budgets close with stated margins at the
worst case. Each block knows its worst current, voltage and dissipation.

### 2. Functional placement

Before any floorplan, answer the questions of [engineering/physical-design.md](engineering/physical-design.md)
for every sensor, antenna, connector, control, hot part and mounting feature, from what the finished product
does. Quantify each one: "IMU within 2 mm of the mounting-pattern centre: below 0.1 g error at 1000 deg/s".
Then turn each answer into a constraint: `At`, a small `InRegion`, a `board.cell`, `board.exclude` or a
requirement.

**No functionally important part moves just to help routing.** Relaxing a stage 2 constraint takes the
consequence recomputed at the new position. In PLAN mode the user must agree. In DIRECT mode it must stay
within the spec's limit, and be recorded as an assumption.

Gate: every constraint has a number, a reason and a form in the source.

### 3. Parts

First write a **spec card** for each part, from the budgets
([engineering/part-specs.md](engineering/part-specs.md)): function, supplier category, the ratings the design
relies on at the operating point, mechanical needs, and the plausible wrong parts that must be excluded. The
card becomes the search:

```
pcbdc parts functions                                            # the vocabulary
pcbdc parts pick ldo vout=3.3V 'iout>=0.5A' --class econ --footprint known
pcbdc parts pick resistor r=5.1k package=0603 --class basic
pcbdc parts show C6186                                           # full record: category, attributes
pcbdc parts alt C6186 --class econ                               # same subcategory and package
```

- **Accept a part only if it meets every line of its card.** Write the card as a `board.part_spec` (the pick
  function, package and conditions) and run `pcbdc parts verify BOARD`: a part whose subcategory is not the card's
  function fails, however well its numbers match, and a line the catalogue record lacks is unverified. Check each relied-on rating in the
  datasheet as well as the catalogue. If nothing meets the card, change the card on purpose and record why.
- **Ratings by part type**, from the table in
  [engineering/budgets-and-ratings.md](engineering/budgets-and-ratings.md): effective MLCC capacitance at its
  DC bias, inductor Isat against the current limit, fuse hold current at the hot ambient, FET R_DS(on) at the real
  gate drive, TVS clamping at the pulse current, the switching rating of a switch. Do not use a blanket multiplier.
- **Rank** what meets the card: a Basic or Preferred part with a known footprint (`project:`, `library:` or
  `kicad:`); then an Extended part with a known footprint; then anything else. Accept a worse rank only for a
  significant gain, and say which gain. An alternate satisfies the same card. A cheaper part with a worse card
  line is a design change, not an alternate.
- **Price sanity.** `pcbdc parts verify` adds a price note, with the cheaper parts, when a part costs over three
  times what the cheapest parts meeting the same card cost. Find out why before accepting it, and also when a non-core part is a
  large share of the BOM.
- **Datasheets.** Download into `data/` (for example `data/C6186.pdf`) and read the datasheet of every part except
  resistors and indicator LEDs. That includes capacitors in power, timing or filter roles (DC-bias data),
  inductors, fuses, crystals, switches and connectors. Check that its title is the same part and package: makers
  reuse names. Take every number in the model from it, with page or section. If you cannot get the datasheet,
  prefer a part you can document. Otherwise leave the model unreviewed, so its rows show as unverified.
- **Footprints.** Use KiCad's own library (`[assets] global`). Check the land pattern against the
  datasheet drawing, and check pad 1 and rotation against the house with `pcbdc parts orient`.
  `pcbdc parts easyeda CODE --personal-use` converts the house's footprint. It is the last resort, for
  personal use only, its licence notice must be kept, and it must never be published or committed to a
  public repository.

Gate: every part has a card it meets (`pcbdc parts verify`: no fail; each unverified line settled in the
datasheet), an MPN, an LCSC code and class, and a footprint whose source is known.
Every part that is not a resistor or indicator LED has a datasheet in `data/`.

### 4. Board source with its checks

Copy `example_board.py` to `boards/<board>.py` and replace the circuit. Keep its sections:

1. Device models with `Evidence(...)`: the values, the datasheet section, and `reviewed`. An agent writes
   its review as "agent <date>, ...; awaiting human sign-off". Never put a person's name on a review they
   did not do. Datasheet needs (`bypass`, `series`, `pull`) go on the model, with `path_mm`/`loop_nh` where the
   layout matters.
2. The board: outline, footprints, nets, parts, placement with the stage 2 constraints. Fix the connectors and
   give the rest regions. Bind every pad: `None` is a deliberate no-connect.
3. Purchasing: `sourcing` and `supplier` for every assembled part, and its card as a `part_spec` (`CARDS`).
4. Power tree: `power_source`, `power_series`, `power_convert`, `power_load`, `dissipation`, `ampacity`,
   `power_environment`.
5. Intent: one `board.expect.*` contract per thing a part must do: pulls, switches, supply ranges,
   decoupling, diode orientation, clamps (see docs/circuit/reference.md). Every number cited.
6. Scenarios: `s = board.circuit.scenarios()`, `s.outside(contact, name, normal=, absent=None, reversed=, surge=,
   reason=)` for every connector contact, `s.supplies('on', {...})` and `s.supplies('off')`. **Declare facts, not verdicts**:
   what the contact can be put at and what each pin survives (`abs_max`, `abs_min`, `abs_max_over_supply`,
   `abs_max_unpowered` from the absolute maximum table and its footnotes). pcbdc computes the voltage at every pin in
   every combination. A voltage you worked out yourself and typed into `levels(v_max=)` checks your arithmetic, not the
   circuit.
7. Operating states: one check per row of the stage 1 table: `no_path`, `supply_or`, `reverse_polarity`, or a
   `board.circuit.mode` with its expectations. A path check crosses no rail unless asked: check back-feed with
   `no_path(..., via_rails=True)` (engineering/operating-states.md). State `body_diode=` on every `linear_supply` and
   `switching_supply` from the datasheet; unstated, a path that needs it is unverified.
8. Open items: `board.requirement(id, Unknown or Hard, '[Severity] text')` for what no check can close, such as
   fit, the charger, or a person's review; `board.risk` for a fault the design is known to have.
9. Critical nets: a `net_class` per critical net and a `signal_path` per signal with series parts, filled at stage 5.

Then run `pcbdc parts verify BOARD`, `pcbdc check BOARD`, `pcbdc circuit BOARD` and `pcbdc receipts BOARD`, and

    pcbdc check BOARD --require-covered backfeed exposed source_states bypasses clamps

which fails while something of these areas is unanswered: the coverage line alone does not stop you. `exposed` lists
IC pins a connector reaches without an answer in every scenario, `bypasses` the parts that tap an input net ahead of its
reverse-polarity protection (a battery divider is the classic one), `clamps` a TVS that names no pin it protects.

- **Break each protection once.** For every part the design relies on for protection, use `pcbdc.circuit.testing.flips`, or
  edit a copy: remove the part, or move the tap to its wrong side. The row that claims the protection must fail. One that
  still passes does not check it.
- **Tie every line of the states table to a row id.** A sentence in the table without a row is a claim nobody checks:
  write the row, or grade the line as an open requirement.

- **When a check fails, fix the design rather than the check.** A failure often means a part choice was
  wrong: a part too hot, a rating too low, too much dropout, a body diode in the wrong place. Go back to stage 1
  or 3, and reconsider the part or the topology.
- Change a requirement only when it was your own assumption. In PLAN, ask before changing one the user
  stated.
- Record the decision and its cause in the module docstring.

Gate: 0 failing Hard rows; `backfeed`, `exposed`, `source_states`, `bypasses` and `clamps` covered, or each gap graded. Every unverified row has a severity, and none is Critical or Major unless the only
person who can close it is a human reviewer (recorded as such).

### 5. Critical nets

Before the first routing run, classify the nets whose copper decides whether the circuit works
([engineering/critical-nets.md](engineering/critical-nets.md)): switch nodes, hot loops, boot, feedback, crystal,
decoupling, differential pairs, analog inputs, high-current paths, antenna feeds. Find them from the pad roles of
the device models, not from net names. Take each limit from the datasheet's layout section or the reference
design, and label project limits as such.

Express each net in the source in two ways:

- the steering and checks pcbdc has: `route_net(layers=, preferred_width_mm=, role=, priority=)`, `diff_pair`,
  `impedance`, `path_mm`/`loop_nh` on the model's needs, and `board.cell` for the parts of a hot loop or a crystal;
- a `board.net_class(net, kind, max_length_mm=, max_area_mm2=, max_vias=, layers=, away_from=, pair=, reason=)`
  per net, which the KiCad check measures on the saved copper and `summary.md` tables per seed. The circuit
  coverage line counts the switch, feedback and crystal pads whose net has no class;
- a `board.signal_path(name, driver_pin, receiver_pin, through=[...], source_within_mm=, sink_within_mm=, max_length_mm=,
  max_vias=, pair=, reason=)` for each signal that runs through a series part. `net_class` and `diff_pair` see one net:
  a USB pair behind 27 ohm resistors can pass both while the resistors sit 20 mm from the driver. State the distance
  from the driver to its termination, and from the filter to the ADC pin it serves. The placer then holds it.

Ground copper is a critical net too, and no other check looks at it: an RP2350 whose only ground pad had one 0.1 mm track
to one via passed everything. For every ground pad of an IC, and for the catch diode and the TVS, declare
`board.plane_path(pins, min_vias=, min_width_mm=, reason=)` and lay the copper that meets it: vias in an exposed pad
(`board.cell(ref, ..., vias=[...])` with `allow_via_in_pad`), a ground pour on the parts' layer, a `preferred_width_mm`
on the ground net.

**Vias in an exposed pad go between the solder paste apertures, not under them**: an open via drains the solder of the
joint. Read the footprint's paste pattern before choosing the offsets. The check lists every such via (`paste-vias`, a Soft
row that a clean check does not stop at). Where the array must sit under paste, order filled and capped vias, with
`allow_via_in_pad(ref, pins, treatment='filled-capped')`; that costs extra, so say it in the report.

Two more facts no router knows:

- `board.sense_tap(pin, at, reason=)` for every feedback and Kelvin pin: its own copper to the capacitor or shunt it measures.
- `board.keep_nets_out(ref, nets, margin_mm=, reason=)` for what must not run under a sensor, crystal or antenna: the
  battery, switch and motor nets.

A functional group is placed as one `board.cell`: a converter with its inductor and capacitors, back-to-back FETs with
their gate parts, a crystal with its load capacitors, the USB resistors at the processor.

Then `pcbdc check BOARD --require-covered backfeed exposed critical_nets signal_paths ground_pads` must pass.

Gate: every net touching a converter's switch, boot or feedback pin, a crystal, a differential pair, an ADC or
sense input, an antenna or a path above about 0.5 A has a class and cited limits, and every signal through a series
part has a `signal_path`. Every IC ground pad, catch diode and TVS has a `plane_path`, every feedback and Kelvin pin a
`sense_tap`.

### 6. Place and route

Follow the `pcbdc` skill:

- `pcbdc place BOARD --seeds 1 2 3 4`
- then `pcbdc run BOARD --seeds 1 2 3 4` (4 to 6 seeds; `--recipe dense` only when crowded)
- read `summary.md`;
- for each seed with 0 opens and a clean KiCad check, read the "Critical nets" table of `summary.md`: each
  `net_class` measured on that seed's saved copper. `net_report.py`, next to this file, measures any saved board
  from a JSON of limits, for a board without classes or a quick look (`--limits FILE` or `--nets NET...`).

- **Pick the seed** with 0 opens, a clean KiCad check and every critical-net limit met. Use the route-quality score
  only to choose between seeds that are equal on those.

When routing fails, or every seed fails the same critical net, change the floorplan, not the router or the limit:
region size, connector positions, a cell with the reference layout's offsets, layer count.

- **Edge connectors.** Work out a fixed connector's position from its courtyard, not its body. Allow only the
  overhang the mouth needs.
- **Parts that must sit together.** Hold a decoupling capacitor, a converter's inductor and capacitors, or a crystal
  and its load capacitors at their pins with `board.cell` on the IC. A distance limit between two free parts
  only pulls them together while placing, and the routed board can still fail it.
- **USB-C receptacles bring VBUS out on both sides of the contact row.** Join the two pad pairs with cell copper
  under the connector body (`board.cell('J1', {}, tracks=..., exits=('J1.A9',))`), clear of the locating pegs.
  Otherwise either a wide VBUS track or CC1 and CC2 must loop round the connector.
- **Look at the copper, not only at the opens.** `summary.md` has a route-quality line per seed: detours, narrow
  track in the open, passages between pads. A rail or a signal that takes a long way round on every seed is a
  floorplan problem.
- **What a person handles from above** (a switch, an LED) gets a region, not a fixed point.
- **Check the functional placement on the routed board**: look at the render and confirm that each stage 2 answer
  still holds. Note where each constrained part ended up ("IMU 0.4 mm from centre").

Gate: one selected seed with 0 opens, 0 KiCad errors, its checks re-run on the routed board, every critical-net
limit met or graded, and every stage 2 constraint held.

### 7. Independent review

Make the review pack on the machine that has KiCad (through the bridge when that is another machine):

```sh
pcbdc handoff RUN/BOARD/seed-N -o review/BOARD-sN
```

It writes the routed board with its `.kicad_pro`, the pin map, the stored check, every verdict worst first, the critical-net
table, kicad-cli renders of each copper layer and silkscreen and 3D views, the selection database, the part-card
receipt and a hashed manifest. Its README says whether the pack is complete and what is missing. Add to it:

- the original request, verbatim;
- the spec, with its assumptions, operating-states table, budgets and spec cards;
- the board source;
- the BOM with exact identities (`PARTS` and `CARDS` are in the source; `pcbdc parts classes BOARD`);
- the datasheets in `data/` and the reference designs used;
- the reports `pcbdc check`, `circuit` and `receipts` print, and the run's `summary.md`.

Start **three** sub-agents (Sonnet or Opus) that have not seen your reasoning. Each gets the whole pack and
`review.md`, next to this file, as its brief, with one perspective: **electrical**, **physical** or
**manufacturing** (the sections of `review.md`). Each recomputes the critical numbers itself rather than checking
yours.

Fix what they confirm, then rerun stage 4 and, if the layout changed, stages 5 and 6. Grade every finding you do
not fix.

Gate: no Critical or Major finding left open; Moderate ones quantified in the spec.

### 8. Hand-off

- `pcbdc export <seed dir> -o output/<board> --quote-only`
- `pcbdc handoff <seed dir> -o output/<board>-handoff`: the board **with** its `.kicad_pro` (a board file without
  its project file loses its design rules and net classes in KiCad), the pin map for firmware, renders
  and the hand-off check. Its README must say Complete. The one item that may still block is a review only a person
  can do; fix every other one.
- **Copy the pack whole, then verify the copy.** Never pick files out of it by hand: that is how a project file
  and `pin-map.csv` go missing. 3D models are left out on purpose: they are large and the renders show the parts. Wherever the board is published (an examples folder, a release, another
  repository), run `pcbdc handoff --verify DIRECTORY` there, on a machine with KiCad. It works on a clean copy, away
  from the run and its caches: project file, links, every file the documents name, and KiCad's DRC again. Its
  output goes into the report.
- Report in `docs/<board>-report.md`, kept short:
  - a status line: `Complete (quote)` when the hand-off is complete and no Critical or Major item is open,
    otherwise `Incomplete`;
  - what was built,
  - the spec, with the assumptions marked (user) or (agent);
  - the parts with class and cost;
  - the check summary: passing, unverified, open requirements;
  - the selected seed, its critical-net table and where each functionally placed part ended up;
  - the open findings by severity, Critical first, with who can close each;
  - what a person must still do before ordering: review the agent-checked models, check fit, and do
    first power-on with `pcbdc circuit BOARD --bringup DIR`.

Do not call the board production-ready. Zero opens and passing checks mean that what was checked holds.
