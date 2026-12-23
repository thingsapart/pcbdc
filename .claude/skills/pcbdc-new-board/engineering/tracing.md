# Tracing: how to find the fault no check was written for

A check answers the question somebody asked. The faults that reach a finished board are in the questions nobody asked, and
they are found by following current and voltage, not by reading a list. Do this at stage 1 on the block diagram, at stage 4 on
the netlist, and as a reviewer on the copper.

## Forward: from each source

Take one source in one state (the pack reversed). List every part with a pad on its net: not the main path, all of them.
For each, ask what is on its other side, and go on until a part stops the current or limits it to a number you can write
down. A protection part protects only what is behind it. What branches off ahead of it is on its own.

    pack at -25.2 V: D_IN blocks -> VP is safe
                     R_VT 100k -> VBAT_SENSE -> U1.gpio47   not behind D_IN: 0.25 mA into the pin, -2.3 V without its clamp

## Backward: from each fragile pin

Take each pin with a low limit (ADC, core supply, gate, EN, sensor I/O) and ask what can raise or lower it: each part on its
net, then what drives the far side of that part, in every state, also with the chip itself unpowered. Stop at sources.

## In copper: from the pin that matters

A netlist says that pads are joined, not in what order. For a feedback or Kelvin pin, a crystal, a filter capacitor and a
hot loop, follow the track on the board: what does it meet first, whose current does it share, what runs beneath it?

## The counterexample rule

Before you write "protected", "safe" or "within limits", try to write one state, one tolerance or one order of plugging in
that makes it false. If you find one, it is a finding. If you do not, write down what you tried: that sentence is the claim's
evidence, and the next reviewer starts from it.

- "The TVS protects the input." From what, at which current, and which pins does it stand in front of? Its clamping voltage
  counts, not its stand-off.
- "The filter absorbs the spike." How long does the spike last against R x C? A slow surge passes any filter.
- "The pin is 5 V tolerant." Also when its supply is off?
- "The connector is keyed." And the wire soldered to it?

## Turn it into a row

What you found becomes a fact pcbdc can use, so that it is checked again on the next revision: a state in `scenarios`, a limit
on a port, a `no_path`, a `sense_tap`, a `keep_nets_out`. Only what no check can hold becomes a graded requirement.
