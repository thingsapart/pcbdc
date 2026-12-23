# Circuit intent checks: reference

This reference lists the contracts, device models and report fields in `pcbdc.circuit`.
The [circuit guide](guide.md) shows how to use them in a board definition.
For implementation details, see the [internals](internals.md) and [extension guide](agents.md).

`tests/test_circuit_docs.py --update` builds the tables marked “generated” from the registries.
The same test checks them for changes.

Contents: 1 contracts, 2 device kinds and constructors, 3 evidence and claims, 4 netlist and graph, 5 modes,
6 systems, 7 control maps, 8 clearance, 9 what-if, 10 mutations and `flips`, 11 report, 12 CLI, 13 intent keys,
14 ids, 15 registries, 16 build options, 17 behaviours and conditions, 18 analyses and SPICE models, 19 datasheet
needs.

## 1. Contracts

Declared as `board.expect.NAME(...)` (in a component `c.expect.NAME`, in a system `system.expect.NAME`): the
parameters in positional order or by name, then `id=`, `cls=`, `reason=`; returns the row id. Parameter kinds: `ref`
a part (`REF` or `REF.MEMBER` of an array), `net` a net, `pin` `REF.ROLE` (rests on the pad map) or `REF.PAD` (no
claim), `value` a literal; `[...]` a sequence. A net marked "rail" becomes a rail of the board (supply or ground).

Generated:

<!-- generated: contracts -->
| Contract | Family | Parameters, in positional order | Default class | Row id |
|---|---|---|---|---|
| `test_access` | access | `net` net | hard | `circuit:test-access:<net>` |
| `no_path` | basic | `a` net, `b` net, `on=()` [ref], `off=()` [ref], `through=()` [ref], `avoid=()` [ref], `directed=True` value, `breakdown=False` value, `via_rails=False` value | hard | `circuit:no-path:<a+b>` |
| `not_fitted` | basic | `part` ref, `variants=()` [value] | hard | `circuit:not-fitted:<part>` |
| `part_evidence` | basic | `part` ref, `claims=['pads', 'electrical', 'mechanical']` [value] pads or electrical or mechanical | unknown | `circuit:part-evidence:<part>` |
| `path` | basic | `a` net, `b` net, `on=()` [ref], `off=()` [ref], `through=()` [ref], `avoid=()` [ref], `directed=True` value, `only=None` [ref], `max_ohm=None` value | hard | `circuit:path:<a+b>` |
| `pin_on` | basic | `pin` pin, `net=None` net | hard | `circuit:pin-on:<pin>` |
| `pin_pool` | basic | `pins` [pin], `nets` [net], `allow_unconnected=True` value | hard | `circuit:pin-pool:<pins>` |
| `population_pin_on` | basic | `pin` pin, `net=None` net, `variants` [value] | hard | `circuit:population-pin-on:<pin>` |
| `i2c_bus` | logic | `sda` net, `scl` net, `rail` net, supply rail, `volts` value, `min_ohm=1000.0` value, `max_ohm=10000.0` value | hard | `circuit:i2c-bus:<sda+scl>` |
| `levels` | logic | `net` net, `v_max` value, `ports=None` [pin] | hard | `circuit:levels:<net>` |
| `crystal_load` | passive | `device` ref, `return_net` net, ground rail, `stray` value, `tolerance=0.1` value | hard | `circuit:crystal-load:<device>` |
| `divider` | passive | `top` net, `tap` net, `bottom` net, `ratio` value, `tolerance=0.01` value | hard | `circuit:divider:<tap>` |
| `feedback_voltage` | passive | `device` ref, `output` net, `return_net` net, ground rail, `volts` value, `tolerance=0.02` value | hard | `circuit:feedback-voltage:<device>` |
| `pull` | passive | `pin` pin, `to` net, `min_ohm=None` value, `max_ohm=None` value | hard | `circuit:pull:<pin>` |
| `rc_time` | passive | `node` net, `charge` net, `return_net` net, ground rail, `min_s=None` value, `max_s=None` value | hard | `circuit:rc-time:<node>` |
| `series_element` | passive | `a` pin, `b` pin, `through` [ref], `min_ohm=None` value, `max_ohm=None` value, `avoid=()` [ref] | hard | `circuit:series-element:<through>` |
| `termination` | passive | `driver` pin, `receiver` pin, `through` [ref], `min_ohm` value, `max_ohm` value | hard | `circuit:termination:<through>` |
| `charge_limits` | power | `device` ref, `supply` net, `battery` net, `return_net` net, ground rail, `pack` value, `sensor=None` pin, `min_current_a=None` value, `input_limit_a=None` value, `input_max_v=None` value, `battery_min_v=None` value | hard | `circuit:charge-limits:<device>` |
| `decoupled` | power | `device` ref, `min_farads=None` value, `max_farads=None` value | hard | `circuit:decoupled:<device>` |
| `linear_supply_range` | power | `device` ref, `input` net, `output` net, `return_net` net, ground rail, `input_min_v` value, `input_max_v` value, `required_min_v` value, `required_max_v` value, `load_a=None` value, `distribution_drop_v=0.0` value | hard | `circuit:linear-supply-range:<device>` |
| `switching_supply_range` | power | `device` ref, `input` net, `output` net, `return_net` net, ground rail, `input_min_v` value, `input_max_v` value, `required_min_v` value, `required_max_v` value, `load_a=None` value | hard | `circuit:switching-supply-range:<device>` |
| `clamp` | protection | `device` ref, `lines` [net], `return_net` net, ground rail, `rail=None` net | hard | `circuit:clamp:<device>` |
| `clamp_rating` | protection | `device` ref, `line` net, `v_max` value, `protects=()` [pin] | hard | `circuit:clamp-rating:<device>` |
| `diode_orientation` | protection | `device` ref, `anode` net, `cathode` net | hard | `circuit:diode-orientation:<device>` |
| `flyback` | protection | `device` ref, `load` [pin], `supply` net, `switched` net | hard | `circuit:flyback:<device>` |
| `reverse_polarity` | protection | `device` ref, `input` net, `output` net, `return_net` net, ground rail, `avoid=()` [ref], `backfed=False` value, `guard=None` ref | hard | `circuit:reverse-polarity:<device>` |
| `bidirectional_isolation` | switching | `devices` [ref], `a` net, `b` net, `control` net, `common='source'` value source or drain, `avoid=()` [ref] | hard | `circuit:bidirectional-isolation:<devices>` |
| `high_side_switch` | switching | `device` ref, `control` net, `supply` net, supply rail, `output` net, `active_when='low'` value low or high | hard | `circuit:high-side-switch:<device>` |
| `ideal_diode` | switching | `device` ref, `input` net, `output` net, `control=None` net | hard | `circuit:ideal-diode:<device>` |
| `level_shifter` | switching | `device` ref, `low` net, `high` net, `low_rail` net, supply rail, `high_rail` net, supply rail | hard | `circuit:level-shifter:<device>` |
| `low_side_switch` | switching | `device` ref, `control` net, `return_net` net, ground rail, `active_when='high'` value high or low, `load` net | hard | `circuit:low-side-switch:<device>` |
| `open_drain_pulldown` | switching | `device` ref, `control` net, `return_net` net, ground rail, `active_when='high'` value high or low, `output` net | hard | `circuit:open-drain-pulldown:<device>` |
| `supply_or` | switching | `sources` [net], `devices` [ref], `output` net, `avoid=()` [ref] | hard | `circuit:supply-or:<output>` |
<!-- /generated -->

What each contract checks, in primitives (section 4). Every contract with a `device` first checks the model's kind
and stops there when it is wrong ("Q3 is modelled as nmos; the contract needs pmos").

