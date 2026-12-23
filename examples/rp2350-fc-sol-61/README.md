# RP2350 flight-controller example

**Routed engineering example; not released for manufacture or flight.** Built with the pcbdc skill and bridge.

Request: “4-layer RP2350 flight controller: 2-6S LiPo input with 5 V and 3.3 V regulators and battery voltage sensing, an IMU, a barometer, 8 MB QSPI flash, four DShot motor outputs, a receiver UART and a GPS UART, USB-C, boot and reset buttons”.

![Top copper and silkscreen](rp2350_fc.png)

| 3D top | 3D isometric |
|---|---|
| ![Top](rp2350_fc-3d-top.png) | ![Isometric](rp2350_fc-3d-iso.png) |

46 × 46 mm, 30.5 mm M3 mounting pattern, top-side assembly. Four layers: F.Cu, In1.Cu ground plane, In2.Cu, B.Cu. Minimum track/clearance 0.10 mm, vias 0.45/0.20 mm. **Order filled and capped vias for the MCU exposed pad.** Dimensions, load limits and placement are agent assumptions.

| Function | Parts / behavior |
|---|---|
| Processor / memory | RP2350B QFN-80; W25Q64JVSSIQ, 64 Mbit = 8 MB QSPI |
| Motion / pressure | LSM6DS3TR-C SPI IMU at mounting centre (23,23); LPS22HH I²C at (25,13), address 0x5C |
| Battery / regulators | 6.6–25.2 V operating input; protected by DMP6023LE PMOS and 12 V gate clamp; LV2862X buck to nominal 5.049 V; AP2112K to 3.3 V |
| Battery sensing | Protected VP rail → 180k/10k divider → ADC, 100 nF filter; nominal gain 19 |
| USB | USB-C device, separate 5.1k CC pulls, USBLC6-2SC6 returning to isolated SYS, local bypass, 27 Ω series resistors |
| Clock / controls | Reference ABM8-272-T3 12 MHz crystal, 15 pF loads, 1k XOUT resistor; BOOT and RESET buttons |
| Outputs / serial | Four logic-level PIO motor outputs for firmware DShot; receiver UART0 and GPS UART1 |

Power path: battery → reverse PMOS → VP → buck → peripheral 5V → D_OR → SYS → 3.3 V LDO. USB VBUS → D2 → SYS. USB-only setup leaves peripheral 5V and the battery isolated. U7 returns to SYS to avoid steering data-line current into host VBUS. A 4.7k/4.7k divider senses VBUS; its 4.7k ground leg also addresses RP2350 A2 E9 leakage. Firmware must disable the USB pull-up without VBUS; use USB-only power for BOOTSEL until qualified.

Budgets: receiver and GPS ≤100 mA each; internal 3.3 V ≤150 mA; 50 °C ambient. Buck load ≈350 mA versus 600 mA rating. Conservative LDO loss at SYS=5.4 V is 0.315 W, predicting 58 °C rise with 184 °C/W; measure actual temperatures. SYS=5.4 V is this conservative thermal bound, not a qualified operating allowance for every SYS-connected device. Battery sense is 1.326 V at 25.2 V, approximately 2.435 V at the nominal 45.4 V TVS clamp with resistor tolerance. Filter time constant is 0.947 ms. This board does not charge or protect individual LiPo cells.

J2 is a **custom cable pinout**: 1 VBAT, 2 GND, 3 NC, 4 NC, 5–8 M1–M4. J3 receiver / J4 GPS: 1 peripheral 5V, 2 GND, 3 controller TX, 4 controller RX; logic is 3.3 V. Confirm every mating cable. Firmware implements DShot, failsafes, sensor axes and USB power budgeting. Mount the IMU at the vehicle's centre of rotation; a 1 mm offset at 1000 °/s adds 0.031 g acceleration. Cover the barometer with suitable open-cell foam.

## Verification

Retained seed 2 from a four-seed campaign (opens 1/0/1/0). Its exact published PCB was independently rechecked by `pcbdc.check.check_kicad`, then checked from a clean handoff copy:

- **0 unconnected items, 0 DRC errors; 28 warnings** (19 lib_footprint_mismatch, 2 silk_edge_clearance, 7 silk_overlap).
- All hard measured critical-net, USB path, ground-access and ampacity checks pass.
- 12 source / mutation / exact catalogue-identity tests pass; all 13 part cards pass. The supplied parts index works (663,167 catalogue entries; snapshot, not reserved stock).
- SHA-256: `7b800b99d26d19ee71c581a7da82e8877c9a4b62562d1d61a505c71bb0157f59`.
- Images are 1600×1600 (layout) and 1568×1176 (3D). Stock KiCad has no J1 or U1 3D models, so those bodies are absent; all retained model links use installed libraries.

