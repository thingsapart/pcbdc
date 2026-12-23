# Reviewed part models

Each model in `pcbdc.library` describes a specific part. It records pad functions, supporting evidence
and the requirements for nearby components. For example, a regulator may need a 4.7 µF input capacitor,
a 3.3 µH inductor or a pull-up of at least 255 Ω.

Each [datasheet need](circuit/datasheets.md) adds a `circuit:support:REF:NAME` requirement to every board
that uses the part. The model identifies the manufacturer, document, date, sections reviewed and public
link so the scope of the review is clear.

The models are in `python/pcbdc/library.py`. The tests in `tests/test_library.py` use
`tests/project/designs/library_fixture.py`.

## Fitting a part

```python
from pcbdc import library

mcu = board.add(library.part('RP2350B'), 'U1', At(20, 20), 'mcu')           # value, footprint, pads, model
mcu.pins(**{'64': n['3V3'], '63': n['LX'], ...})                            # the board binds the pads it uses
board.sourcing('U1', manufacturer='Raspberry Pi', mpn='RP2350B')            # the evidence holds for this part
board.add(library.part('CL05A475MP5NRNC'), 'C_IN', At(22, 17), 'mcu').pins(**{'1': n['3V3'], '2': n['GND']})
```

| Call | Gives |
|---|---|
| `library.part(name, footprint=None, within=None, basis='')` | a `pcbdc.functions.Part` with the model; every pad untyped. `footprint` replaces the library's KiCad footprint name (needed where the library names none) |
| `library.device(name, within=None, basis='')` | the device model alone, for `board.device(ref, model)` |
| `library.parts()` | one row per part: name, maker, mpn, package, lcsc, what it is, footprint, needs in words, what the model states, review |
| `library.table()` | the same as the Markdown table below |

A datasheet may specify “close to the pin” without giving a distance. The library models therefore leave
`within_mm` unset. A board can supply its own limit and record the basis for it.

```python
library.part('RP2350B', within={'vreg.cin': 2.0, 'vreg.cout': 1.6}, basis='our reference layout')
```

Each named need then also becomes the layout requirement `circuit:support:U1:vreg.cin@64`, and its source ends in
"2 mm: our reference layout". Without a distance, a "100 nF close to the pin" need (`own=False`) is met by any
100 nF on the rail.

What the fixture shows: everything passes except the RP2350B's `vreg.cin` and `vreg.cout`, which stay
unverified: the datasheet bounds the capacitors' ESR (and ESL), and the Samsung catalogue states neither. A
maker figure or a measurement in the capacitor's model and evidence turns them into a verdict.

## The parts