| Contract | Passes when | Typical mutation it catches |
|---|---|---|
| `open_drain_pulldown` | n-channel or npn for `active_when='high'`, p-type for `'low'`; gate/base on `control`, drain on `output`, source on `return_net` (p-type: source on `output`); on: `conducts(output, return_net, only=device)`; off: `blocks(output, return_net, through=device)` | drain and source exchanged (body diode conducts with the FET off); gate on another net |
| `low_side_switch` | as `open_drain_pulldown`, with `load` (the low end of the load) in place of `output` | as above |
| `high_side_switch` | p-type for `'low'`, n-type for `'high'` (gate drive above the supply not checked); source on `supply`, drain on `output`; on: conducts, off: blocks; the reverse body-diode path is a note | drain and source exchanged; gate and drain exchanged |
| `bidirectional_isolation` | two FETs of one channel type, first on `a`; the `common` roles share a node that is neither `a` nor `b`; both gates on `control`; both on: conducts `a`-`b`; both off: blocks both ways on the whole graph (`avoid=` a declared bypass) | one FET reversed (both body diodes in series conduct); an unmodelled part touching both sides (unverified) |
| `reverse_polarity` | p-channel FET with drain on `input`, source on `output`, gate conducts to `return_net` through resistors and links only, `cut(input, output, device)` off, `blocks(output, input, through=device)`; or a series diode, anode on `input`. `backfed=True` (a charger holds `output` up): `guard` p-channel FET with source on `output`, drain on the protection FET's gate; `guard=` alone is checked the same way, and with a diode `device` it fails. Whether the guard's own drive is on with the input reversed and off with it correct is a mode matter (`m.expect.on` and `off` of both devices) | FET reversed; gate resistor removed; a second path around the FET; a backfed line without its gate guard |
| `diode_orientation` | anode on `anode`, cathode on `cathode` | anode and cathode exchanged |
| `clamp` | each line on an I/O role of the device (`ic` by port character, `diode` cathode, `array` its members), ground roles on `return_net`, supply roles on `rail` or on no net (`rail=None`) | line on the ground pad; supply pad on a net that should stay open |
| `pull` | `resistance(pin node, to)` exists through resistors only and lies within `min_ohm`..`max_ohm` | resistor removed; value out of range |
| `series_element` | `conducts(a, b, through=parts, only=parts)` in order, `blocks(a, b, avoid=parts)` (no second path), resistance within bounds | resistor removed or bypassed; wrong value |
| `divider` | `R(tap, bottom) / (R(top, tap) + R(tap, bottom))` equals `ratio` within the relative `tolerance` | one resistor of the wrong value or missing |
| `path` | `conducts(a, b)` with `on=` parts on, `off=` parts off, `through=` in order, `only=` nothing else, `avoid=`, within `max_ohm` | a part on the path removed |
| `no_path` | `blocks(a, b)` under the same selectors; `breakdown=True` also through a diode in reverse; `via_rails=True` also across other supply rails, never a ground (back-feed from `a` to `b` through the rails between; a ground the netlist does not know as one, from a ground port or a `PowerRail` reference, is crossed like a supply, which can only add paths). Unverified when only the body diode of a supply whose model does not state `body_diode` would complete a path; an `ic` conducts between its rails only as its `passes` say | a FET reversed (body-diode path) |
| `pin_on` | the role or pad is on `net`; `net=None`: on no net | a pad rewired |
| `not_fitted` | the part is unpopulated in the variant (or DNP); `variants=` only in those variants | a link fitted in the wrong assembly |
| `part_evidence` | the named claims are verified for the part fitted; the row states the whole review state and the rows it affects | another part fitted; evidence stripped |
| `ideal_diode` | a diode (anode on `input`) or a FET whose body diode points `input` to `output` (p: drain on input; n: source on input), gate on `control`: off, conducts input to output through the device alone, blocks back | FET reversed |
| `supply_or` | each source reaches `output` through its own device (n-th device of the n-th source) as `ideal_diode`; all off, no two sources conduct to each other on the whole graph | one OR-ing diode reversed |
| `level_shifter` | one n-channel FET: gate on `low_rail`, source on `low`, drain on `high`, a resistor pull-up from each line to its own rail; off, conducts `low` to `high` only through the FET, not back | source and drain exchanged; a pull-up removed |
| `flyback` | diode cathode on `supply`, anode on `switched`, one of the `load` pads on each net, conducts `switched` to `supply` through the diode alone | diode reversed; load pad elsewhere |
| `clamp_rating` | a pad of the `tvs` on `line`; its `v_r` at least `v_max`; its `v_clamp` at most `abs_max` of each port in `protects` | a part with a lower stand-off or a higher clamping voltage |
| `rc_time` | `R(node, charge)` times the capacitors between `node` and `return_net` within `min_s`..`max_s`, nominal values | capacitor or resistor value changed or removed |
| `feedback_voltage` | `regulator(feedback=, vref=)`: `vref * (1 + R(output, fb) / R(fb, return))` equals `volts` within `tolerance` | a feedback resistor of the wrong value; fb and output pads exchanged |
| `termination` | `series_element(driver, receiver, through)` within bounds, and nothing but the driver and the first resistor on the driver's net | the series resistor placed at the receiver end |
| `crystal_load` | a capacitor from each crystal pad to `return_net`; their series value plus `stray` equals `c_load` within `tolerance` | a load capacitor of the wrong value or on the other pad |
| `decoupled` | each supply port of the ic, regulator, linear or switching supply or charger has capacitors in range directly between its net and the net of a ground port of the same device | capacitor to another ground; too small |
| `levels` | for drivers and receivers on the net (or `ports`): VOH min at least VIH, VOL max at most VIL (open drain: low only); every port's `abs_max` at least `v_max` | a receiver with a higher VIH or a lower `abs_max` |
| `i2c_bus` | per line: `resistance(line, rail)` in range, no resistor path to another supply rail, no push-pull port, every port's `abs_max` at least `volts` | pull-up removed or to another rail |
| `test_access` | a contact of a fitted `connector` (a test point is `connector((1,))`) is on the net or on one joined through series parts | test pad removed |

`pin_pool` checks that a declared interchangeable pad pool carries each expected net exactly once. It permits unbound spare pads only when stated. Pools are independently authored from device capabilities: ADC/GPIO substitutions can be checked after routing swaps without freezing the whole assignment. Lost, duplicated or out-of-pool signals fail.

`population_pin_on` checks a required pin/net connection only in named population variants. A DNP part in a requested variant fails; unrequested variants explicitly skip. This covers optional memory without accepting a missing part in the assembly that needs it.

`linear_supply_range` checks a `linear_supply(...)` fixed LDO against independently stated VIN and delivered-voltage ranges, output-path drop and load. It compares regulation headroom, guaranteed dropout, current and operating dissipation bounds. Missing load or bounds remain unverified; typical dropout and absolute maximum power are not operating guarantees. An input below the lowest regulated output fails even without dropout data. Rewired input/output/ground, excessive loss or load and removed evidence are counterexamples. This DC envelope does not establish transient stability or shutdown/reverse isolation.

`linear_supply(..., en=, enable_on_v=, enable_off_v=)` states the guaranteed enable thresholds; they become the
`en` port's `vih` and `vil`. With them stated, `linear_supply_range` also checks an `en` pad tied to the input (its
minimum at least `enable_on_v`) or to the return (fails: never on); any other `en` net is a mode's matter
(`m.expect.enabled`). An `en` held by resistors (a divider, a pull-down with a wake path) is solved only with what
the pin draws: `enable_leak_ua=` (its largest EN input current, microamps, from the datasheet) or
`enable_pulldown_ohms=` (an internal pull-down), on `linear_supply` and `switching_supply` alike, with the device's
evidence. Without either the row is unverified and names those two arguments.

`switching_supply_range` checks a `switching_supply(...)` against independently stated VIN range, required output
window and load: pins on input, output and return; VIN against `input_min_v`, `input_max_v` and `uvlo_max_v`; the
regulated output, from the actual feedback divider with the reference tolerance `vref_tol` and the largest resistor
`tol` of the divider (a resistor without `tol` is unverified), or from a fixed `output_v` and `tolerance`, against
the required window and `output_min_v`..`output_max_v`; the topology (a buck fails above its input minimum and needs
`headroom_v`; a boost fails when its input can reach its output; a buck-boost can do both); the ideal duty against
`duty_max`, and the shortest on- and off-time at the highest `frequency_hz` against `on_time_min_s` and
`off_time_min_s`, where those are stated; the load against `current_max_a`; an `en` pad tied to the input or the
return. Missing bounds stay unverified; a failure outranks missing evidence. Its rows say that loop stability,
ripple, transient response and thermal behaviour are not inferred.

`charge_limits` checks a `charger(...)` against `pack=battery(...)`: pins on supply, battery and return; the charge
current programmed by the resistor from `prog` to the return, `prog_k / R` within `prog_tol` and the resistor's `tol`
(a register-programmed charger: its stated power-up `default_current_a`; without it the row is unverified), at most
the pack's `charge_current_max_a` and at least `min_current_a` when given; `regulation_v` at its highest
(`regulation_tol`) at most the pack's `charge_voltage_max_v`; when the pack states `temperature_c`, the `ts` pad on
a thermistor (a resistor whose ohms is a behaviour of `temperature_c`) or on the pin `sensor=` where the pack's own
thermistor comes in. A `ts` pad on a rail or held by fixed resistors only is reported as tied off and fails. The
pack's evidence must be reviewed with `electrical` checked. `input_limit_a=`, `input_max_v=` and `battery_min_v=`
state a current limit upstream of the charger (established by the board's own rows, such as a limiter's `resistance`
in a mode): the charge current is then also at most `input_max_v * input_limit_a / battery_min_v` (power, conversion
losses ignored), and that bound stands in for a register default the datasheet does not give. Where the thresholds
trip in temperature is a mode's `crossings` expectation; termination, precharge, timers and thermal regulation are not inferred.

