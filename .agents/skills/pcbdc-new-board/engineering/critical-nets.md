# Critical nets: classify before routing, measure after

The router connects pads. It knows nothing of hot loops, oscillators or reference planes unless the board tells
it. Before the first routing run, classify the nets whose copper decides whether the circuit works. Then give each
one the limits its parts require, and judge the routed copper against them.

## 1. Classes and what they need

| Class | Typical nets | What matters | Typical limits (take real ones from the datasheet) |
|---|---|---|---|
| Switch node | SW, LX, VREG_LX | Radiates and couples; its copper area is an antenna | Short, small area, no vias (or the minimum the datasheet layout uses), on the outer layer of the IC, nothing sensitive beside or under it |
| Converter hot loop | VIN-CIN-GND of a buck; switch, diode and COUT of a boost | Loop inductance causes ringing and spikes | `bypass(..., path_mm=, loop_nh=)` on the device model; CIN on the same layer as the IC, beside its pins |
| Boot / bootstrap | CB, BST | Part of the switching loop | `series(..., path_mm=)`; same layer, no vias |
| Feedback | FB, VSENSE | Picks up switching noise; sets the output | Short from the divider to the pin; divider beside the IC; sensed at the load or the output capacitor; away from SW and the inductor |
| Crystal | XIN, XOUT, XOUT_R | pF-level loads; noise pulls the frequency | Short, same layer as the MCU, no vias, a ground guard or plane under it, nothing fast beside it |
| Decoupling | each supply pin to its capacitor | Inductance of pin to capacitor to ground | `bypass(..., within_mm=, path_mm=)` per pin; vias to the plane beside the capacitor's ground pad |
| Differential pair | USB D+/D-, CAN, Ethernet | Impedance, coupling, skew, continuous reference | `diff_pair(gap_mm=, max_skew_mm=, max_uncoupled_mm=)`, `impedance`, the same number of vias on both nets, vias placed as a pair |
| Analog input | ADC inputs, current sense, battery sense | Noise into the measurement, the fault voltage it sees | RC filter beside the ADC pin, away from switching copper, input clamped to what the pin survives |
| High current | battery, motor, VBUS | Voltage drop, temperature rise, bottlenecks | `route_net(preferred_width_mm=)`, `ampacity`, `power_width`, the via current table; no narrow necks |
| Fast clock or bus | QSPI, SPI SCK at tens of MHz | Ringing, crosstalk | Short, series termination at the driver, continuous reference |
| Antenna feed | RF_OUT | The maker's geometry | The reference layout exactly, the maker's keep-out |

The limits come from the part's datasheet layout section, the maker's evaluation board and its reference design.
When the document gives no number, derive a project limit and label it as such: "project limit: half the EVM's
SW copper". Do not make universal rules: some converters need vias on SW, and some pairs need a layer change.

## 2. Express them in the source

Two kinds of declaration: the ones that steer the router, and a `net_class` per net, which the KiCad check
measures on the saved copper.

Steering and checks pcbdc already has:

```python
board.route_net(n['SW'], layers=('F.Cu',), width_mm=0.4, preferred_width_mm=0.6, role='power', priority=30)
board.route_net(n['XIN'], layers=('F.Cu',), role='clock', priority=40)
board.diff_pair(n['USB_DP'], n['USB_DM'], gap_mm=0.15, max_skew_mm=2.0, max_uncoupled_mm=3.0, reason=...)
# on the device model: datasheet needs with routed-copper limits (docs/circuit/datasheets.md section 5)
bypass('vin', to='gnd', farads=(4.7e-6, None), name='cin', within_mm=2.0, path_mm=3.0, loop_nh=2.0, source=...)
series('cb', 'sw', kind='capacitor', value=(0.1e-6, None), name='cboot', path_mm=3.0, source=...)
```

`layers=` keeps a net on the listed layers, which rules out vias for a single-layer list. A higher `priority`
routes the net before the crowd arrives. Use them for every switch node and crystal net unless the datasheet
layout says otherwise.

The limits on the routed copper, one `net_class` per net; the reason cites the source of each number:

```python
board.net_class(n['SW'], 'switch_node', max_length_mm=6, max_area_mm2=6, max_vias=0, layers=('F.Cu',),
                away_from={n['FB']: 1.0}, reason='<regulator> layout section and EVM; area: project limit')
board.net_class(n['XIN'], 'crystal', max_length_mm=4, max_vias=0, layers=('F.Cu',),
                reason='<MCU> hardware design guide, crystal layout')
board.net_class(n['USB_DP'], 'diff_pair', pair=n['USB_DM'], max_vias=2, cls=Soft,
                reason='USB 2.0 FS, vias as a pair')
```

