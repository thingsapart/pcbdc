# Sensors and IMUs

Read when the board measures something physical: motion, pressure, temperature, light, sound, field or current.

A sensor measures where it sits. Answer the questions in [../engineering/physical-design.md](../engineering/physical-design.md)
section 1 for each sensor before the floorplan, and fix the answers as constraints.

## IMU (gyroscope, accelerometer)

- **Position.** On the centre of rotation of the vehicle. For a flight controller, that is the centre of the
  mounting pattern, given the frame mounts the board centrally. State that assumption. Work out the error of any
  offset (centripetal `omega^2 r`, tangential `alpha r`) at the maximum rotation rate of the spec.
- **Orientation.** Axes aligned with the board. Record the rotation in the spec, so firmware knows the mapping.
- **Mechanics.** On a rigid area, away from mounting holes (screw stress), connectors (cable forces) and board
  edges. No part on the opposite side directly under it that makes the board flex locally.
- **Noise.** Away from the switching regulator and its inductor. Its own supply decoupled at the pins; often a
  separate LDO or RC filter for best gyro noise.
- **Interface.** SPI preferred for fast sampling; its interrupt line to an interrupt-capable pin.

## Barometer

Away from airflow (props, fans), sunlight and hot parts. Its port faces open air or a foam-covered opening; note
the foam in the spec. Not under a connector where a cable presses on it.

## Magnetometer

Fields from currents fall off with distance: `B = mu0 I / (2 pi r)`, about 20 uT at 10 mm from 1 A, comparable to
the earth's field (25-65 uT). Keep it far from high-current copper, inductors and motors, or leave it off the board.

## Temperature sensors

Decide whether it measures ambient air or the board. For ambient: far from hot parts, with a slot or copper cut
that isolates it thermally, and a small thermal mass. For a part's temperature: bonded to that part's copper.

## Current sensing

- The shunt sits in the path the current actually takes, with nothing joining it in parallel.
- Kelvin connections: the sense tracks leave from the inner edges of the shunt pads as a pair, routed together to
  the amplifier.
- An external current-sense signal (an ESC's CURR pin) can exceed the ADC range or go negative in a fault. Give
  it a series resistor, an RC filter and a clamp, and check the pin's absolute maximum
  ([mcu-and-clocks.md](mcu-and-clocks.md)).

## Microphones and light sensors

Over their opening, on the correct side (top-port or bottom-port), with the hole in the board where needed. Not
shadowed by tall parts.

## Checks

Fixed `At` or small regions for the sensors, with the reason and the computed error; `board.exclude` for keep-outs;
`board.keep_nets_out(ref, nets)` for the battery, switch and motor nets under an IMU or a magnetometer; `sense_tap` for Kelvin
pins; `scenarios` for external sense inputs; requirements for what no check holds (orientation in firmware,
foam, frame centring), each with its severity.