A contract this PCBDC does not know (a declaration from a newer one) is an unverified row.

## 2. Device kinds and constructors

Generated: kinds, their roles and whether their pad map is a claim (symmetric two-terminal devices need none):

<!-- generated: kinds -->
| Kind | Roles (word in diagnostics) | Pads claim needed |
|---|---|---|
| `array` | named by each device | yes |
| `capacitor` | `a` (terminal a (+)), `b` (terminal b) | depends on the device |
| `charger` | named by each device | yes |
| `connector` | named by each device | yes |
| `crystal` | `a` (terminal a), `b` (terminal b) | no |
| `diode` | `a` (anode), `k` (cathode) | depends on the device |
| `encoder` | named by each device | yes |
| `ic` | named by each device | yes |
| `jumper` | `a` (terminal a), `b` (terminal b) | no |
| `land` | named by each device | no |
| `linear_supply` | named by each device | yes |
| `link` | `a` (terminal a), `b` (terminal b) | no |
| `nmos` | `g` (gate), `s` (source), `d` (drain) | yes |
| `npn` | `b` (base), `c` (collector), `e` (emitter) | yes |
| `pmos` | `g` (gate), `s` (source), `d` (drain) | yes |
| `pnp` | `b` (base), `c` (collector), `e` (emitter) | yes |
| `regulator` | named by each device | yes |
| `resistor` | `a` (terminal a), `b` (terminal b) | no |
| `shift_register` | named by each device | yes |
| `switch` | `a` (terminal a), `b` (terminal b) | no |
| `switching_supply` | named by each device | yes |
<!-- /generated -->

| Constructor | Kind | Properties (all optional unless shown) |
|---|---|---|
| `resistor(a='1', b='2')` | `resistor` | `ohms` (default: parsed from the part value), `tol`, `i_max` |
| `link(a='1', b='2')` | `link` | inductor, ferrite, fuse, 0R, net tie; `ohms` unknown unless stated, `tol`, `i_max`, `henries` (simulation) |
| `capacitor(a='1', b='2')` | `capacitor` | `farads` (default: parsed value), `v_rated`, `polarised` (`a` is +); for simulation corners `tol` and `derating` (share lost at the bias of use); parasitics `esr_ohms`, `esl_henries` or `srf_hz`, series elements in SPICE decks (ideal without them) |
| `switch(a='1', b='2', default='open')` | `switch` | one pole; several poles: `array` |
| `jumper(a='1', b='2', default='open', ohms=None)` | `jumper` | solder bridge, 0 ohm link, DIP position, header jumper; in one certain state: closed a 0 ohm (or `ohms`) `R`, open nothing; set per build option |
| `land(*pads)` | `land` | pads with nothing fitted: conducts nothing, needs no pads claim; `attach=` of an option fits a part there |
| `thermistor(a='1', b='2', r25=, beta=, beta_tol=0, table=None, tol=0, source=None)` | `resistor` | `ohms` is the behaviour `table(...)` (an R-T table, `{°C: ohms or (min, nominal, max)}`) or `beta(r25, beta, ...)` |
| `diode(a=, k=)` | `diode` | `style` (`schottky`, `led`, `zener`, `tvs`), `vf=(min, max)`, `v_r`, `i_f`, `vz`, `cj` (F, largest), `bidirectional` |
| `tvs(a=, k=)` | `diode` (style `tvs`) | `v_r` stand-off, `v_clamp`, `cj`, `bidirectional` |
| `mosfet(channel, g=, s=, d=)`, `nmos(...)`, `pmos(...)` | `nmos`, `pmos` | `vgs_th=(min, max)` magnitude, `vgs_on` (drive `rds_on` is stated at), `rds_on`, `vgs_max`, `vds_max`, `id_max`, `body_vf=(min, max)`, `ciss`, `coss` (F, largest), `qg=(coulombs, at volts)` |
| `bjt(polarity='npn', b=, c=, e=)` | `npn`, `pnp` | `vbe`, `hfe_min`, `vce_sat` |
| `crystal(a='1', b='2')` | `crystal` | `c_load` (F) |
| `connector(contacts, order=None)` | `connector` | one contact per pad, or `{contact: pad or pads}`; `order` along the mating axis; `contact_side`, `rated_a` |
| `ic(ports, passes=())` | `ic` | `ports={name: port(...)}`; `passes`: `dict(a=, b=, ohms=None)` always conducts, `dict(a=, b=, control=, active='high')` a switch the control port closes |
| `regulator(ports, feedback=, vref=None, passes=())` | `regulator` | as `ic`; `feedback` names the port held at `vref` |
| `linear_supply(vin=, out=, gnd=, en=None, output_v=, tolerance=)` | `linear_supply` | `dropout_max_v`, `current_max_a`, `dissipation_max_w`, `quiescent_max_a`, `input_max_v`, `enable_on_v`, `enable_off_v`, `enable_leak_ua`, `enable_pulldown_ohms`; `body_diode`: whether `out` conducts to `vin` when held up from outside |
| `switching_supply(topology=, vin=, gnd=, sw=, out=None, fb=None, en=None)` | `switching_supply` | `topology` `buck`, `boost` or `buck-boost`; adjustable `vref_v`, `vref_tol` (with `fb`) or fixed `output_v`, `tolerance`; `input_min_v`, `input_max_v`, `output_min_v`, `output_max_v`, `current_max_a`, `headroom_v`, `frequency_hz=(min, max)`, `on_time_min_s`, `off_time_min_s`, `duty_max`, `enable_on_v`, `enable_off_v`, `enable_leak_ua`, `enable_pulldown_ohms`, `uvlo_max_v`; `body_diode`: whether the power stage conducts when it does not switch (buck `sw` to `vin`, boost `sw` to `out`, buck-boost both) |
| `charger(vin=, bat=, gnd=, prog=None, ts=None, stat=None, en=None, programmed='resistor')` | `charger` | `prog_k` (I = `prog_k` / R), `prog_tol`, `regulation_v`, `regulation_tol`; `programmed='registers'`: `default_current_a` and the power-up `regulation_v`; `ts_thresholds`, `ts_reference` (the port they are shares of); `enable_on_v`, `enable_off_v` |
| `battery(charge_voltage_max_v=, charge_current_max_a=, temperature_c=None, evidence=)` | (facts, not a device) | the limits of a pack while charged, for `charge_limits(pack=)`; `evidence` for the pack itself |
| `shift_register(inputs, q=, ser=, clk=, load=, vcc=, gnd=)` | `shift_register` | `inputs={name: pad}` in the order they appear at `q`; each pin a pad or a `port(...)` |
| `encoder(a, b, c, push=None)` | `encoder` | phases `a`, `b` against common `c`; `push`: the two pads of its switch |
| `array(*devices, **named)` | `array` | members named 1, 2, ... or by keyword; role `1.g`; `REF.1` addresses a member |

`with_limits(device, {port: {limit: value}})` adds limits to the ports of a library model or a regulator.

Every constructor also takes `evidence=` and `height_mm=(nominal, maximum)`. `port(pads, character, **limits)`:
characters `push_pull`, `open_drain`, `input`, `tristate`, `supply`, `ground`, `analog`, `nc`; limits `supply` (the
port its levels refer to; may name a pad left without a net), `vih`, `vil` (volts, or `'0.7*vdd'` of the supply),
`voh`, `vol` (`(volts, at amps)`: the weakest drive), `i_short` (amps into a short: the strongest), `i_max`,
`leak_ua`, `abs_max`, `abs_min`, `abs_max_over_supply`, `abs_max_unpowered`, `clamp_ma` (section 5a), `pull=('up' | 'down', ohms)`, `default`, `c_in` (F), `thresholds={name: share of the supply}`
(a ratiometric comparator input; each a number, `(min, max)` or `(min, typ, max)`). Any property may be a behaviour
(section 17).

Without an explicit device: a two-pad `Part` of `kind` `resistor`, `capacitor`, `inductor`, `ferrite` or `fuse`
gets the symmetric default. Precedence: `board.device` (or `c.device`), then `Part.device`, then that default.
A part without a device contributes no element; a check that names it, or a "cannot conduct" check it touches on
both sides, is unverified.

Graph elements a kind contributes: `R` (both ways), `C` (no DC path), `D` (anode to cathode; reverse only with
`breakdown=True`), `SW` (both ways while on; FET `by='vgs'`, BJT `by='vbe'`, `manual`, `level` for `ic` passes),
`PORT` (ends a path), and in a system `MATE` (0 ohm). A MOSFET adds a body `D` in every state; pads of one role on
different nets are joined by a 0 ohm `R` tagged `internal`.

