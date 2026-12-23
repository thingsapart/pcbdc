# Functional placement and physical design

Work out where parts must sit from what the finished product does, before the floorplan, and fix the answers as
constraints. The placer and router then work inside them. A part that matters for function is never moved just to
help routing, unless the consequence of the move has been put in numbers.

## 1. Questions to answer by part type

Answer each question that applies in the spec's Placement section, with a number where there is one.

| Part | Question | Typical answer becomes |
|---|---|---|
| IMU (gyro, accelerometer) | Where is the vehicle's centre of rotation? How far may the sensor sit from it? Is the area rigid, and away from vibration sources? | `At` on the centre (mounting pattern centre for a flight controller), axes aligned with the board, with a tolerance; a requirement on the error the offset causes |
| Barometer | Is it in airflow, prop wash, sunlight or near a hot part? Does the enclosure let it see static pressure? | A region away from regulators and edges facing the props; a foam-cover note |
| Magnetometer | What fields do nearby currents, inductors, motors and magnets make? | Keep-out distance from high-current copper and inductors; or no magnetometer on this board |
| Temperature sensor | Ambient air or PCB temperature? | Away from heat with a slot or copper cut, or bonded to the hot part on purpose |
| Light, humidity, gas sensor | Shadowed by tall parts? In the air it should measure? | Region at an edge or opening |
| Microphone | Where is the acoustic port and the enclosure hole? | `At` over the hole, with the port on the correct side |
| GPS or other antenna | What blocks its view of the sky or the far end? What noise sources sit nearby? | Edge position, the maker's keep-out as `board.exclude`, no pour or copper under it |
| Current shunt / sensor | Where does the measured current actually flow? Are the sense connections Kelvin? | The shunt in the real current path; sense tracks from the pad inner edges; critical-net limits |
| Crystal | Next to the oscillator pins, on the same side, away from switching copper? | `board.cell` on the MCU, critical-net limits |
| Regulators, power FETs, shunts | Where does the heat go? What is near it? | Copper area, distance from sensors and electrolytics, away from places people touch |
| Connectors | Which edge, which way does the plug face, how much room does the mating part and a hand need? | `At` with `allow_overhang` for the mouth only |
| Breadboard headers | Does the spacing match a real breadboard and do the rails line up with their polarity? | `At` from the breadboard's pitch; a fit requirement until checked on a real breadboard |
| Switches, buttons, LEDs | Can a person reach, read and see them from where the board is used? | Region at the reachable edge or face |
| Mounting holes | Do they match the standard pattern (for example 30.5 x 30.5 mm or 20 x 20 mm for flight controllers)? | Fixed `At`, with keep-outs for the screw head and washer |

## 2. Put the consequence in numbers

Work out what happens when a constraint is relaxed. For example, an IMU offset `r` from the centre of rotation
measures an extra centripetal acceleration of `omega^2 * r`, plus a tangential acceleration `alpha * r`.
At 1000 deg/s (17.5 rad/s) and r = 10 mm, the centripetal term is 3.0 m/s^2, about 0.31 g: enough to upset an
attitude estimator during fast turns. At r = 2 mm it is 0.06 g.

Write the limit and its basis into the spec. For example: "IMU within 2 mm of the mounting-pattern centre:
offset error below 0.1 g at 1000 deg/s".

## 3. Turn the answers into constraints

| Answer | Constraint |
|---|---|
| a fixed spot (centre, over a hole, at an edge) | `At(x, y, rotation)`, or a small `InRegion` whose size is the tolerance |
| next to a pin | `board.cell` on the owner, then `decouple`, `pin_proximity`, or `signal_path(source_within_mm=, sink_within_mm=)` for a part in a signal |
| parts that work as one (back-to-back FETs and their gate parts, a converter's loop) | one `board.cell`, so that no router has to join them across the board; a limit on the net between them |
| away from something | `board.exclude(...)` around it, a region that does not reach it, or a requirement with the distance |
| a maker's keep-out | `board.exclude(Exclusion(..., kind='copper'))` mirroring the footprint's zone |
| something no check holds | `board.requirement(id, Unknown, '[severity] ...')` with the number |

## 4. Relaxing a constraint

When routing fails because of a functional constraint:

1. Change something else first: region sizes of the other parts, connector positions, layer count, board size.
2. If the constraint must move, work out the consequence again (section 2) at the new position.
3. In PLAN mode, ask the user: give them the trade-off with its numbers. In DIRECT mode, accept only moves whose
   consequence stays within the spec's limit, and record the decision as an assumption.

A sensor that has drifted from its functional position is a Major finding, even when every check passes.

## 5. On the routed board

Look at the placement render and confirm each answer from section 1 holds. For each such part, write a line in the
report saying where it ended up: "IMU 0.4 mm from centre", "barometer 9 mm from the buck inductor".

Silkscreen: label every connector pin a user plugs into, each output voltage, polarity marks and the switch
positions. pcbdc adds pad-1 marks but no text labels yet. Record missing labels as a Minor requirement and add them
in KiCad on the exported board, or list them for the person who completes the board.
