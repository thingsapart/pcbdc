# Third-party notices

pcbdc's software licence is in [LICENSE](LICENSE). Third-party library assets retain the terms below;
they are not relicensed under the software licence.

## KiCad library contributors

The example KiCad boards contain footprints from the KiCad community's standard footprint libraries.
The example images also show models from KiCad's installed 3D libraries. No standalone STEP or VRML
model files are distributed in this repository; the boards and custom footprints contain model references.

- Footprint library: [kicad-footprints](https://gitlab.com/kicad/libraries/kicad-footprints).
- 3D model library: [kicad-packages3D](https://gitlab.com/kicad/libraries/kicad-packages3D).
- Attribution: KiCad library contributors (the KiCad community).
- Licence: [Creative Commons Attribution-ShareAlike 4.0 International](LICENSES/CC-BY-SA-4.0.txt),
  with the [KiCad Libraries design exception](LICENSES/KiCad-Libraries-LICENSE.md).
- Upstream explanation: [KiCad Libraries License](https://www.kicad.org/libraries/license/).

KiCad's exception permits designs and generated files using its library data without requiring those
designs to adopt the library licence. Redistributed library collections, including modified library
footprints, retain the library's licence and attribution requirements. KiCad library assets are provided
without warranty; see the accompanying licence texts.

## Modified breadboard socket footprints

These standalone library footprints are derived from KiCad's
[`Connector_PinSocket_2.54mm:PinSocket_1x02_P2.54mm_Vertical`](https://gitlab.com/kicad/libraries/kicad-footprints/-/blob/master/Connector_PinSocket_2.54mm.pretty/PinSocket_1x02_P2.54mm_Vertical.kicad_mod):

- [Socket_1x02_3V3_GND.kicad_mod](examples/usbc-breadboard-power-opus-55/assets/footprints/Breadboard.pretty/Socket_1x02_3V3_GND.kicad_mod).
- [Socket_1x02_5V_GND.kicad_mod](examples/usbc-breadboard-power-opus-55/assets/footprints/Breadboard.pretty/Socket_1x02_5V_GND.kicad_mod).

pcbdc's example changes rename the footprints, add output-voltage and ground labels to the silkscreen,
and extend their courtyards to cover those labels. The pads, body outline and model reference come from
the upstream KiCad footprint. These files and their modifications are distributed under CC-BY-SA 4.0
with the KiCad Libraries exception, as recorded in their [local licence notice](examples/usbc-breadboard-power-opus-55/assets/footprints/Breadboard.pretty/LICENSE.md).

When redistributing these footprints as library assets, retain this attribution, the modification notice
and the accompanying licence documents. No endorsement by KiCad or its contributors is implied.