## 3. Evidence and claims

`Evidence(manufacturer, mpn, package, *, source, reviewed='', checked=(), lcsc=(), open=None)`;
`evidence.also(mpn, *, source, reviewed, checked, open=None, lcsc=())` adds a sibling entry. Claims: `pads`,
`electrical`, `mechanical` (`pcbdc.circuit.CLAIMS`). `claim(ref, device, fitted, name, uses=None)` gives one claim's
status; `devices.review(ref, device, fitted)` the whole review state in words.

| Rule | Result |
|---|---|
| No fitted identity (`board.sourcing`, `board.supplier`, or `selections=`) | every claim unverified: "no fitted part declared" |
| No evidence | unverified: "the device model has no evidence" |
| Fitted MPN (or LCSC) matches neither `mpn` nor an `also()` entry | every claim unverified: "re-review pads, electrical, mechanical" |
| Matching entry without `reviewed` | unverified: "evidence for X is not reviewed" |
| Claim not in that entry's `checked` | unverified: "C not checked for X" |
| A pad or property the check uses is in `open` | unverified, naming those pads and the entry's `source` |
| Otherwise | verified |
| Symmetric device (see kinds table), one-pad device | `pads` claim verified without evidence |

A check is downgraded only by the claims and pads it uses. `Part(reviewed=evidence)` takes the source when the
pad claim is checked with nothing open, so one statement also serves `function:part-data-review`. Values come only
from the cited document; a value it does not state is left out and the row that needs it names the property.

## 4. Netlist and graph

`Netlist.from_board(board, devices=None, *, variant=None, dnp=(), selections=None)`, `Netlist.from_design(data,
...)` (a compiled design: dict, design.json or bundle directory), `board.circuit.netlist(..., design=None)` (the
evaluation input: the board's devices and rails, on a design's wiring with `design=`), `netlist.with_wiring(design)`.
Attributes: `board`, `stage` (`source`, `compiled`, `swapped`), `variant`, `dnp`, `variants`, `wiring`, `parts`,
`rails`, `series`, `devices`, `declarations`, `sha256`; `to_intent()`, `copy()`. `Graph(netlist)` builds one
board; a system builds `Graph()` and uses `add(netlist, path)`, `insert(element, *names)`.

Primitives (methods of `Graph`) return a check `{what, status, reason?, unverified?, ...}`. Selectors (`through`,
`only`, `avoid`, keys of `states`) match a reference, an array member, a mate, a device kind or an element kind.

| Primitive | Passes when / gives |
|---|---|
| `terminal(ref, role)`, `pin('REF.ROLE')` | the role's pads, node and net; fails for an unfitted part, an unknown role, a role split over nets |
| `on_net(ref, role, net, label=None)` | the role is on `net` (`None`: on no net); a failure names the role found there |
| `among(ref, roles, net)` | one of the roles is on `net` |
| `meet(pins, apart=(), label=)` | the roles share one node not among `apart` |
| `unfitted(ref)` | the part is on the board and not fitted |
| `conducts(a, b, states=, through=, only=, avoid=(), directed=True, ac=False, max_ohm=None)` | a path of elements that certainly conduct; switches of unstated state do not help |
| `blocks(a, b, states=, through=, avoid=(), directed=True, ac=False, breakdown=False)` | no path of certain or possible elements; without `through` it rests on every fitted part touching both sides |
| `cut(a, b, refs, states=)` | conducts, and blocks with `refs` avoided |
| `resistance(a, b, min_ohm=, max_ohm=)` | the exact resistance of the resistor-only network, within bounds |
| `capacitance(a, b, min_farads=, max_farads=)` | capacitors directly between two nodes, in parallel |
| `load(node, stated=0.0)` | capacitance an edge on the node charges (capacitors, FET `qg`/`ciss`/`coss`, diode `cj`, port `c_in`) |
| `reach(start, ...)`, `logical(net)`, `pads_on(node)`, `ports_on(node)`, `role(element)`, `group(node)`, `inert(ref)` | not checks: reachable nodes, nets joined through series parts, pads and ports on a node, an element's role, mated rails, a part that cannot conduct |

Helpers in `pcbdc.circuit.graph`: `worst(checks)`, `describe(path)`, `placed(check)`, `settle(check, claims, gaps)`.
A path under `through` is a simple path, searched up to `graph.SEARCH_LIMIT` steps; beyond it the check is unverified.

## 5. Modes

`m = board.circuit.mode(name, reason='', options=None)` (`c.circuit.mode`, `system.mode`). Conditions return the
mode: `rail(net or pin, volts, tol=0.0)`, `drive(pin, 'high' | 'low')`, `release(pin)`, `state(ref, 'on' | 'off' |
'open' | 'closed')`, `assume(kind, text)`, `capacitance(net, farads)`, `condition(**conditions)` (section 17).
Expectations (`id=`, `cls='hard'`, `reason=`, `options=`; row `circuit:mode:<mode>:<expectation>:<subject>`):

| Expectation | Passes when |
|---|---|
| `level(net, above=, below=, of=)` | the net's voltage is within the bound at every corner; a bound is volts, `'vih'` / `'vil'` or a threshold name of the port `of` (at its unfavourable end) |
| `margin(pin, low=, high=)` | the receiver sees at least `low` V below its VIL, or `high` V above its VIH |
| `contention(net, max_ma=)` | no driver reaching the net sources or sinks more than `max_ma` (or its `i_max`) against an opposite driver |
| `current(ref, min_ma=, max_ma=)` | the current magnitude through the part (a transistor: drain or collector) |
| `resistance(net, min_ohm=, max_ohm=)` | the resistance the net sees, with every rail, source and leakage at zero and each switch as solved (a conducting MOSFET as `rds_on`), is within the bounds at every corner: a programming pin whose network a transistor switches |
| `on(ref)`, `off(ref)` | the transistor or switch is in that state at every corner |
| `ratings(ref)` | the FET's \|Vgs\| and \|Vds\| stay within its `vgs_max` and `vds_max` at every corner (either polarity); a missing rating leaves the row unverified |
| `enabled(ref, on=True)` | the `en` pad of a supply or charger is at or above its `vih` (`enable_on_v`) at every corner; `on=False` declares `disabled`: at or below its `vil` (`enable_off_v`) |
| `rise(net, within_s=, to=, of=, start=)`, `fall(...)` | first-order RC crossing of `to` within the time, from `start` (default the lowest / highest rail) |
| `settles(net, within_s=, to=, after=MODE, of=)` | the same, starting where the net stands in the mode `after` |
| `points(name, reads=, vary=, at={value: band})` | at each value of the condition `vary`, the reading lies in the band at every corner, against the whole tolerance of its thresholds; a point that straddles a threshold fails. Its check's `table`: per point `at`, `expected`, `read`, `value`, `margin`, `status` |
| `crossings(name, reads=, vary=, within={threshold: (low, high)}, span=None)` | as `vary` sweeps `span` (temperature_c: -40..125), the reading crosses each threshold between low and high at every corner; the net must change monotonically |
| `preconditions` (from `assume`) | always unverified, class Unknown: `circuit:mode:<mode>:preconditions` |

`reading(net, *, of=None, ratio_of=None, **bands)` (from `pcbdc.circuit`) says how a named outcome is read: bands
`name=(lower, upper)`, each bound a threshold name of the port `of` (a share of its supply), or a number (a share of
`ratio_of`, else volts), `None` open. `points` and `crossings` are two views of one reading (`modes._Reading`).

Solver (`solve.solve(graph, mode, nodes=(), refs=(), strong=False, thevenin=False)`, pure Python): rails are ideal
sources at nominal and both tolerance ends; a driven port is a source behind (VDD - VOH) / I_OH or VOL / I_OL, the
weakest drive (with `strong=True`, `i_short` the strongest); a released port leaks up to `leak_ua` both ways plus its
`pull`; resistors linear, with `tol` at both ends; diodes off or at `vf`; MOSFET off below `vgs_th` min, on at
`vgs_on` as `rds_on`, unverified between; BJT junction at `vbe`, saturated collector or unverified; capacitors open.
Corners: nominal plus every combination of the ends of each quantity with a spread; more than 12 is unverified.

Fails: a value out of bound at a corner, a queried or controlling node with no resistive path to a rail or
driver, a named pin absent. Unverified: Vgs between thresholds, a missing or unverified limit, a driver, internal
switch or rail the mode does not state, states that do not settle, too many corners. Limits: no BJT linear region,
no diode breakdown, nominal capacitances, no transmission-line or slew effects; contention is an upper bound only
when every driver states `i_short`; switches inside one `ic` share one state.

## 5a. Scenarios