| Measured copper | Length | Vias |
|---|---:|---:|
| Buck SW | 9.58 mm | 0 |
| Core LX | 2.96 mm | 0 |
| Feedback | 2.67 mm | 0 |
| XIN | 5.42 mm | 0 |
| XOUT | 2.21 mm | 0 |
| XOUT_R | 6.62 mm | 0 |
| USB D+ end to end | 47.76 mm | 0 |
| USB D− end to end | 47.64 mm | 0 |

USB end-to-end skew is 0.11 mm. Both complete paths stay on F.Cu. The exact retained firmware assignment follows; rerouting may swap pins.

| Signal | GPIO | Pad |
|---|---:|---:|
| M2 | 2 | 79 |
| M4 | 3 | 80 |
| M3 | 4 | 1 |
| M1 | 5 | 2 |
| LED_STAT | 8 | 6 |
| IMU_INT | 9 | 7 |
| GPS_TX | 10 | 8 |
| GPS_RX | 11 | 9 |
| IMU_MISO | 12 | 11 |
| IMU_CS | 13 | 12 |
| IMU_SCK | 14 | 13 |
| IMU_MOSI | 15 | 14 |
| RX_TX | 18 | 18 |
| RX_RX | 19 | 19 |
| SDA | 20 | 20 |
| SCL | 21 | 21 |
| VBUS_SENSE | 22 | 22 |
| VBAT_SENSE | 40 | 49 |

## Remaining gates

**39 Hard requirements remain unverified or unsupported.** There are no failing Hard measured-copper rows; these remaining gates still block release.

- **Major, unverified:** device evidence/pinouts and passive ratings need review, including MLCC bias, core-capacitor ESR/ESL, TVS pulse behavior and startup. Exact component land patterns / assembly orientation need confirmation. A hardware reviewer closes these.
- **Major, unverified:** qualify external UART/ESC drive while unpowered, USB attach/suspend current, VBUS transients and firmware/BOOTSEL behavior. Confirm the custom ESC cable, exposed-pad thermal implementation and circuit scenario coverage. Bench and integration testing close these.
- **Moderate:** the soft USB coupling target still fails (uncoupled lengths 44.11/38.69 mm against 30 mm). USB Full Speed, return paths and EMC require qualification. Feedback's supply sense should join the output capacitor quietly; power necks / signal detours remain reported. Validate barometer temperature/airflow response and the LDO thermal budget.
- **Minor:** connector voltage/pin labels and BOOT/RESET legends still need adding to the silkscreen. DRC library/silkscreen warnings remain.

Independent electrical, physical and manufacturing reviews identified the crystal, USB steering, VBUS leakage and USB via issues; those were corrected and rechecked. These reviews do not replace hardware qualification. Start with a current-limited supply and no propellers.

## Files and reproduction

`boards/rp2350_fc.py` is the board source and checks; `boards/mcu/rp2350b.py` is the pin-function table. `pcbdc.toml`, `assets/` and `fp-lib-table` are inputs. Keep `rp2350_fc.kicad_pro` beside the PCB to retain its fabrication rules. `verify.py` tests the source and deliberately breaks protection/divider wiring to verify the checks. Generated runs, reports and caches were removed after recording these results.

From the repository root:

```sh
export PYTHONPATH="$PWD/python"
export PCBDC_JLC_INDEX="$PWD/../../.cache/jlc"
python3 examples/rp2350-fc-sol-61/verify.py --saved
python3 -m pcbdc --project examples/rp2350-fc-sol-61 parts verify rp2350_fc
python3 -m pcbdc --project examples/rp2350-fc-sol-61 check rp2350_fc
python3 -m pcbdc --project examples/rp2350-fc-sol-61 place rp2350_fc --seeds 1 2 3 4
python3 -m pcbdc --project examples/rp2350-fc-sol-61 run rp2350_fc --seeds 1 2 3 4
```

Use `pcbdc bridge submit --exclusive --wait -- pcbdc run ...` with the example selected as the worker project to repeat routing through the bridge. `pcbdc check` intentionally reports missing evidence as unverified. `verify.py --saved` independently reruns KiCad DRC without needing the removed run caches.

References: [RP2350 hardware design](https://datasheets.raspberrypi.com/rp2350/hardware-design-with-rp2350.pdf), [LV2862](https://www.ti.com/lit/ds/symlink/lv2862.pdf), [DMP6023LE](https://www.diodes.com/datasheet/download/DMP6023LE.pdf). Other part evidence is cited in the source. The reference crystal's price premium is intentional to match the published oscillator network; inherited model review assertions were cleared.
