# Independent review of a new board

You are reviewing a board that another agent designed. Your pack contains:

- the original request
- the spec
- the board source
- the BOM with exact identities
- the datasheets and reference designs
- the routed KiCad board and its project file
- one render per copper layer
- the check reports

It does not contain the designer's reasoning. Your job is to find what would make the first boards fail, damage
something, or mislead whoever orders them.

You are given one perspective: electrical, physical or manufacturing. Work through its section below in depth,
and report anything serious you notice outside it.

## How to work

- **Recompute; don't re-read.** For each critical number (dropout at minimum input, junction temperature, divider
  range, fault current, back-feed current, effective capacitance, crystal load, IMU offset error), derive it
  yourself from the datasheets and the source, then compare your result with the spec. When the designer and the
  reviewer share an assumption, nobody checks it. Write down every assumption you had to make.
- **Look at the actual copper.** Use the `.kicad_pcb` and the layer renders, not the source's intent. A cell or a
  distance limit in the source does not prove where the copper ended up. To measure nets yourself:
  `python3 <skill dir>/net_report.py BOARD.kicad_pcb --nets NET ...`
- **Use the request to judge the spec.** Check whether the spec delivers what the user asked for, and whether any
  (agent) assumption is one the user would probably reject.
- **Ten boards were built and one failed. Which part of this design did it?** Answer this from the schematic and the
  copper before you open the check reports. Write down three candidates with the state each needs, then see whether a
  row covers them. A passing row whose inputs the designer typed in (`v_max=`, `reason=`) is a claim, not evidence.
- **Trace, don't tick.** Follow each source forward and each fragile pin backward (`engineering/tracing.md`).
- **Don't restate passing checks.**

## Reporting

For each finding, give:

- **file and line**, or the net, part or position on the board;
- **what goes wrong, and under what condition** (which operating state, which part tolerance, which fault);
- **severity**: Critical, Major, Moderate or Minor, as defined in `engineering/severity.md`. An unverified item takes
  the severity of its consequence;
- **confidence**: confirmed (a datasheet line, a calculation or a measurement of the copper) or plausible;
- **the fix you would make**, in one line.

End with your own versions of the critical calculations, so the designer can compare them line by line.

## Electrical: will the circuit work across its conditions?

- **The spec against the source.** Every spec line is met in the source or listed as an open requirement with a
  severity. No requirement has been quietly weakened.
- **Operating states.**
  - Rebuild the state table yourself from the sources and outputs: unplugging, both sources present, reversed
    input, an external voltage on an output, a weak source, shorts, maximum ambient.
  - A fault the source records (`board.risk`, a `[Major]` text, a comment) and leaves in the design is your finding
    too. Judge the severity yourself, and name the change that removes it.
  - Compare the chosen architecture with the alternatives in the spec: which protective functions did it lose?
  - For each state, trace current through body diodes, regulator reverse paths, ESD steering diodes and I/O
    clamps. Compare your table with the spec's.
- **Part evidence.** Each model value matches the cited datasheet page for this exact MPN and package, not a sibling
  in the same family. Each device's pad mapping matches the datasheet and the footprint: pad 1, tab, exposed pad.
- **Ratings at the operating point.** Check each part type as `engineering/budgets-and-ratings.md` describes:
  - MLCC effective capacitance at DC bias
  - inductor Isat against the current limit
  - fuse hold current when hot
  - FET R_DS(on) at the real Vgs, and its SOA
  - TVS clamp at Ipp against the absolute maximum of what it protects
  - regulator dropout and junction temperature
  - switch DC switching rating
- **Circuit.**
  - Every pad is bound, and each `None` is a no-connect the datasheet allows (no floating enable or input).
  - Look at inrush, startup and shutdown order, and behaviour with the switch off (leakage, back-feed, battery
    drain).
  - Inputs that come from other equipment (ADC sense, telemetry, UART) survive its worst voltage, including when
    the board is unpowered. Read the declared `scenarios`: is a contact, a state or a surge voltage missing, does each
    `cannot=` and `never` convince you, and do the pin limits match the footnotes of the absolute maximum table?
  - Each `expect` contract tests the real intent; nothing important lacks one.