`s = board.circuit.scenarios(reason='', cls='hard')`: one per board, one row `circuit:scenarios` with a check per IC pin
({port, net, volts [lowest, highest], combinations, answered}) that something outside reaches.

| Call | Meaning |
|---|---|
| `s.outside(contacts, name, *, reason, cannot=None, lasts_s=None, **states)` | what the equipment at one or more contacts can do: each state is volts, `(lowest, highest)` (both ends are judged) or `None` (not connected). Contacts declared together change state together. `cannot={state: why}`: does not happen. `lasts_s={state: seconds}`: the longest the contacts are at the volts of that state |
| `s.supplies(state, {net: volts})`, `s.supplies(state)` | the nets the board makes itself, per state of the board; without nets, all of them at 0 V. A net an `outside` drives as well has this voltage while that is `None`. A net left out is solved |
| `s.never({name: state, 'board': state}, reason=)` | a combination that cannot happen; the row repeats it |

Limits it compares, from `port(...)` or `with_limits`: `abs_min` (V, negative), `abs_max` (V, while the part is powered),
`abs_max_over_supply` (V above the pin's own supply: 0.5 for 'VDD + 0.5 V'), `abs_max_unpowered` (V while that supply is off;
it stands above the previous one), `clamp_ma` (what the pin's clamp diodes may carry), and `input_max_v` of a regulator for
its `vin`. `supply=` names the supply port when the part has several. A pin between its ground and its supply needs no limit.

Judged with every driver released: first by bounds (what can feed the node and what can drain it, through R, D in its
direction, and SW in any state), and where those exceed a limit by the DC solution, switches of unknown state both ways. A
`tvs` with `v_clamp` to ground holds its own node there, and the row names it: whether it carries the current is not decided.
Unverified: a contact nobody described, a limit or value not stated, an IC pad without a port, an unmodelled part, a
regulator output without volts. Not covered: ringing, filters of several stages, a chip fed through its clamps, `sw` pins.

**Events.** `surge`, and any state in `lasts_s`, passes. Where one breaks a limit in the DC solution and the pin has a filter
(`filters.py`), the row says how long the pin stays within it, counted from the worst of the other states of the same
contacts (check field `holds`: `{seconds, states}`):

    C4 keeps it below 3.8 V for the first 1.4 ms of pack surge, board on

It still fails. With `lasts_s={'surge': 50e-6}` the pin is judged at the voltage it has reached by then; durations of several
sources in one combination add up. The filter is one exponential, resistors and capacitors at their low ends (`tol`,
`derating`), never slower than the board. A capacitor without `tol=` leaves the pin unverified where the time decides. The DC
solution stands, and the row says why, unless the pin's net has only resistors, capacitors to ground and IC pins, and no other
capacitor, inductor or switch hangs together with it up to the nets whose voltage is given: a bulk capacitor behind the input
diode stays charged after the surge and goes on feeding the pin. Whether the clamp survives the event is not decided here.

## 6. Systems

`from pcbdc.circuit.system import System, straight, reversed_, mapping, facing`

| Call | Does |
|---|---|
| `System(name)` | an empty system; `system.expect`, `system.NAME(...)` for extensions (`mode`, `scan_matrix`, ...) |
| `board(name, source, *, variant=None, dnp=(), rotated=0, mirrored=False, design=None, build_args=None, option=None)` | a board instance, in a build option of its board; returns an `Instance` |
| `system.option(name, closed=, ..., forbidden=)`, `system.exclusive(...)` | build options of the system in `PATH/REF` names (section 16) |
| `unit(name, system, *, rotated=0, mirrored=False)` | a nested copy of another system |
| `mate(name, a, b, map)`, `cable(name, a, b, map)` | two connectors plugged together, or joined by a cable (which decides its own map) |
| `joint(name, pads, to=None, *, stated=None)` | pads soldered or pressed together: `{pad: pad}`, or two ordered lists paired by orientation |
| `graph()`, `findings()`, `boards()`, `copy()` | the joined graph, the rows, the Boards, an independent copy |
| `Instance`: `inst['J1']`, `part`, `parts(*refs)`, `pin('U1.TX')`, `pins(ref, *roles)`, `pad('J1.1')`, `net('SCK')`, `unit['panel']` | names of the joined graph (`A/panel/U1.TX`), checked when written |
| `straight(n)`, `reversed_(n)`, `mapping({a: b})`, `facing(n, flip=False)` | contact maps; `facing` derives the pairs from `order` and the orientation |

Expectations (`system.expect.NAME(name, ...)`, `cls='hard'`, `reason=`; row `system:<system>:<expectation>:<name>`):

| Expectation | Passes when |
|---|---|
| `connects(name, a, b, max_ohm=None, through=())` | `a` and `b` conduct across mates, links and resistors, through the named parts, within `max_ohm` |
| `pin_map(name, {a: b})` | each pair connects |
| `isolated(name, a, b)` | blocks both ways |
| `pair_polarity(name, (p, n), (p, n))` | P meets P and N meets N |
| `not_fed(name, *pins)` | no supply rail and no driver port of another part reaches the pins (every driver counts as enabled) |

Plus one row `system:<system>:mate:<mate>` per mate. Registered contracts are declared on a system as on a board,
in system names (`system:<system>:<contract>:<subject>`). A nested unit's rows are its own. `diverge(graph, a, b)`
names the mate where a failed connection parts.

## 7. Control maps

On `board.circuit` or a system: `scan_matrix(name, *, switches, drive, sense, expect=None, diode=None,
axes=('row', 'column'))` (row `circuit:scan-map:<name>`), `shift_register(*parts, out=)` (a sense chain),
`encoder(name, part, *, a, b, push=None, common=None)` (row `circuit:encoder-map:<name>`), `export_maps(directory)`
(writes `<name>-control-map.json`, schema `pcbdc-control-map/1`, and `<name>-control-map.h`; a map whose row does
not pass is not exported). `diode=` is `'drive-to-switch'` or `'switch-to-drive'`.

## 8. Clearance

`board.circuit.clearance(region, *, rect=(x1, y1, x2, y2) | polygon=, side='F' | 'B' | 'both', max_height_mm,
reason, allow=None, cls='hard')`: row `circuit:height:<region>`; also an `Exclusion(kind='enclosure')`. Height: the
device's `height_mm` maximum with a verified mechanical claim, else `board.geometry`, else the device's on its
unverified claim. Over the limit fails; no height is unverified. Report section `clearances`.

## 9. What-if substitution

`from pcbdc.circuit.options import Substitute, substitute, compare`. `Substitute(device, *, mpn=None, lcsc=None,
manufacturer=None, footprint=None, value=None)` (identity defaults to the evidence's); a library `Part` or a
`Device` also serves. `substitute({key: part})` returns a mutation of a `Netlist` or `System` (key `REF`,
`BOARD/REF`, `PATH/REF`); `findings(..., substitute=)`, `netlists(..., substitute=)`, `report.collect(...,
substitute=)`. Each adds row `circuit:substitute:<REF>` (footprint and pads against the land pattern). `compare(before,
after)` lists rows whose status or figures (`whatif.FIGURES`) differ.

## 10. Mutations and `flips`

`flips(case, build, mutation, id, *, to, says=(), also=(), variant=None)` in `pcbdc.circuit.testing`: the row passes
before, has status `to` and the words `says` after, and exactly the rows `also` change besides it. Returns the
positions of the checks whose status changed.

| Mutation | Changes |
|---|---|
| `swap_pads(ref, a, b)` | exchanges the nets of two pads |
| `rewire('REF.PAD', net)` | puts a pad on another net (`None`: unbound) |
| `set_value(ref, value)` | the part value |
| `remove(ref)`, `fit(ref)` | unfits / fits a part |
| `refit(ref, mpn=, lcsc=, manufacturer=)` | another fitted identity (no argument: none) |
| `strip_evidence(ref, *claims)` | takes claims out of `checked` (none named: drops the evidence) |
| `model(ref, device=None)` | another device model, or none |
| `reverse_map(mate)`, `move_joint(mate, a, b)`, `reorient(instance, rotated=, mirrored=)`, `on(instance, mutation)` | systems (`pcbdc.circuit.system`) |
| `move(ref, x, y, rotation=0)`, `to_side(ref, side)`, `package(ref, height_mm)` | clearance (`pcbdc.circuit.clearance`) |
| `substitute(table)` | what-if (`pcbdc.circuit.options`) |
| `option(name, closed=, open=, fit=, unfit=, attach=, forbidden=)` | changes a build option as the netlist carries it (`attach={}`: nothing attached) |

## 11. Report

`report.collect(subjects, *, name=None, variant=None, selections=None, designs=None, project=None,
substitute=None)` returns the data, `report.markdown(data)` the text, `report.write(subjects, directory,
**options)` both as `<name>-circuit.json` and `.md`. A subject is a Board (evaluated in every variant, on
`designs[board.name]` if given) or anything with `.name` and `.findings()` (`report.Rows(name, rows)`).

```text
schema: pcbdc-circuit-report/1
name, subjects: [names]
runtime: {pcbdc_version, revision, dirty, modified, python, platform}
inputs: {boards: [{name, variant, stage, netlist_sha256, design?, only_board?, only_design?, moved?}],
         sources?: {path: sha256}, selections_sha256?}
summary: {pass, fail, unverified, blocking: [ids]}         # hard rows that do not pass
contracts: [row + {subject, cls, text, source}]
devices: {subject: {ref: {kind, roles, props, evidence, value, fitted, claims}}}
gaps: [{subject, ref, claim, reason, affects: [ids]}]
conflicts: [{subject, id, cls, reason}]
coverage: {board: [{area, what, covered, total, status, missing: [names], remedy, informational?}]}
<section>: {subject: value}                                # modes, clearances, mates, maps
substitution?: {parts, changes: [{subject, id, before, after, reason}], compared}
```

Report sections (`plugins.report_section`), one value per subject:

| Section | Value |
|---|---|
| `modes` | per mode expectation: mode, expectation, row, status, solved value |
| `analyses` | per analysis expectation: analysis, expectation, row, status, measured value |
| `clearances` | per part in each region: placement, extent, height, where the height is stated, limit, excess, status |
| `mates` | per mated contact pair of a system: mate, kind, both ends |
| `maps` | per control map: the traced entries and their status |
| `options` | per build option: configuration, forbidden, the worst status of its rows, the rows that do not pass |
| `option rows` | per row that is not the same in every option: its status and figures in each |
| `points` | the truth table of every `points` row: per value of the condition and option, the band read, its margin, FAIL |

Row: `{id, status, reason, evidence}`; evidence `{board, variant, netlist: {stage, sha256}, contract | mode |
system ..., source, expected, devices: {ref: {value, fitted, model, claims}}, checks: [...], unverified: [...]}`.

First-power-on sheet (`pcbdc.circuit.bringup`): `bringup.collect(subjects, *, data=None, **options)` (options as
`report.collect`; `data`: a report already collected), `bringup.markdown(sheet)`, `bringup.write(subjects,
directory, **options)` as `first-power-on.json` and `.md`. Its rules are `bringup.RULES`, printed in the sheet. A
measurement whose expected range rests on an unverified row, or on parts without verified pad and electrical claims,
reads "not established: measure and record" with the missing fact, and the row is listed under `establish`.

```text
schema: pcbdc-first-power-on/1
name, subjects, runtime                                    # as in the circuit report
boards: [{name, variant, stage, netlist_sha256}]
rules: {nodes, probe, expected, currents}
blocking: [{subject, id, cls, reason}]                     # rows that fail
modes: [{subject, mode, reason, setup: [text], measurements: [{node, probe: [REF.PAD], expected: {low, high,
        unit} | text | null, basis, missing, backs: [ids], measured}]}]
establish: [{subject, id, cls, reason}]                    # rows that are unverified
```

Coverage (`report.coverage(board, rows=None, *, variant=None, selections=None)`, one list per Board subject;
`report.headline(lines)`, `report.coverage_line(board, lines)`, `report.unchecked(lines)`): an inventory of what
the rows look at, computed from the netlist and the declarations. It is no row: it never enters the compiled design,
the counts or `blocking`. A part carries current unless all its pads are on one node; a *stated* model is any model
but the plain one of a two-pad resistor, capacitor or link (symmetric, no properties, no evidence). Status:
`covered`, `partial`, `unchecked` (nothing covered) or `none` (nothing to cover, not shown).

| Area | Covered / total | Closed by |
|---|---|---|
| `models` | parts carrying current with a device model / parts carrying current | `Part(device=...)`, `board.device` |
| `evidence` | stated models whose evidence entry for the fitted part is reviewed / stated models | `Evidence(reviewed=...)`, the fitted MPN declared |
| `used` | stated models some row names in `evidence.devices` / stated models | a contract, mode expectation or need naming the part |
| `supplies` | nets on a `supply` port of a modelled part named by a `power`-family contract (as a net, or as the supply ports of a part it names), a `bypass` need's pins or a mode rail / all such nets | `decoupled`, a supply contract, `bypass`, a mode rail |
| `modes` | modes with a row that passes or fails / declared modes; none declared on a board with models is `unchecked` | `board.circuit.mode(...)` with an expectation |
| `analyses` | expectations with a stored verdict / declared expectations | `pcbdc sim BOARD` |
| `needs` | stated models that state datasheet needs (informational: never `unchecked` in the headline) | `Device.needing(...)` |
| `critical_nets` | nets with a `net_class` / nets on the `sw` or `fb` pad of a `switching_supply`, the feedback port of a `regulator`, or either pad of a `crystal` (rails and part-private nodes left out) | `board.net_class(net, kind, ...)` |
| `backfeed` | pairs `RAIL->SOURCE` with a `no_path(RAIL, SOURCE)` / each supply rail something outside can drive (a power source's net, a supply rail on a contact of a `connector` model) with each other power source's net | `board.expect.no_path(RAIL, SOURCE, via_rails=True, off=...)` in the state where the source is unplugged |
| `signal_paths` | series parts with a `signal_path` through them / resistors, capacitors and links that split a `diff_pair` or a net classified as a signal into two nets | `board.signal_path(..., through=[REF])` |
| `exposed` | IC pins with an answer in every scenario / IC pins a connector contact reaches, directly or through resistors, diodes and switches (nets of `supplies` left out). A typed-in `levels(v_max=)` does not count | `board.circuit.scenarios()` with every contact described |
| `source_states` | states `absent`, `reversed`, `surge` of each `power_source`, stated or excluded with a reason, and the board off / all of them | `s.outside(pin, name, absent=None, reversed=..., cannot={...})`, `s.supplies('off')` |
| `bypasses` | parts `NET-REF` on the input net of a `reverse_polarity` contract, besides its device and the connectors, whose pins behind them are answered for a reversed source / all such parts | the part behind the protection, or `reversed=` and the limits of the pins |
| `clamps` | `clamp_rating` rows with `protects`, or whose clamp a scenario relies on / all `clamp_rating` rows | `clamp_rating(..., protects=[...])` |
| `ground_pads` | pads with a `plane_path` / pads on a `ground` port of an IC (a model with ports) whose net has a plane | `board.plane_path(pins, min_vias=, min_width_mm=)` |

Without a single row over parts that carry current, the Markdown headline reads "Circuit not checked" with the
counts instead of the row counts; otherwise it names the unchecked areas.

## 12. CLI

Run from the project root (`pcbdc.toml`), or with `PCBDC_PROJECT`:

```text
python -m pcbdc.circuit BOARD [--variant V] [--design PATH] [--selections] [-o DIR]
python -m pcbdc.circuit --system MODULE[:FUNCTION] [-n NAME] [-o DIR]
    ... --parts MODULE[:TABLE] --substitute REF=NAME [--substitute REF=NAME ...]
    ... --bringup DIR
```

`--bringup DIR` (relative to the project) also writes `first-power-on.md` and `.json` there (section 11): failing
rows, per mode the nodes with probe pads and expected ranges, and a checklist of unverified rows.
`BOARD`: a board module, its `build()` evaluated (with `--design` on a compiled or routed design's wiring).
`--system`: FUNCTION (default `system`) returns a row source or a list of boards and row sources. Prints the report
as Markdown; with `-o DIR` (relative to the project) writes `NAME-circuit.md` and `.json` there and prints the
summary instead. Exit status 1 when a hard row does not pass. `pcbdc circuit` takes the same arguments.

`pcbdc check BOARD...` prints one coverage line per board (`BOARD: circuit coverage: models 12/15, ..., modes 0
(unchecked)`, or `BOARD: circuit not checked: no circuit declarations; ...`). Coverage never changes its exit
status unless `--fail-unchecked` is given; then an unchecked area fails the board.

## 13. Intent keys

| Key in `intent_json` | Holds |
|---|---|
| `circuit_contracts` | `{id, contract, params, source}` per contract declaration |
| `circuit_modes` | `{id, expect, params, source, options?, mode: {name, reason, rails, ports, states, assumptions, capacitance?, conditions?}}` |
| `circuit_analyses` | `{id, expect, params, source, analysis: {name, kind, reason, mode, stimuli, impedances, ...settings}}` (section 18) |
| `circuit_scenarios` | `{id, scenarios: {sources: [{name, contacts, states, cannot, reason, lasts_s?}], boards: {state: {net: [low, high] or null} or null}, never: [{states, reason}]}, source}` |
| `circuit_clearances` | `{id, region, polygon, side, max_height_mm, allow}` |
| `circuit_control_maps` | `{id, map, name, ...}` of `scan_matrix` and `encoder` |
| `circuit_support` | `{id, ref, model, what, name, pins, to, kind, value, each, own, props, within_mm, near, beside, path_mm?, loop_nh?, returns?, when, unless, level, source, note, bound?}` per datasheet need of a fitted part (section 19); `model`: kind, roles and evidence of the model the need came with |
| `system_expectations` | a system's expectations (kept by the System, not by a board) |
| `circuit_substitutes` | substitution fit items (carried by the substituted netlist, `Netlist.declarations`) |
| `circuit_options` | `{id, name, closed, open, fit, unfit, attach: [{ref, at, ends, device, fitted, value, name}], variant, forbidden, reason, options, source}` per option; `{id, exclusive, reason, source}` per exclusion |
| `circuit_devices`, `circuit_netlist` | `{ref: device}` and `{rails, variants}`, written only when the board declares a check |
| `annotation_findings` | the rows, recorded by `compile_design` and refreshed by `pin_swaps.apply` |

Each declaration also registers a requirement with `check='netlist'`.

## 14. Ids

| Row | Id |
|---|---|
| contract | `circuit:<contract with dashes>:<subject>`; subject from the contract's subject parameters, joined by `+` |
| baseline | `circuit:part-evidence` (class Unknown) |
| mode | `circuit:mode:<mode>:<expectation>:<net, pin or part>`; `circuit:mode:<mode>:preconditions[:<instance>]` |
| analysis | `circuit:sim:<analysis>:<expectation>:<net>` |
| clearance | `circuit:height:<region>` |
| control map | `circuit:scan-map:<name>`, `circuit:encoder-map:<name>` |
| substitution | `circuit:substitute:<REF>` |
| datasheet need | `circuit:support:<REF>:<need>`; its pin proximities `circuit:support:<REF>:<need>@<pad>` (check `pin-proximity`) |
| build option | `circuit:option:<name>`, `circuit:exclusive:<a+b>`; a declaration scoped to one option ends in `@<option>` (several: give it a name or `id=`) |
| system | `system:<system>:<expectation>:<name>`, `system:<system>:mate:<mate>`, `system:<system>:<rest>` for any `circuit:<rest>` declared on it |

`id=` overrides. In a component the subject is the board reference, which carries the instance name.

## 15. Registries

Generated (`pcbdc.circuit.spec`; modes and systems keep their own tables):

<!-- generated: registries -->
| Registry | Names |
|---|---|
| evaluator (intent key) | `circuit_analyses`, `circuit_clearances`, `circuit_contracts`, `circuit_control_maps`, `circuit_modes`, `circuit_options`, `circuit_scenarios`, `circuit_substitutes`, `circuit_support`, `system_expectations` |
| extension (`board.circuit.NAME`) | `ac`, `clearance`, `encoder`, `exclusive`, `export_maps`, `mode`, `option`, `scan_matrix`, `scenarios`, `shift_register`, `supply_impedance`, `transient` |
| report section | `analyses`, `clearances`, `maps`, `mates`, `modes`, `option rows`, `options`, `points`, `scenarios` |
| behaviour helper (`plugins.behaviour_helper`) | `beta`, `linear`, `table`, `tempco` |
| mode expectation (`m.expect.NAME`; `preconditions` comes from `m.assume`) | `level`, `margin`, `contention`, `current`, `resistance`, `enabled`, `disabled`, `on`, `off`, `ratings`, `settles`, `rise`, `fall`, `points`, `crossings` |
| system expectation (`system.expect.NAME`) | `connects`, `pin_map`, `isolated`, `pair_polarity`, `not_fed` |
<!-- /generated -->

Decorators: `kind(name, *, roles, symmetric=False)`, `contract(name, *, family, params, cls='hard', subject=None)`
with parameter vocabulary `REF`, `NET`, `PIN`, `VALUE`, `SUPPLY`, `RETURN`, `many(p)`, `optional(p, default)`,
`one_of(...)`; `evaluator(key)`; `extension(name)`; `report_section(name)`; `simulator(name)` (an outside
simulator for analyses, `SIMULATORS`, run only inside `analyses.simulating()`). See [agents.md](agents.md).

## 16. Build options

`board.circuit.option(name, *, closed=(), open=(), fit=(), unfit=(), attach=None, variant=None, forbidden=None,
reason='', cls=None)` (also `system.option` in `PATH/REF` names) declares how a board is configured by hand: jumpers
closed or opened (kind `jumper`, `REF.MEMBER` of an array), parts fitted or taken off, parts attached (`{land
reference or (net or REF.PAD, net or REF.PAD): Device, Part or Substitute}`; between two nets the part is called
`NET_A~NET_B`), for every population variant or `variant=`. `as-delivered` always exists (every jumper in its default
state, nothing attached) and may be declared with a reason only. Row `circuit:option:<name>` (Hard; forbidden: Unknown)
checks the jumpers are jumpers, the parts exist and what is attached fits an empty land or an unfitted part.

| Rule | Result |
|---|---|
| Every declaration in every option | per id the worst row of the options that are not forbidden, as across variants; reason led by `Option <name>:`; `evidence['option']`, `evidence['options'] {option: {status, figures, table?}}` |
| `options=` on a contract, mode or expectation | asked only in those options; an option name the board does not declare fails the row |
| `forbidden='why'` | evaluated anyway; its row is unverified (class Unknown): "label it on the silkscreen. Built anyway: ..." with each row that does not pass there; `evidence['hazard']` |
| `board.circuit.exclusive(*conditions, reason=)` | a jumper reference (closed) or an attachment place (something attached); fails while an option that is not forbidden meets two |
| `options.sweep(board, jumpers, *, attach=None, rows=None, variant=None, limit=64)` | every combination (each jumper open or closed, each attachment choice `{place: {label: part or None}}`): `{combination, declared, forbidden, status, rows}`; scoped declarations count in every combination |

`options.configure(netlist, declaration)` gives a netlist configured in an option (`Netlist.option`, `Netlist.options`
carry them); `circuit.in_option(netlist, intent, only=())` evaluates it as it is. A closed jumper is a 0 ohm element
between two distinct nets; the compiler and router have no net-tie handling and route those nets separately.

## 17. Behaviours and conditions

`m.condition(**conditions)`: named operating conditions of a mode (`temperature_c`, `light_lux`, `supply_v`,
`position`, ...; open). Unstated, a condition takes its nominal (`behaviours.NOMINAL`: `temperature_c` 25); one without a
nominal makes a property that depends on it unverified ("light_lux is not stated: state m.condition(light_lux=...)").
Any device property may be a behaviour, stored as plain data `{behaviour, depends, basis, source, valid, ...}`:

| Helper (`pcbdc.circuit`) | Value | Basis |
|---|---|---|
| `beta(r25, b, *, tol=0, b_tol=0, t0=25, valid=(-40, 125), source=None)` | `r25 exp(b (1/T - 1/T0))`, corners of `tol` and `b_tol` | B-value estimate |
| `table(points, *, depends='temperature_c', interp='log', tol=0, basis='datasheet table', source=None)` | `{x: value or (min, nominal, max)}`, interpolated (`log`: log value against 1/T, or x), never extrapolated | datasheet table |
| `tempco(nominal, ppm_per_c, *, t0=25, tol=0, valid=None, source=None)` | `nominal (1 + ppm 1e-6 (T - t0))` | temperature coefficient |
| `linear(at, slope, *, depends='temperature_c', x0=None, spread=0, valid=None, source=None)` | `at + slope (x - x0)` ± spread | linear model |
| `behaviour(fn, *, depends, at, source=None, interp='linear', basis=None)` | `fn` sampled now at the points `at` into a table: only the table is stored | function sampled at N points |

Graph elements carry each property at the nominal conditions (static contracts use those) and the behaviours under
`value['behaviours']`; the DC solver resolves them at each mode's conditions (`behaviours.resolve`). `ohms` spreads
into solver corners, `vf`, `body_vf`, `vbe`, `vgs_th` into their `(min, max)`, `leak_ua` takes its highest, the rest
their nominal. Outside `valid`: unverified. The limits of a solution record `basis` and `conditions`; points and
crossings say "Resting on J_NTC ohms: B-value estimate (...)". New helpers: `plugins.behaviour_helper(name)`.

## 18. Analyses and SPICE models

Declared on a mode, data only (`pcbdc.circuit.analyses`); simulated by `pcbdc sim BOARD` (`pcbdc.sim`, user guide
[../simulation.md](../simulation.md)). Every expectation takes `id=`, `cls='hard'`, `reason=`; row
`circuit:sim:<analysis>:<expectation>:<net>`.

`t = board.circuit.transient(name, mode=, stop_s=, step_s=None, start='operating-point' | 'zero', reason='')`.
Stimuli (each returns `t`): `state(ref, 'open' | 'closed', at_s=)`, `drive(pin, 'high' | 'low' | 'released', at_s=)`,
`rail(net, volts, at_s=, rise_s=0, from_v=None)`, `pulse(ref or pin, at_s=, for_s=)`, `load(net or pin, amps=,
to_a=None, at_s=0, rise_s=0, for_s=None, reference=None)` (a current drawn into `reference`, default SPICE ground:
constant, a step to `to_a`, or a pulse back after `for_s`); also `source_impedance(net, ohms=, henries=0)`. An AC
analysis takes `source_impedance` and a constant `load(net, amps=)`.

| Transient expectation | Passes when, at every corner |
|---|---|
| `below(net, volts, after_s=0)`, `above(...)` | the net stays at or below (above) `volts` from `after_s` to the end |
| `reaches(net, volts, within_s=, after_s=0)` | the net crosses `volts`, either way from where it is at `after_s`, within `within_s` after it |
| `settles(net, band=(low, high), by_s=)` | from `by_s` to the end the net stays inside the band |
| `value(net, at_s=, between=(low, high))` | the voltage at `at_s` lies in the band |

`a = board.circuit.ac(name, mode=, start_hz=, stop_hz=, drive=NET | inject=NET, points=20, reason='')`: `drive` a 1 V
source on the net (at 0 V DC unless the net is a rail of the mode), `inject` 1 A into it.
`z = board.circuit.supply_impedance(name, at=PIN, source=PIN, volts=, ground=NET | PIN, ohms=, henries=0, start_hz=,
stop_hz=, tol=0, points=20, reason='')`: the impedance a supply pin sees, as an AC analysis with a mode of its own
(both named `name`): the supply enters at `source` behind `ohms` and `henries`, `ground` is 0 V, 1 A is injected at
`at`. A rail with a source impedance (and, with a layout, one stated at a pin) is no ideal node: its capacitors,
resistors and links are written into the deck.

| AC expectation | Passes when |
|---|---|
| `gain(net, at_hz= or band=, min_db=, max_db=)` | the gain to the net at the frequency, or everywhere in the band, is within the bounds |
| `phase(net, at_hz=, min_deg=, max_deg=)` | the phase against the source lies within the bounds |
| `corner(net, within_hz=(low, high), drop_db=3)` | the first frequency where the gain has moved `drop_db` from its value at `start_hz` lies in the range |
| `impedance(net=None, max_ohm=, at_hz= or band=)` | with `inject=`: the impedance of the net (default the injected one) is at most `max_ohm` |

Models (`pcbdc.circuit`): `spice_model(text or file=, source=, reviewed='', pins=None, valid=None)` returns
`{kind: model | subckt, name, type, text, sha256, source, reviewed, pins?, valid?, file?}`; `ideal(reason)` a
declared approximation from the device's stated data; `with_model(device, model)` puts either in `props['spice']`
(`model_of(device)` reads it). Kinds `diode`, `nmos`, `pmos`, `npn`, `pnp` need one; a `.subckt` model may be given
to any device, its `pins` naming the device roles in port order.

Rows: `pass` (note: measured range and every approximation), `fail` (the first failing corner and its value),
`unverified` (not simulated for this content, ngspice not found, a model missing, unreviewed or outside its
`valid` range, a pin state the mode does not give, the numerics check moved, ngspice did not finish). Evidence:
`analysis`, `kind`, `expectation`, `expected`, `source`, `corners` [{corner, measured, refined, status, value,
slack}], `notes`, `solver` {way, path, version, size}, `runs`, `reused`. Verdicts are stored under
`analyses.content_key(graph, item)` in `analyses.verdicts()`; `analyses.simulating(only=None)` makes the evaluator
call the registered simulator.

## 19. Datasheet needs

What a part's datasheet asks for around it, on the device model (`pcbdc.circuit.support`; guide:
[datasheets.md](datasheets.md)). Constructors, re-exported by `pcbdc.circuit`; each returns a plain dict:

| Constructor | Provider it asks for |
|---|---|
| `bypass(pads, *, to, farads, each=True, own=True, name=None, props=None, within_mm=None, near=None, beside=None, path_mm=None, loop_nh=None, returns=None, when=(), unless=None, level='must', source, text='')` | a capacitor directly between each pad and `to`: of its own (`own=True`), any there (`own=False`), or the capacitors there summed (`each=False`) |
| `series(a, b, *, kind, value=None, name=None, props=None, within_mm=None, near=None, beside=None, path_mm=None, when=(), unless=None, level='must', source, text='')` | one `capacitor`, `resistor` or `link` of its own directly between `a` and `b`; `value` bounds `farads`, `ohms` or `henries` |
| `pull(pad, *, to, ohms, name=None, when=(), unless=None, level='must', source, text='')` | the resistor network between `pad` and `to`, within `ohms` (shared) |

Pads are role names of the model or pad numbers. Bounds are `(min, max)`, either `None`. `props`: `{property: (min,
max)}` on each provider (from the provider's model and value: `esr_ohms`, `esl_henries`, `i_max`, `v_rated`, a link's
`ohms`). `within_mm` is measured from the need's pad, from `near` (another pad of the part) or, with `beside` (the
name of another need of the part), from that need's provider's pad on the same node. `path_mm` limits the routed
copper from the pad to its provider (`series`: on each side), `loop_nh` (`bypass`) that copper plus the return from
the provider's other pad to the return pad: the only pad of `to`, or the one pad `returns` names (a role or pad of
several pads is an error). Both need `each=True`; they are stored only when stated. `when`: pads that must reach
another part for the need to apply; `unless=(pad, other)`: it does not apply
while `pad` is on `other`'s node. `level`: `'must'` (class Hard) or `'should'` (Soft). `name` (default
`<kind>:<pads>`) is unique per model.

