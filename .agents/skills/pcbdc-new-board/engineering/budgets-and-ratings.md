# Engineering budgets and component ratings

A budget is a worst-case calculation that closes with a stated margin. Write each one in the spec as a short table
with its inputs, formula and result, and carry its numbers into the board source, where a pcbdc check holds them.
Work out only the budgets that apply. A breadboard supply has no signal-integrity budget, but every board has a
voltage, current and thermal budget.

## The budgets

| Budget | Establish | Held in pcbdc by |
|---|---|---|
| Voltage | The minimum and maximum voltage at each load across input range, tolerances, temperature and every series drop (fuse, FET, diode, ferrite, connector, copper) | `linear_supply_range`, `switching_supply_range`, `power_series`, the power audit's voltage drop |
| Current | Continuous, peak, startup and simultaneous loads per rail and per branch | `power_load` per mode, `power_capacity_margin`, `ampacity`, `power_width` |
| Thermal | Dissipation of each lossy part at its worst operating point; junction temperature at maximum ambient with the cooling that actually exists | `dissipation(ref, theta_ja_c_per_w=, max_c=)`, `power_environment(ambient_c=...)` |
| Inrush | Input capacitance with downstream capacitance, source current limit, hot-plug ringing, soft-start | a mode with `settles`/`rise`, `pcbdc sim`; otherwise a requirement |
| Protection | Fault current, the protector's response time, energy in the fault, recovery | `clamp_rating`, `reverse_polarity`, a mode with `current`; fuse curves as a requirement |
| Signal integrity | Impedance, length, skew, reference continuity of fast or clocked nets | `impedance`, `diff_pair`, critical nets ([critical-nets.md](critical-nets.md)) |
| Noise | What each sensitive measurement can tolerate, what the switching sources emit, how they couple | placement constraints, critical nets, filtering parts and their needs |
| Mechanical | Tolerance stack of connector positions, mating clearance, mounting, access for hands and plugs | fixed `At` placements, `allow_overhang`, clearance regions, requirements |

### Every part in a power path counts

List the parts in series from each source to each load: connector contacts, fuse (cold resistance and its rise
when warm), FET R_DS(on) at the real gate drive and at hot temperature, diode forward voltage at the real current,
ferrite DC resistance, inductor DCR, vias and copper. Add up the drop at the minimum source voltage and maximum
current, then compare it with what the load accepts. A drop no check measures still goes into the table.

### Thermal: use the copper the board has

A datasheet's theta-JA is measured on a JEDEC test board, usually 76 x 114 mm with planes. A small two-layer
board cools worse. Use the datasheet's own curve against copper area when it has one. Otherwise raise theta-JA
by about a third for a small board and say so. Always state the ambient inside the enclosure, not the room's.

    T_j = T_ambient + P x theta_JA        P (LDO) = (V_in,max - V_out) x I_out + V_in,max x I_q

Junction limit: keep at least 15 to 25 C below the absolute maximum, and check the part's derating curves. A
regulator whose thermal shutdown triggers in normal use is a Major finding.

## Ratings by part type, not one multiplier

A blanket "1.5 x" is too crude: it hides the effects that make parts fail, and it over-specifies the ones that do
not matter. Use these per type. Each line says what to compare, and at which operating point.

| Part | Check | Typical acceptance |
|---|---|---|
| MLCC | Effective capacitance at the working DC bias, temperature and ageing, from the maker's DC-bias curve for that exact part number; the voltage rating | Effective capacitance meets the IC's minimum. Rated voltage at least the working voltage plus transients. X5R/X7R lose 30-80 % in small packages near their rating. |
| Electrolytic / polymer | Ripple current at temperature, ESR as the regulator's stability needs it, lifetime at the hot spot | Ripple within the rating at the board's temperature |
| Resistor | Power at the worst voltage; pulse rating for inrush or ESD paths; voltage rating for dividers on high rails | P at most half the rating; element voltage within the limit |
| Inductor | Saturation current against peak current (DC plus half the ripple, and the current limit of the converter); RMS current against the heating rating; DCR in the efficiency and thermal budgets | Isat above the converter's current limit (or the peak, with the shortfall justified); Irms above the load |
| Ferrite | DC current rating (impedance drops with bias), DC resistance in the voltage budget | Rated current above the load |
| Fuse / PTC | Hold current at the hottest ambient (derating curve); trip time at the fault current; voltage and interrupt rating; resistance in the voltage budget | Holds the maximum load at maximum ambient; trips within what the source and copper survive |
| MOSFET | R_DS(on) at the actual gate drive (not the headline Vgs), hot; Vgs(max) with transients; Vds with ringing; safe operating area for linear or switched-on-into-capacitance events; body-diode direction | Vds rating above the transient peak; dissipation within the thermal budget |
| Diode / Schottky | Forward voltage at the real current and temperature; reverse leakage at hot temperature (Schottkys leak far more when hot); reverse voltage rating | Leakage acceptable in the off state; Vr above the reverse peak |
| TVS | Stand-off voltage above the maximum working voltage; clamping voltage at the expected pulse current below the protected part's absolute maximum; capacitance on data lines | Vclamp at Ipp below the abs max of what it protects |
| Linear regulator | Dropout at the maximum current and minimum input, hot; dissipation and T_j; stability with the chosen output capacitor (type, ESR range); reverse current when output exceeds input | Output in tolerance at Vin,min; T_j within the budget |
| Switching regulator | Input rating above the transient (battery spikes, hot-plug ringing); current limit against the inductor's Isat; minimum on-time at Vin,max; compensation with the chosen capacitors; behaviour when VOUT is held up from outside | Everything above from its datasheet's design procedure |
| Switch / button | DC rating for the load it switches, not only for carrying; contact resistance in the budget; actuator force and travel for its use | DC switching rating above the current it breaks |
| Connector | Current per contact at temperature, mating cycles, voltage, the mating part and its orientation | Contact current within the rating with all contacts loaded |
| Crystal | Load capacitance against the oscillator's range; ESR against the oscillator's maximum; drive level | Within the MCU's crystal requirements |

When a datasheet value is missing for the operating point, the row stays unverified with its severity
([severity.md](severity.md)). Do not interpolate in silence.