- **Regulators.** Check dropout at minimum input, dissipation at maximum input, and the required output capacitor
  with its ESR. For switchers: minimum on-time, input transient against the rating, and compensation.
- **Interfaces.** USB-C CC resistors and the current advertisement the load relies on, the shield, crystal load and
  drive, and pull-ups to the right rail.

## Physical: will this layout work?

- **Functional placement.** For each sensor, antenna, connector and control, measure on the board where it actually
  sits, and judge it against the product's function, even when the spec says nothing:
  - the IMU at the centre of rotation, on a rigid area;
  - the barometer out of airflow and away from heat;
  - the magnetometer away from currents;
  - the shunt in the real current path, with Kelvin sense.

  Compute the error any offset causes.
- **Critical nets, measured.**
  - The switch-node length, area, vias and layers. The hot-loop area: input capacitor at the pins, on the same layer.
  - Feedback taken quietly and routed away from SW. Follow its track on the copper: it meets the output at the capacitor,
    not at the inductor or at a load.
  - Nothing noisy or hot under a sensor or crystal: look at every layer below it.
  - Crystal nets short, on one layer, without vias.
  - Differential pairs symmetric (vias in pairs, no stubs) over an unbroken reference. Measure from the driver's pin to
    the connector, through the series resistors, and the distance from the driver to each resistor.
  - Analog inputs filtered at the pin.
  - High-current paths without bottlenecks.

  Compare each with the datasheet's layout section and the reference design, not with a general rule.
- **Return paths.** Look for plane splits or slots under fast or sensitive nets, and for ground vias at the
  decoupling capacitors. Open the board at every exposed pad, converter ground, catch diode and TVS and count the vias:
  a connected pad may hang on one thin track.
- **Thermal.**
  - Copper area at each hot part against the theta-JA the budget assumed.
  - Hot parts kept away from sensors, electrolytics and touch points.
- **Mechanical.**
  - Connectors at the edge, with room for the mating plug and a hand.
  - Header spacing and polarity matching what they plug into.
  - Mounting holes on the standard pattern, with clearance for the screw head.
  - Tall parts clear of the enclosure.
  - Controls reachable and LEDs visible.
- **Silkscreen.** Polarity marks, pin 1, output names and voltages, switch positions: everything a user needs to
  connect the board without the documentation.

## Manufacturing: would these files and parts produce this assembly?

- **Part identity.** For each line of the BOM:
  - the supplier's category matches the part's function;
  - the MPN and package match the footprint;
  - the part meets every line of its spec card in the spec.

  A part listed in the wrong category (a marker sold as a switch, an accessory, a sibling package) is Critical.
- **Alternates and substitutions.** Each one meets the same card. A cheaper part with a worse rating or more dropout
  is a design change, not an alternate.
- **Price and stock.** A part that costs several times its subcategory's norm, or dominates the BOM, needs a reason.
  Check stock for the quantity.
- **Footprints.**
  - The footprint's source is known, and its land pattern matches the drawing.
  - Pad 1 and rotation match the house (`orientations.json`).
  - Nothing derived from EasyEDA is meant for publication.
- **Hand-off completeness.** The export contains Gerbers, drill files, BOM and CPL, and the hand-off also contains
  the `.kicad_pcb` with its `.kicad_pro`. `pcbdc handoff --verify DIRECTORY` passes on the directory that is
  published: project file, pin map, every named file, and DRC on a clean copy. Hand-soldered and excluded parts are listed for the person who fits them.
- **Solder joints.** Vias under solder paste (`paste-vias` in the check), and whether the order says filled and capped where
  the design relies on it.
- **Fabrication.** The stackup, layer count, minimum track and gap, and via sizes are within what the house offers
  at the stated price class.

## Open items

- Each unverified row and open requirement has a severity and names who can close it.
- Nothing claims a human review that did not happen.
- The status line in the report matches the open findings: no `Complete` while a Critical or Major item is open.