`Device.needing(*needs)` returns the model with them (`Device.needs`, serialised only when present).
`Board.add` with a `Part` whose `device` has needs, and `board.device(ref, model)` with needs, call
`support.declare(spec, ref, device)`: one requirement `circuit:support:<REF>:<name>` per need, stored under
`circuit_support` (section 13) with roles resolved to `REF.PAD`; a later model with needs at the same reference
replaces them.

| Rule | |
|---|---|
| node | a pad's net; nets joined through an `R` element of 0 ohm (`link(ohms=0.0)`, net tie, 0R) are one node |
| provider | a fitted part other than the need's own, with an element of the kind between the two nodes (`C` for a capacitor, `R` for a resistor or link); a fitted part there without a model is unverified |
| judged | `value` and `props` against the provider's stated values: outside fails, missing is unverified; a capacitor's `farads` and a resistor's `ohms` are the part's value, everything else rests on the provider's `electrical` claim |
| shared slot | `bypass(own=False)`: each pad takes its best offer (`support.assign`); a provider may serve several |
| exclusive | `bypass(each=True, own=True)` (one slot per pad) and `series` (one slot): `support.match` serves as many slots as possible over every need of the board, one provider per slot, the most constrained slots first, preferring a stored pairing (`bound`) |
| shared | `bypass(each=False)` sums the usable capacitors; `pull` is `Graph.resistance` between the two nodes |
| pads claim | the `pads` claim of the model the need came with (its `evidence`), whatever model the board declares at the reference |
| applies | the part is fitted, every `when` pad reaches another part, and no `unless` pair shares a node; otherwise the row passes with "does not apply" and why |
| layout | `compiler.bind_support` (after `settle_anchored_poses`) runs `support.bind(board, distance)`: pairs each slot of a need with `within_mm` (a pair related by the board's own `pin_proximity` first, then the nearest by `intent.slot_distance`, fixed pose or cell slot) and declares `Board.pin_proximity(id=<row id>@<pad>, a=<near or pad>, b=<provider pad on that node>, maximum_mm=within_mm, cls=)`, unless the board already relates that pair; the pairing is stored as `bound`. A need with `path_mm` or `loop_nh` is paired the same way and declares `<row id>@<pad>:path` and `:loop` (check `routed-path`, same class) |
| routed copper | on the saved board, `pcbdc.sim.extract.support_paths` (run stage `flow.measure_support_paths`): per pair the shortest copper path by length (`extract.route`) from the pad to the provider's pad on its net, and for `loop_nh` from the provider's pad on the return pad's net to it; fail when no copper joins them or the measured part exceeds the limit, unverified when the copper cannot be read, the stackup lacks materials (`stack_problem`), a pad is on a net joined through a part, or the path passes a plane (one node: not measured inside); every pair's copper is added to its pin-proximity row |

Row evidence: `need`, `level`, `source`, and per slot a check `{what: 'slot', pin, provider, values, status}`.

