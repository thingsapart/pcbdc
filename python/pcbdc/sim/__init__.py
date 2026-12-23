# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Simulation: declared expectations checked by an outside simulator, the way the board check uses KiCad.

What it is. A board declares analyses on top of an operating mode (pcbdc.circuit.analyses): a transient with
stimuli (a switch closing, a pin stepping, a rail ramping) and an AC sweep from a source on a net, each with
expectations (stays below, reaches within a time, settles, a gain or corner frequency, an impedance). This group
writes them as SPICE decks, runs ngspice in a child process, measures every expectation in every corner and gives
each the usual row: pass, fail, or unverified with the reason. What it is not: a guarantee. A simulation is as good
as its models, so a model nobody reviewed against the datasheet never lets a row pass, and a part whose behaviour
is unknown (a processor pin no mode drives) leaves the row unverified.

The levels:
  1. SPICE on the netlist, before layout (spice.py)
  2. trace impedance from the cross-section of the declared stackup: no simulator, closed forms in
     pcbdc/transmission.py, decided by the impedance annotation at compile time and on the saved board
  3. SPICE with the parasitics of the saved board: the same analyses with the routed copper of each net as a small
     network of R, L, C and transmission lines between its pads (extract.py; `pcbdc sim BOARD --layout PATH`, or
     the run's opt-in layout_sim stage). Field solving in three dimensions is not part of pcbdc.

The rules that keep results trustworthy:
  - Outside checker. pcbdc writes the input, runs the simulator as a separate process with a time limit, and reads
    its output. Compiling, `pcbdc check`, the placer and the router never start it; they read the stored verdict
    for the current content, or report the row unverified with what to run.
  - Models with evidence. Resistors, capacitors, inductors and switches need no model. Diodes, MOSFETs and BJTs need
    a SPICE model (a part fact with its source, hash and review) or a declared ideal approximation, named in the
    row. An integrated circuit without a model takes the states the mode gives its pins.
  - Numerics checked. Every deck is run twice, the second time with a ten times finer step (AC: more points and a
    tighter tolerance); a measurement that moves by more than a quarter of its slack is unverified.
  - Corners from the board: rail tolerances, resistor tolerances, capacitor tolerance and derating.
  - Cached by content: deck text, model hashes, solver identity and settings.

Switching it on: nothing to install where KiCad is (its libngspice is found), else install ngspice, or point
PCBDC_NGSPICE at the ngspice program or libngspice. Then `pcbdc sim BOARD`.

    from pcbdc.circuit import ideal, pmos, with_model

    m = board.circuit.mode('on', reason='battery in').rail(n['VBAT'], 3.7, tol=0.1).rail(n['GND'], 0)
    t = board.circuit.transient('latch', mode=m, stop_s=0.2)
    t.pulse('SW1', at_s=0.01, for_s=0.05)                          # the button
    t.expect.reaches(n['VOUT'], 3.3, within_s=0.03, reason='load up while the button is held')
    t.expect.above(n['VOUT'], 3.3, after_s=0.1, reason='stays on after the button is released')
    board.device('Q1', with_model(pmos(g=1, s=2, d=3, vgs_th=(1, 2), vgs_on=4.5, rds_on=0.05),
                                  ideal('a switch here; only its threshold matters')))
    # $ pcbdc sim BOARD   ->  PASS circuit:sim:latch:reaches:VOUT  VOUT reaches 3.3 V within 30 ms at 5 corners: ...

Files: spice.py (deck writing, finding and running ngspice, measuring, verdicts, the cache), extract.py (the
copper of a saved board as a network, and the plan that puts it into a deck). User guide: docs/simulation.md.
"""

from pcbdc.sim import spice

__all__ = ['spice']