A class is Hard by default: a limit that fails blocks release, like any Hard requirement. Make a project limit
(a judgement, not a datasheet number) Soft, so a miss is reported for review. Filled-zone copper is not measured:
a net or an `away_from` net with a pour is unverified unless a measured limit already fails.

### Ground pads: `plane_path`

```python
board.plane_path('U1.81', min_vias=9, min_width_mm=0.3, reason='exposed pad: only ground and heat path')
board.plane_path(['U5.2', 'D_SW.2'], min_vias=2, min_width_mm=0.5, reason='buck ground return, layout section')
```

It counts the vias that take a pad to a filled zone on another layer, and leaves out those behind thinner copper. The
number comes from the layout section or the reference design; for a converter, from its current per via.

The vias of an exposed pad sit between the footprint's paste apertures: under them they drain the solder (row `paste-vias`).

### Sense taps and quiet regions: `sense_tap`, `keep_nets_out`

```python
board.sense_tap('U1.65', 'C_VOUT.1', reason='core regulator feedback at its output capacitor, hardware design guide')
board.keep_nets_out('U3', [n['VBAT'], n['SW']], margin_mm=1, reason='no switched current under the gyroscope')
```

A net says that two pads are joined, not where. A feedback pin whose track meets the output at the inductor is
connected, passes every other check and regulates the wrong point.

### Signals through series parts: `signal_path`

A termination resistor, an RC filter or a coupling capacitor splits one signal into several nets, and a class on each
says nothing of the whole. Declare the path from driver to receiver:

```python
board.signal_path('usb-dp', 'U1.52', 'J1.A6', through=['R_DP'], source_within_mm=3, max_length_mm=30, max_vias=2,
                  reason='<MCU> hardware design guide: 27 ohm resistors close to the chip')
board.signal_path('usb-dm', 'U1.51', 'J1.A7', through=['R_DM'], source_within_mm=3, max_length_mm=30, max_vias=2,
                  pair='usb-dp', max_skew_mm=2, reason='as usb-dp, vias in pairs')
board.signal_path('curr', 'J4.3', 'U1.41', through=['R_CURR'], sink_within_mm=3, reason='RC filter at the ADC pin')
```

`source_within_mm` holds the first part at the driver and `sink_within_mm` the last one at the receiver; both also pull
the placement. The KiCad check measures length, vias and layers over all the nets together, and fails a track that ends
on nothing. Check which side of the processor the pads face, with its rotation, before giving the resistors a region:
a region on the far side makes the distance impossible.

## 3. Which nets must be classified

Every net that touches one of these:

- a switch, boot or feedback pin of a converter;
- a crystal or oscillator pin;
- a USB or other differential pin;
- an ADC input or sense pin;
- an antenna pin;
- a high-current path (battery, motor, VBUS, any branch above about 0.5 A).

Use the pad roles in the device models, not the net names, to find them. The `critical_nets` area of the circuit
coverage line (`pcbdc circuit BOARD`) counts the switch, feedback and crystal pads whose net has no class, and
`signal_paths` each series part in a pair or a classified signal that no path runs through, and `ground_pads` each IC
ground pad over a plane without a `plane_path`.

## 4. Judge the routed copper

For each seed considered, read the "Critical nets" table in `summary.md`: one row per class, one column per
seed, each cell the measured length and vias and the verdict. The check's requirement rows say which limit
failed (`length 12.00 mm > 6 mm`). Also:

```sh
pcbdc quality RUN --nets          # width, detours and vias of the power nets
python3 <skill dir>/net_report.py BOARD.kicad_pcb --board boards/BOARD.py   # any saved board, without KiCad
```

A seed with a failing critical net
is not selected, whatever its route-quality score. When every seed fails the same net, fix the floorplan: move the
inductor beside the SW pin, turn the converter, give the crystal a cell, reserve the layer. Do not change the
limit, unless the limit itself was wrong, and then record why.

Copper in a filled zone is not measured; such a net is reported unverified. Look at it in the per-layer renders.

## Gate

Every net in section 3 has a class with limits and a cited reason. The selected seed passes every limit, or each
failure is graded in [severity.md](severity.md) with its consequence.
