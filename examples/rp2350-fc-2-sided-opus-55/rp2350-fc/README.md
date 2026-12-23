# rp2350-fc: a 4-layer RP2350B flight controller

Made with the pcbdc skill (DIRECT mode: the agent made every decision; each one is recorded as an assumption in
the board source) from this request:

> 4-layer RP2350 flight controller: 2-6S LiPo input with 5 V and 3.3 V regulators and battery voltage sensing, an
> IMU, a barometer, 8 MB QSPI flash, four DShot motor outputs, a receiver UART and a GPS UART, USB-C, boot and
> reset buttons

36 x 36 mm, 30.5 mm M3 mounting pattern, 4 layers (F.Cu, In1.Cu GND plane, In2.Cu, B.Cu), parts on both sides.
It is routed and checked by KiCad, but it is **not ready to order**: see [Status](#status).

![Routed board: copper (red top, orange In2, blue bottom) and top silkscreen](rp2350_fc.png)

| 3D, top | 3D, isometric | 3D, bottom |
|---|---|---|
| ![3D top](rp2350_fc-3d-top.png) | ![3D isometric](rp2350_fc-3d-iso.png) | ![3D bottom](rp2350_fc-3d-bottom.png) |

KiCad 10's library has no 3D model for the HRO TYPE-C-31-M-12 USB-C socket or the QFN-80 package, so the renders
show only their pads.

## Blocks and parts

| Block | Parts (LCSC, JLC class) | Notes |
|---|---|---|
| Pack input | J2 JST-SH 8 (ESC: VBAT, GND, CURR, TLM, M1-M4); D_TVS SMF28CA bidirectional (C19077517, Pref) | 2-6S, 6.6-25.2 V; clamps a 45.4 V spike, survives a reversed 6S pack |
| Reverse pack | Q1 HL2309 P-FET 60 V (C28646263, Pref), D_Z BZT52C12 (C19077410, Pref), R_G 100k | Q1 off for a reversed pack; D_Z holds Vgs at -12 V above 12 V |
| 5 V | U5 LV2862X buck (C3200285, Ext), L1 22 uH, D3 DSK16 | 600 mA; 5.05 V from 56k/10k; feedback taken at C_5V through net tie NT1 |
| 3.3 V | U6 AP2112K-3.3 (C51118, Ext) from SYS | SYS = 5V or VBUS through B5819W diodes D_OR / D2: neither feeds the other |
| MCU | U1 RP2350B QFN-80 (C42415655, Ext), Y1 12 MHz (C9002, Basic) via R_XOUT 330R | Core regulator with L2 3.3 uH |
| Flash | U2 W25Q64JVSSIQ 8 MB (C179171, Ext), bottom side | QSPI |
| IMU | U3 LSM6DS3TR-C (C967633, Ext) | SPI; fixed at the centre of the mounting pattern; pack, switch and motor copper kept out from under it |
| Barometer | U4 LPS22HH (C2827824, Ext) | I2C with 4.7k pull-ups |
| Sensing | R_VT/R_VB 150k/10k + 100 nF (VBAT); R_CURR 1k + C_CURR 100 nF at the ADC pin (ESC current) | 25.2 V reads 1.58 V; tapped behind Q1 |
| UARTs | J3 receiver, J4 GPS (JST-SH 4: 5V, GND, TX, RX) | Unpowered on USB alone (graded Minor) |
| USB | J1 USB-C (C165948, Ext), U7 USBLC6-2SC6, 27R near U1, 5.1k CC | |
| Buttons | SW1 BOOT (QSPI_SS through 1k), SW2 RESET (RUN) | |

The board source compares three power architectures and gives the reason for each choice with datasheet
sections. What changed from a first draft, and why:

- The flash and the input protection (Q1, D_Z, R_G, D_TVS) sit on the bottom. With them on top no placement seed
  found a legal pose at 36 x 36 mm. This costs JLC double-sided assembly.
- The 27 ohm USB resistors are 4-5 mm from U1's USB pins, not at them. At the pins they would block the QSPI pads
  beside them. At 12 Mbit/s that distance is short.
- The 5 V feedback runs on its own net (5V_FB) and meets 5V only through the net tie NT1 at C_5V's pad. On a
  shared net the router fed J3, J4 and D_OR through the sense line, and the sense-tap check failed on every seed.

## Pin map (routed seed)

| Signal | GPIO | Pad | | Signal | GPIO | Pad |
|---|---|---|---|---|---|---|
| M1 | 2 | 79 | | IMU_MISO / CS / SCK / MOSI | 12 / 13 / 14 / 15 | 11-14 (SPI1) |
| M2 | 5 | 2 | | IMU_INT | 11 | 9 |
| M3 | 4 | 1 | | RX_TX / RX_RX | 18 / 19 | UART0 |
| M4 | 3 | 80 | | GPS_TX / GPS_RX | 6 / 9 | UART1 |
| TLM | 1 | 78 | | SDA / SCL | 20 / 21 | I2C0 |
| LED_STAT | 16 | 16 | | CURR / VBAT_SENSE | 40 / 47 | ADC0 / ADC7 |

## Files

- `pcbdc.toml`: the project.
- `boards/rp2350_fc.py`: the board. It holds the part models with their evidence, placement, pins, power tree,
  circuit intent, operating states, scenarios, critical nets and open items.
- `boards/mcu/rp2350b.py`: the RP2350B QFN-80 pin table (pad to GPIO and functions).
- `assets/footprints/FC.pretty/`: an M3 hole with an octagonal courtyard, and `NetTie_2_Vertical`, a net tie
  whose 0.2 mm gap is too narrow for a track to pass through.
- `rp2350_fc.kicad_pcb` and `rp2350_fc.kicad_pro`: the routed board (seed 2) and its project (design rules, net
  classes). The board is byte-identical to the file KiCad checked (SHA-256 `2fd1c8a1...49322bdb`). Its 3D models
  point at the run's model cache, which has been deleted.
- `rp2350_fc.png` (KiCad SVG plot), `rp2350_fc-3d-*.png`: renders made with KiCad 10.0.8's `kicad-cli`.

## Reproduce

From this directory, with KiCad 10 installed (here run through the bridge on a macOS worker):

```sh
pcbdc parts verify rp2350_fc                # part cards: 12 of 12 pass
pcbdc check rp2350_fc                       # 0 hard rows failing, 3 unverified
pcbdc place rp2350_fc --seeds 1 2 3 4       # every seed legal, every distance limit met, every cell member at its slot
pcbdc run rp2350_fc --seeds 1 2 3 4         # 0 opens on 4 of 4 seeds
```

The JLC parts index (`PCBDC_JLC_INDEX`, 663 167 parts) supplied the part classes and the part-card checks.

## Results (pcbdc 5896bf5 with uncommitted changes, KiCad 10.0.8)

- Routing: 0 opens on all four seeds (1.5-2.3 min each). Seed 2 was selected: 0 opens, 0 KiCad DRC errors, every
  critical-net limit except usb-dm met.
- KiCad DRC on seed 2: 0 errors. 28 warnings: 15 `lib_footprint_mismatch` (footprints carry project-local 3D model
  paths), 11 `silk_overlap` and 2 `silk_edge_clearance`.
- Independent check of a clean copy (`pcbdc handoff`): the board opens and passes KiCad away from the run.
- Critical nets on seed 2:

  | Net | Length | Vias | Limit | Verdict |
  |---|---|---|---|---|
  | SW (buck switch node) | 10.2 mm | 0 | F.Cu only | pass |
  | LX (core regulator) | 3.6 mm | 0 | | pass |
  | FB, CB | 3.2 mm, 1.5 mm | 2, 0 | | pass |
  | XIN / XOUT / XOUT_R | 5.4 / 6.7 / 3.3 mm | 0 | 8 mm, no vias | pass |
  | VBAT_SENSE, CURR_F | 24.6 mm, 30.2 mm | 2, 3 | | pass |
  | VBAT, VP | 13.8 mm, 29.8 mm | 3, 1 | 6 vias | pass |
  | usb-dp | 40.9 mm | 5 | 8 vias, 27R within 7 mm | pass |
  | usb-dm | 47.9 mm | 6 | as usb-dp | **fail** (Soft): 6 vias against 5, skew 4.6 mm, 33-36 mm uncoupled |

- Sense tap R_FBT.1 to C_5V.1: pass. Ground paths (EP vias between the paste apertures, 10 ground pads): pass.
- Circuit coverage: models 70/70, back-feed 4/4, source states 7/7, modes 2/2, clamps 1/1, ground pads 10/10,
  signal paths 3/3, exposed pins 14/19. One unchecked bypass is deliberate: the bidirectional TVS sits ahead of Q1.
- Where the functionally placed parts ended up: IMU U3 at the board centre (18.0, 18.0), the centre of the
  mounting pattern. USB-C J1 on the north edge, the ESC connector J2 on the south edge, J3 and J4 on the east
  edge, the barometer in the north-east away from the buck, the crystal at U1's XIN/XOUT pads.

## Status

Not ready to order. Zero opens and passing checks mean only that what was checked holds.

- **Blocking (Hard, unverified):**
  - LED orientation of D_PWR/D_STAT: the LED evidence is not reviewed.
  - `circuit:scenarios`: the LV2862 datasheet states no SW or FB leakage, and the AP2112 states no body-diode Vf
    and no EN reference supply. These are the only gaps in the connector-fault analysis.
  - `review:person`: no person has reviewed the agent-checked part models.
- **Major (open):**
  - ESC pinout: the J2 order must match the ESC cable, or the pack can land on a signal pin.
  - Firmware must use this pin map.
- **Moderate:**
  - Known fault: with no pack, a peripheral that drives J3/J4 pin 1 back-feeds about 4 V to the ESC pin through L1
    and U5. No part is overstressed.
  - Load budget (planning values).
  - Foam over the barometer.
  - IMU axis mapping.
  - 12 MHz drive level, to be measured with R_XOUT.
  - L1, D2, D_OR and D3 have catalogue-only data.
- **Minor:**
  - Receiver and GPS are unpowered on USB alone.
  - No silkscreen pin labels.
  - The USB pair is not length-matched (12 Mbit/s).
- Before ordering:
  - A person reviews the models and the open items above.
  - Check the fit with the ESC and the frame.
  - Run `pcbdc circuit rp2350_fc --bringup DIR` for the first power-on sheet.
  - Export with `pcbdc export` (quote-only until the gates pass).

## Model / Cost (Opus 5.5)

  Estimated cost:         $18.10
  Mods' model calls:      $0.1347 of the total
  Total duration (API):   36m 51s
  Total duration (wall):  1h 27m 11s
  Total code changes:     922 lines added, 0 lines removed
  Usage by model:
  claude-haiku-5-5:       422.0k input, 22.7k output, 619.2k cache read, 456.9k cache write ($0.3371)
  claude-opus-5-5:        5.3k input, 213.7k output, 44.9m cache read, 561.4k cache write ($17.76)
  Prompt cache (main):    227 requests · 99% of input tokens from cache · no misses · 1 expected rebuild (compaction or tool-result clearing) · warm (1h TTL, last activity 25m 48s
                          ago)