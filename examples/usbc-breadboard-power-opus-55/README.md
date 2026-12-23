# usbc-breadboard-power: a USB-C breadboard supply

Made by an agent (Claude Opus 5.5) with the `pcbdc-new-board` skill, in DIRECT mode. The agent made every decision
and recorded each one as an assumption, a requirement or a risk in the board source. The request was:

> "Power my breadboard from a USB-C phone charger: 5 V and 3.3 V, an on/off switch and a little light so I know it's on"

The board is 36 × 24 mm, two layers, with parts on the top side. It is routed and checked by KiCad, but it is
**not ready to order**: see [Before ordering](#before-ordering).

![Routed board: F.Cu copper (red) and top silkscreen; the GND pour on B.Cu is not drawn](usbc_breadboard_power.png)

| 3D, top | 3D, isometric |
|---|---|
| ![3D top](usbc_breadboard_power-3d-top.png) | ![3D isometric](usbc_breadboard_power-3d-iso.png) |

KiCad 10's library has no 3D model for the HRO USB-C receptacle, so the renders show only its pads.

## Circuit

```
VBUS --+-- U2 AP22653 (current limit 0.38-0.49 A, soft start, reverse blocking) -- 5V --+-- J2 socket "5V GND"
       |     EN: SW1 to VBUS, R_EN 100k to GND                                          +-- C_5V 1u
       +-- C_BUS 1u, R_DAMP 1R + C_DAMP 4.7u (hot-plug damper)                          +-- U1 AP2114H-3.3 -- 3V3 --+-- J3 socket "3V3 GND"
CC1, CC2 -- 5.1k Rd each to GND (USB-C sink)                                                                       +-- R_LED 470R -- D1 red
```

- **It works from any USB source.** The loads are rated 0.2 A at 5 V and 0.15 A at 3.3 V. U2 limits the total to
  at most 0.49 A, which is below the 500 mA that every USB port supplies without negotiation, so the board never
  needs to read what the charger advertises. A short on an output is limited by the parts themselves (U2 or U1 fold
  back their current), not by a fuse.
- **3.3 V stays in regulation at USB's 4.75 V minimum.** U1 sees 4.68 V and the AP2114H needs at most 4.10 V. The
  Basic AMS1117 would need 4.70 V, so it was rejected, at the cost of one Extended part.
- **No back-feed while switched off.** With 5 V on J2 or 3.3 V on J3 from a bench supply, nothing reaches the
  receptacle, because U2 blocks when it is disabled. SW1 switches only U2's enable input, about 50 µA.
- **The light means "on and regulating".** The LED sits on the 3.3 V rail.

Every decision, with its datasheet page, is in the docstring and comments of `boards/usbc_breadboard_power.py`. That
includes the comparison of three architectures and the operating-states table.

## Independent review

Three reviewer agents (electrical, physical and manufacturing) were given the pack without the designer's reasoning.
Their findings changed the design:

| Finding | Severity | Change |
|---|---|---|
| Two 1×2 pin headers at the north corners: plugged into one rail pair, they join 5 V and 3.3 V | Critical | Outputs are labelled **female sockets** for male-male jumper wires. A socket cannot be pushed into a breadboard. |
| No silkscreen labels; J2 and J3 were identical | Major | Project footprints `Breadboard.pretty/Socket_1x02_*` print "5V GND" and "3V3 GND" |
| Hot-plug ringing on a live VBUS could exceed U2's 6.0 V maximum | Major (plausible) | R_DAMP 1 Ω + C_DAMP 4.7 µF damper; VBUS capacitance stays at 5.7 µF, under the 10 µF USB allows |
| No capacitor at U2's output | Moderate | C_5V 1 µF in U2's cell, beside pin 6 |
| Switch 4.8 mm in from the edge | Moderate | SW1 fixed at the south edge; its lever sticks out 0.55 mm |
| A bench supply and a charger both on, switch on | Moderate | Added to the risk `usb:backfeed-when-on` (reverse current limited to 0.32 A typical) |

Found by the checks during routing: the router joined each IC ground pad to the B.Cu pour with a 0.2 mm track, and
`plane_path` failed. Cell copper now lays a 0.6 mm strap with a via at U1, and a 0.35 mm strap at U2.

## Verification

| Check | Result |
|---|---|
| `pcbdc parts verify` | 16 of 16 part cards pass. Three price notes (J1, U1, SW1), each explained in the source. |
| `pcbdc check --require-covered backfeed exposed source_states bypasses clamps critical_nets signal_paths ground_pads` | 0 failing Hard rows. 2 unverified rows (below). Coverage: backfeed 2/2, source_states 4/4, ground_pads 2/2, exposed 2/3. |
| `python3 -m unittest test_board` | 12 tests pass. They check the recorded result, the design arithmetic, and 7 mutations (Rd on the wrong net, a wrong Rd value, the enable pull-down missing, R_LIM 22k or 100k, U2 without its enable, U1's input and output swapped, C_OUT too small). Each mutation fails the row that guards it. |
| `pcbdc place … --seeds 1 2 3 4` | Every seed is legal and every cell member is at its slot. Every distance limit is met. |
| `pcbdc run … --seeds 1 2 3 4` | 0 opens on all 4 seeds, and KiCad DRC has 0 errors. |
| `pcbdc handoff --verify` on a clean copy | The manifest matches, and the stored check is for exactly this board. DRC was run again: 0 errors, 0 opens, 11 warnings. |

The selected board is seed 1, which has the best route-quality score: 94 % of its power copper is at the preferred
width (0.5 mm for VBUS and 5V, 0.4 mm for 3V3). Its critical nets, measured on the saved copper:

| Net | Length | Vias | Limit |
|---|---|---|---|
| VBUS | 32.1 mm | 0 | F.Cu, no vias |
| 5V | 31.6 mm | 0 | ≤ 2 vias |
| ILIM | 1.8 mm | 0 | ≤ 6 mm, no vias |
| CC1 / CC2 | 2.5 / 2.5 mm | 0 | ≤ 8 mm |

The ground pads also pass `plane_path`: U1.1 reaches the pour through 2 vias on 0.6 mm copper, and U2.2 through 1 via.

The 11 DRC warnings:
- 4 are silkscreen clipped at the board edge, by J1 and SW1.
- 7 say that the embedded footprints differ from the library copies. Two of these are the project's own sockets.

The board file has SHA-256 `eafa21ef10342af6…`. It was made with pcbdc 5896bf5 (plus uncommitted changes) and
KiCad 10.0.8 on macOS arm64.

## Before ordering

Zero opens and passing checks mean that what was checked holds. They do not mean the board is production-ready.

| Id | Severity | Who closes it |
|---|---|---|
| `review:person` (Hard) | Major | A person reviews the agent-checked models (AP2114H, AP22653) and the board. |
| `circuit:diode-orientation:D1` | Minor | A person compares the LED's cathode mark with the footprint (KiCad: pad 1 is the cathode). In JLC's CPL, pin 1 of C2286 is the anode. A rotation chosen to match pad numbers would put the LED in backwards; 0° is correct, as measured on another board. Check JLC's placement preview. |
| `circuit:scenarios` | Minor | The AP2114 datasheet gives no VOUT limit for a bench 3.6 V on J3 while U1 is unpowered. |
| `usb:backfeed-when-on` (risk) | Moderate | Turn the switch off before feeding the breadboard from another supply. |
| `esd:receptacle` | Minor | No TVS. On first power-on with an A-to-C cable, measure the hot-plug peak at U2.IN (it must stay below 6.0 V). |
| `load:3v3-overload`, `label:outputs`, `fit:breadboard` | Minor | Keep the 3V3 load at 0.15 A or less. The ON side of the switch is unmarked; the LED shows the state. Use jumper wires. |

Also run `pcbdc parts orient` on the routed board and write the first-power-on sheet with
`pcbdc circuit usbc_breadboard_power --bringup DIR`.

## Parts

| Ref | Part | LCSC | Class |
|---|---|---|---|
| J1 | HRO TYPE-C-31-M-12 | C165948 | Extended |
| U2 | Diodes AP22653W6-7 | C2158037 | Extended |
| U1 | Diodes AP2114H-3.3TRG1 | C150716 | Extended |
| SW1 | C&K PCM12SMTR | C221841 | Extended |
| C_BUS, C_5V / C_DAMP / C_IN, C_OUT | Samsung 1 µF 0603 / 4.7 µF 0805 / 10 µF 0805 | C15849 / C1779 / C15850 | Basic |
| R_CC1, R_CC2 / R_LIM / R_EN / R_LED / R_DAMP | UNI-ROYAL 0603 5.1k / 56k / 100k / 470R / 1R | C23186 / C23206 / C25803 / C23179 / C22936 | Basic |
| D1 | KENTO KT-0603R red | C2286 | Basic |
| J2, J3 | 1×02 2.54 mm female socket | hand-soldered, not in the BOM or CPL | — |

The board uses 4 Extended part types, and JLC adds a loading fee for each one.

## Files and how to reproduce

```
boards/usbc_breadboard_power.py         board source: models, placement, cells, purchasing, power, intent, states, risks
assets/footprints/Breadboard.pretty/    the labelled output sockets (pads and model as KiCad's PinSocket_1x02)
test_board.py                           verification (needs KiCad's footprint libraries, as pcbdc check does)
pcbdc.toml                              project; KiCad's own libraries are the other footprint source
usbc_breadboard_power.kicad_pcb/.pro    the routed board (seed 1), as KiCad checked it, with its project file
*.png                                   the pictures above (kicad-cli 10.0.8)
```

Run these from this directory:

```sh
PCBDC_JLC_INDEX=<parts index> pcbdc parts verify usbc_breadboard_power
pcbdc check usbc_breadboard_power && python3 -m unittest test_board
pcbdc run usbc_breadboard_power --seeds 1 2 3 4      # writes runs/ (disposable)
```

The source cites datasheets as `data/<LCSC>.pdf`. They are not included here: download them from LCSC or Diodes
Incorporated (AP2114 Rev 2.2; AP22653 DS41186 Rev 4-2).
