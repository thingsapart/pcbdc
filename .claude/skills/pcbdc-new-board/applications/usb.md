# USB and USB-C

Read when the board has a USB connector, as a power sink, a data device or both.

## Common failures

- **No CC resistors, or the wrong ones.** A Type-C source leaves VBUS off until it sees Rd = 5.1 kOhm on CC.
  Each CC pin needs its own Rd. One shared resistor fails with e-marked cables.
- **The board assumes more current than the source offers.** Rd alone only tells the board that a source is
  present. The source advertises Default USB (500 mA for USB 2.0, 900 mA for USB 3.x), 1.5 A or 3.0 A through its
  Rp, which the sink reads as the CC voltage: about 0.25-0.61 V for Default, 0.70-1.16 V for 1.5 A and
  1.31-2.04 V for 3.0 A at the sink. Either the board stays at or below 500 mA in total, limited by a part that does so,
  or it reads the advertisement and sheds load. Relying on a strong charger is a Major fault, not an assumption.
- **A fuse as the only short protection.** A PPTC trips at about twice its hold current, after seconds. A charger that
  limits at 1.5 A may never trip it. Use a current-limited power switch with soft start and reverse blocking
  (`example_board.py`), and set its highest limit below what the source must give.
- **Back-feed.** A sink must not drive VBUS. An external supply on the board's output, a battery or a second input
  can reach VBUS through a FET body diode or an LDO's reverse path ([../engineering/operating-states.md](../engineering/operating-states.md)).
- **Inrush.** Large capacitance on VBUS draws an inrush that makes some sources shut down or sag below the
  minimum. The USB 2.0 limit is 10 uF at attach unless the inrush is controlled.
- **ESD.** The connector is the board's most exposed point. The ESD array sits within a few millimetres of the
  receptacle, between the connector and everything else, with a short ground.
- **Data pair.** 90 ohm differential at High Speed. Full Speed (12 Mbit/s) tolerates more, but not stubs,
  big asymmetry or a broken reference under the pair.
- **Shield.** Tie the shell to ground directly or through an RC, as the system needs, and say which in the spec.

## Calculations

| What | How |
|---|---|
| VBUS at the load | Source minimum (4.75 V at the receptacle for USB 2.0; take 4.4 V for a weak port or long cable) minus every series drop |
| Current available | The advertised level, or 500 mA if not detected. A USB 2.0 device may take 100 mA before it is enumerated: `power_source(capacity_a={'before': 0.1, 'enumerated': 0.5})` with loads that name both modes |
| CC voltage window | Rp of each advertisement against the 5.1 kOhm Rd, with tolerances, against the ADC or comparator thresholds that read it |
| Inrush | C_total x dV/dt against the source's limit, or a load switch with soft-start |
| ESD clamp | Clamp voltage at the IEC 61000-4-2 pulse against the absolute maximum of the pins it protects |

## Layout

- CC1 and CC2 Rd beside the receptacle. VBUS pin pairs joined under the body (see the `pcbdc` skill's USB-C note).
- ESD array between the receptacle and the series resistors, with its ground via beside its ground pad.
- D+/D-: route as a `diff_pair`, with the same number of vias on both nets placed as a pair, over an unbroken plane.
  Series resistors sit at the processor's pins, side by side: a `signal_path` per line with `source_within_mm`
  ([../engineering/critical-nets.md](../engineering/critical-nets.md)).
- No stubs: a test pad on the pair sits on the line, not at the end of a branch.

## Evidence

The receptacle's datasheet (pin map, peg positions, mouth position), the ESD array's datasheet, and the Type-C
specification's Rd and Rp tables, cited in the contracts.

## Checks

`board.expect.pull` for each Rd; `clamp` and `clamp_rating` for the ESD array; `no_path` from every other source to
VBUS; `diff_pair` and, with a stackup, `impedance`; a `signal_path` per data line, as a pair, through its series resistor;
`limit_resistor` for the switch's current limit. A board that needs more than 500 mA and does not read the advertisement
has a known Major fault (`board.risk`).
