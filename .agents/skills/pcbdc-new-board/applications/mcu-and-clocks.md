# Microcontrollers, crystals and flash

Read when the board has a processor, a crystal or oscillator, or external memory.

Start from the maker's hardware design guide and reference board (for example Raspberry Pi's "Hardware design
with RP2350" and its minimal design files). Their placement of the crystal, flash and core regulator is the
baseline. Explain each deviation in the source.

## Common failures

- **Crystal far from its pins, routed through vias.** The oscillator sees the trace capacitance and picks up noise.
  It may start slowly, run off frequency or not start at all over temperature. USB Full Speed needs its bit rate
  within +-0.25 % (High Speed +-500 ppm), and the crystal's tolerance, drift and load error all count against it.
- **Wrong load capacitors.** C1 = C2 = 2 x (C_L - C_stray). Stray is typically 2-5 pF and must be stated.
- **Crystal drive too high.** Some MCUs need a series resistor on XOUT (for example the RP2350's 1 kOhm). That
  resistor sits beside the XOUT pin, and the XOUT_R net is as short as XIN. Keep its footprint when the maker's
  reference design has one: 0 ohm costs nothing, and a missing footprint cannot be fitted. Leave it out only with the
  drive level worked out from this crystal's datasheet.
- **Core regulator layout** (RP2350 VREG_LX, others): this is a switching regulator. Apply
  [switching-regulators.md](switching-regulators.md).
- **Missing decoupling at a pin.** Every supply pin has its capacitor at the pin, not elsewhere on the rail.
- **Boot and reset.** Strap pins have defined levels at power-up. Pull-ups go to the right rail, and buttons
  cannot short a rail.
- **Unpowered I/O driven from outside.** A UART or ESC telemetry line driven while the MCU is unpowered can
  phantom-power it. Add series resistors or design the state out ([../engineering/operating-states.md](../engineering/operating-states.md)).
- **ADC inputs beyond the rails.** A sense input from another board (ESC current, battery) can exceed VDD or go
  negative. Write down the highest voltage the other board can put there, in a fault too. Give the line a
  series resistor, a capacitor at the ADC pin (the RC sets the bandwidth) and a clamp, and check the pin's absolute
  maximum against the worst external voltage. A sense line straight from a connector to the ADC is a Major finding.

## Calculations

| What | How |
|---|---|
| Crystal load | `crystal_load` with the stray estimate stated |
| Clock budget | Crystal tolerance + temperature drift + ageing + load mismatch, against the interface's need (USB, UART) |
| ADC input | The divider range at the maximum input; the source impedance against the ADC's sampling time; the clamp current at the worst fault |
| Flash speed | QSPI clock against the flash and the trace length; series termination at the clock driver if the edge rate needs it |

## Layout

- Crystal, its load capacitors and the XOUT resistor in a `board.cell` on the MCU, on the MCU's layer, with
  `route_net(layers=(...one layer...), role='clock', priority=...)` and a `board.net_class(..., 'crystal', ...)` per net.
- Ground under the crystal, and no other signal between the crystal and the MCU.
- Flash beside its QSPI pins. The SCLK and SS nets are short.
- Vias in the exposed pad, at the reference design's count, held by `plane_path`: on many MCUs it is the only ground. They
  sit between the paste apertures of the footprint, not under them, or are ordered filled and capped (`paste-vias` row).
- Every supply capacitor in the cell. The core-regulator inductor and capacitors at their reference offsets.

## Checks

`crystal_load`, `decoupled`, needs with `within_mm`/`path_mm` on the MCU model, `pull` for straps, `scenarios` with
a port and its limits on the model for every pin a connector reaches, `signal_path` with `sink_within_mm` for each filtered ADC input
and `source_within_mm` for each source termination, modes for external drive while unpowered.