<!-- library.table() -->
| Part | Maker | Is | Needs | States | Review |
|---|---|---|---|---|---|
| RP2350B | Raspberry Pi | microcontroller, internal core regulator, external flash | vreg.cin (must), vreg.cout (must), vreg.lx (must), vreg.cfilt (must), vreg.rfilt (must), dvdd.near (should), dvdd.far (should), usb_otp (should), adc_avdd (should), iovdd (should) | - | pads, electrical agent review¹ |
| RP2354B | Raspberry Pi | RP2350B with 2 MB flash in the package | vreg.cin (must), vreg.cout (must), vreg.lx (must), vreg.cfilt (must), vreg.rfilt (must), dvdd.near (should), dvdd.far (should), usb_otp (should), adc_avdd (should), iovdd (should) | - | pads, electrical agent review¹ |
| AP22653W6-7 | Diodes Incorporated | current-limited power switch, limit set by RLIM | cin (must), cout (should), rlim (should) | vin abs_max 6 V, en vih 1.5 V, en vil 400 mV, en leak_ua 2 uA, en abs_max 6 V, fault vol 180 mV at 1 mA, fault leak_ua 1 uA, fault abs_max 6 V, ilim abs_max 6 V, out abs_max 6 V, vin to out 135 mohm while en is high | pads, electrical agent review¹ |
| FUSB303BTMX | onsemi | USB Type-C port controller, I2C or pin mode | sda.pull (must), scl.pull (must) | - | pads, electrical agent review¹ |
| CL05B104KO5NNNC | Samsung Electro-Mechanics | 100 nF X7R 16 V 0402 | - | v_rated 16 V, tol 0.1 | electrical agent review¹ |
| CL05A105KA5NQNC | Samsung Electro-Mechanics | 1 uF X5R 25 V 0402 | - | v_rated 25 V, tol 0.1 | electrical agent review¹ |
| CL05A475MP5NRNC | Samsung Electro-Mechanics | 4.7 uF X5R 10 V 0402 | - | v_rated 10 V, tol 0.2 | electrical agent review¹ |
| CL21A226MAQNNNE | Samsung Electro-Mechanics | 22 uF X5R 25 V 0805 | - | v_rated 25 V, tol 0.2 | electrical agent review¹ |
| APS201610M3R3F | Coilank | 3.3 uH power inductor 2016, molded, no polarity mark stated | - | ohms 250 mohm, i_max 3.2 A, henries 3.3 uH | electrical agent review¹ |
| AOTA-B201610S3R3-101-T | Abracon | 3.3 uH shielded power inductor 2016, polarity dot | - | ohms 140 mohm, i_max 2.4 A, henries 3.3 uH | electrical agent review¹ |

¹ Agent review: checked by AI agent 2026-12-01 against the datasheet section by section; not signed off by a
person. The preceding labels identify the claims checked. `library.table()` includes the full review text.

Notes on what the models do not say:

- RP2350B/RP2354B: QFN-80 only (the QFN-60 RP2350A/RP2354A are not here). `vreg.rfilt` assumes VREG_VIN and
  VREG_AVDD share one 3.3 V supply (figure 22); a board that feeds them separately (figure 23) needs a model of its
  own. With VREG_FB on ground (figure 24, external core supply) the regulator and DVDD needs do not apply. The
  inductor's shield and polarity mark, and the regulator's copper rules, are not needs: state them as board
  requirements ([circuit/datasheets.md](circuit/datasheets.md), section 6).
- AP22653W6-7: the current limit itself depends on RLIM and the load; that is the board's check
  (`limit_resistor`), not the part's. While enabled it conducts in reverse too (limited to 0.32 A typical, not cut
  off), so a `no_path` against back-feed needs `off=` or an enable that is low. Its 600 ohm output discharge while
  disabled is not in the model.
- FUSB303BTMX: the pull-up minimum is taken at the largest VDD the datasheet allows (5.5 V), so it holds on any
  rail; pcbdc names no footprint for its X2QFN-12 package.
- Capacitors: tolerance and rated voltage from the part number; no ESR, ESL or DC-bias derating.

## Adding a part

1. Cite the datasheet. Include maker, document title, revision or date of the copy read, a hash prefix and a
   public link, and the sections compared, in `Evidence(source=...)`. No datasheet, footprint or model file is
   copied into pcbdc.
2. Write the pads by role (`ic(dict(role=port(pads, character), ...))`) and the needs, one per sentence of the
   datasheet that asks for a part, at the document's own level (section 2 of
   [circuit/datasheets.md](circuit/datasheets.md)). Write no distance.
3. Reviewed means: `reviewed=` names who compared the model with the document and when, and `checked=` lists
   the claims compared (`pads`, `electrical`). An agent says it is an agent and that no person has signed off;
   anything not compared stays out of `checked` or goes in `open`, and the rows that rest on it stay unverified.
   Never raise a review state when moving a model here from a project.
4. Add an `Entry` to `ENTRIES` (value, a KiCad library footprint name or `None`, pads), and tests in
   `tests/test_library.py` that show each need by the mistake it catches (`flips`, the mutations of
   `pcbdc.circuit.testing`). Regenerate the table above from `library.table()`, abbreviating the shared review text as `agent review¹`.
