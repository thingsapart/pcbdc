# Batteries and power paths

Read when the board has a battery, more than one power source, or outputs that other equipment can drive.

## Common failures

- **Source contention.** Two sources on one rail through diodes or FETs that do not block back to each other:
  USB feeding the battery lead and ESC, or a battery feeding a USB host.
- **Back-feed through a converter.** A buck whose output another source holds up conducts back into its input
  through the high-side body diode ([switching-regulators.md](switching-regulators.md)). For a flight controller
  on USB with the battery unplugged, this puts 4-5 V on the battery lead and into the ESC. That is Major until this
  ESC is known to tolerate it, so design it out: a Schottky or ideal diode between the converter's output and the rail
  USB feeds, or a converter that blocks reverse current. State `body_diode=True` on the converter's model.
- **Reverse battery.** A reversed pack or a wrongly crimped lead drives every rail negative through each
  regulator's body diodes. Decide the behaviour: a series P-FET, an ideal-diode controller, a fuse and clamp, or a
  keyed connector, stated in the spec.
- **A tap ahead of the protection.** A sense divider, a TVS or an indicator on the raw battery net sees the reversed pack
  and the surge that the diode or FET behind it stops: 100k/10k puts -2.3 V on the ADC pin at -25.2 V. Take the tap behind
  the protection and correct for its drop in firmware, or clamp the pin. The coverage area `bypasses` lists such parts.
- **Transients on long battery leads.** Inductive kickback from motors and ESC switching rings the battery rail
  well above the pack voltage. Add input capacitance at the entry, a TVS chosen for its clamping voltage at the
  expected pulse, and a converter rated above the clamp.
- **Battery drain when off.** Dividers, LEDs, regulator quiescent current and leakage of Schottky diodes when hot.
  Compute the off-state current and the time to flatten the battery.
- **Charging and protection.** Lithium cells need a protected cell or a protection IC, a charger whose termination
  suits the chemistry, and a temperature input if the cell has one. In DIRECT mode, stop and ask if the request
  implies an unprotected lithium cell.
- **Back-to-back FETs spread over the board.** They block both ways only as a unit: two sources or drains joined, one
  gate drive. Keep them and their gate parts in one `board.cell`, and limit the net between them.
- **Outputs driven from outside.** A breadboard rail, a servo header or a 5 V pin can be driven by other
  equipment. That state belongs in the operating-states table.

## Calculations

| What | How |
|---|---|
| Source selection | For each source combination: which source supplies each rail, and how much current flows back into each other source (target: 0, or below a stated leakage) |
| Reverse current | Through each body diode, LDO reverse path and ESD steering diode in every state |
| Drop in the OR-ing element | Schottky Vf at current and temperature, or R_DS(on) at the real gate drive |
| Off-state drain | The sum of all paths with the switch off, then the battery capacity divided by that sum |
| Transient clamp | TVS Vclamp at the expected Ipp against every input rating on the rail |
| Battery sense | Divider ratio and its accuracy; the ADC pin's voltage with the pack at its maximum, reversed, in a surge, and with the MCU unpowered: `scenarios` works them out |

## Typical structures

| Need | Structure | Check |
|---|---|---|
| USB or battery, whichever is present | Schottky on each source, or ideal-diode controllers | `supply_or`, `ideal_diode` |
| USB must not reach the battery or ESC | A diode or ideal diode between the USB rail and the converter output, or a converter with reverse blocking; nothing from 5 V back to VBAT | `no_path(n['5V'], n['VBAT'], via_rails=True)` with `body_diode=` stated, a mode with USB only and `expect.current` |
| Reverse battery | Series P-FET, gate to ground through a resistor, Zener clamp on Vgs | `reverse_polarity`, mode with `ratings` |
| A charger on the protected side | `reverse_polarity(..., backfed=True, guard=REF)` | as written |

## Layout

High-current paths are wide and short, with enough vias for the current (via current table). The TVS and input
capacitors sit at the battery entry. Sense dividers take their tap close to the ADC pin, with the filter capacitor
at the pin.

## Checks

The operating-states table, one mode per row, `power_source` per source with its real capacity, `ampacity`,
`dissipation` for the OR-ing parts, and requirements for chemistry and protection.
