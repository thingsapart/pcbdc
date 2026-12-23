# Switching regulators

Read when the board has a buck, boost, buck-boost or an MCU core regulator with its own inductor.

Start from the maker's reference: the datasheet's design procedure, its layout section and the evaluation board.
Use their component values and copy their layout as closely as the board allows. Explain each deviation in the
board source.

## Common failures

- **Input transient above the rating.** Battery leads and hot-plugging ring to nearly twice the supply. A 6S pack
  (25.2 V) with ESC spikes needs a converter rated well above it, input capacitance at the converter, and often a
  TVS.
- **Inductor saturation.** The inductor's Isat must exceed the converter's current limit, or at least the peak
  current (DC plus half the ripple) at the worst input, with the shortfall stated.
- **Too little effective input or output capacitance.** MLCCs lose most of their value at DC bias. Stability and
  ripple depend on the effective value.
- **Minimum on-time.** At high Vin, a low duty cycle at a high switching frequency falls below t_on,min, and the
  converter skips pulses or loses regulation. Check D = Vout / Vin,max against f_sw x t_on,min.
- **Back-feed through the high-side switch.** If another source holds VOUT up (USB on the 5 V rail), current flows
  through the inductor and the high-side FET's body diode into VIN. Block it with a diode or an ideal-diode
  controller on one of the paths, or choose a converter that blocks reverse current. State `body_diode=True` on the model
  (False only when the datasheet claims reverse blocking): without it `no_path` cannot decide.
- **Noisy layout.** A long switch node, a hot loop through vias or a feedback trace beside the inductor causes
  EMI, jitter and, in the worst case, instability.

## Calculations

| What | Formula or source |
|---|---|
| Duty cycle and on-time | D = Vout / Vin (buck); t_on = D / f_sw at Vin,max against t_on,min |
| Inductor ripple | dI = (Vin - Vout) x D / (L x f_sw); peak = Iout + dI/2 |
| Input capacitor RMS current | Iout x sqrt(D x (1 - D)) |
| Output ripple | dI / (8 x f_sw x C_eff) + dI x ESR |
| Feedback divider | Vout = Vref x (1 + Rtop / Rbottom), with resistor tolerance and Vref accuracy: `feedback_voltage` |
| Efficiency and dissipation | From the datasheet's curves at the operating point; T_j from that loss |

## Layout

| Net | Rule |
|---|---|
| Hot loop (VIN, CIN, GND of a buck) | CIN beside the VIN and GND pins on the same layer, no vias inside the loop. Declare it with `bypass(..., path_mm=, loop_nh=)` on the device model |
| Switch node | Only as large as the current needs: from the SW pin straight to the inductor on the IC's layer. No vias unless the maker's layout uses them. Nothing sensitive beside or under it. |
| Boot capacitor | Beside the BST and SW pins, same layer |
| Feedback | Divider beside the FB pin. Sense taken at the output capacitor, with its own track: `sense_tap(top of the divider, 'C_OUT.1')`, or the regulator's own sense pin. Routed away from the SW copper and the inductor, over ground. |
| Ground | The IC's ground pad and the CIN and COUT returns joined with short copper and several vias to the plane: `plane_path` on the IC's ground pad and the catch diode |

Each of these nets gets a `board.net_class` with its limits ([../engineering/critical-nets.md](../engineering/critical-nets.md)).
When a run gives a long switch node on every seed, the floorplan is the cause. Move the inductor and capacitors into
a `board.cell` on the converter, at the offsets of the reference layout.

## Evidence

The datasheet's pin table, electrical characteristics (Vin range, current limit, t_on,min, Vref), design procedure
and layout section. The inductor's Isat, Irms and DCR. The capacitors' DC-bias curves.

## Checks

`switching_supply_range`; `feedback_voltage`; `decoupled`; the needs on the model (`bypass` for CIN/COUT with
routed-copper limits, `series` for the boot capacitor and the inductor); `dissipation`; operating modes for the
back-feed states; a `net_class` for SW, BST and FB.
