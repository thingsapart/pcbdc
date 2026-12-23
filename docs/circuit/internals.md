# Circuit intent checks: internals

This guide follows a circuit check from the device model and contract to the final report.
The examples below illustrate signatures and calls. Electrical values are placeholders.
The [user guides](README.md) contain runnable examples covered by `tests/test_circuit_docs.py`.

See the [reference](reference.md) for API details and the [extension guide](agents.md) for changes
to the package.

## 1. Concepts

The checks draw on three independent sources of information.

| Source | Information | Defined in | Example |
|---|---|---|---|
| Part | which pad of the exact fitted part has which role; its limits and height | device model with evidence, in the part library | 2N7002, SOT-23: gate 1, source 2, drain 3 |
| Wiring | which pad is on which net | the resolved netlist | `Q1.3` is on `SRC_EN` |
| Intent | which circuit endpoint each role must reach, and what the circuit must do | a contract, on the board or in a component definition | `Q1` pulls `SRC_EN` to `GND` while `ID_N` is high |

No fact is derived from another: a contract never reads the device's own connections to learn the expected net,
so exchanging drain and source changes the wiring alone and the comparison fails. Every result is `pass`, `fail`
or `unverified`, in the existing row shape `{id, status, reason, evidence}` (`annotations.py`).
Within a row `fail` outranks `unverified` outranks `pass`: a traced pad on the wrong net fails whatever the
evidence; correct wiring on unreviewed or mismatching part data is unverified and names the review to do.

Layers: part model (section 3), circuit contracts on one board's conduction graph (4, 5), systems of several boards
joined at mated contacts (6), operating modes solved on the same graph (7), height against clearance regions (8),
other parts fitted (9), build options (10) and properties that depend on conditions (11).

## 2. Module layout and hooks

The package is `python/pcbdc/circuit/`. Two words were taken when it was named: "intent" already means placement
intent (`intent.py`, `Board.placement_intent`), and "assembly" already means population variants
(`Board.assemblies`, `Component.population`) and machine assembly (`Board.assembly_flags`). So the package is
`circuit` and the multi-board layer is `system`.

| File | Content |
|---|---|
| `__init__.py` | Re-exports; `findings(subject, devices=None, *, variant=None, dnp=(), selections=None, design=None, substitute=None)`, `netlists(...)` with the same arguments, `evaluate(netlist, intent)` (option by option), `in_option`, `merge(evaluations)`, `refresh(intent, data)`. It imports every other file of the package, so that what each registers is present; evaluators and report sections register, and are reported, in that order |
| `spec.py` | What a board author writes and the registries behind it: `Spec` (behind `Board.circuit`), `Local` (the same inside a component definition, with local names), `Expect` (`*.expect.NAME`); the decorators `kind`, `contract`, `evaluator`, `extension`, `report_section`, `behaviour_helper`, `simulator`; the parameter vocabulary of contracts; `declared(intent)` |
| `devices.py` | `Evidence`, `Device`, `array`, `claim` and `review` (claim status), the JSON form of a device set; part behaviours (`beta`, `table`, `tempco`, `linear`, `behaviour`), `NOMINAL` conditions, `resolve`, `Unknown` |
| `kinds.py` | The device kinds and their constructors (`resistor`, `diode`, `nmos`, `ic`, `connector`, `regulator`, `jumper`, ...), `default_device`, and the elements each kind contributes to the graph |
| `graph.py` | The wiring fact: `Netlist` (`from_board`, `from_design`, `with_wiring`, `to_intent`); the conduction graph `Graph`, `Element`, the primitives of section 4, `worst`, `settle`, `describe`, `placed`, `solve_linear`, `si` |
| `contracts.py` | The row every check reports (`row`, `origin`, `fitted_part`), `gaps`, `close`, the evaluator of `circuit_contracts`, the checks bodies share (`is_kind`, `leak`, `judge`, `missing`, `port_limit`, `bounded`) and every contract family |
| `modes.py`, `solve.py` | Operating modes, their expectations, readings, check points and crossings; the DC solver they are checked on |
| `scenarios.py` | What the outside can do and what every IC pin it reaches then sees: `scenarios`, the limits of a pin (`judge_pin`), bounds and DC solutions over every combination (`Judge`), `outside_pins` and `bypasses` for the coverage |
| `filters.py` | The filter at a pin: `filter_at` finds the resistors and capacitors at a net, or says why there is none to rely on; `Filter` has the time law. Used by `scenarios.py` for states that pass |
| `clearance.py` | Height against clearance regions |
| `analyses.py` | Transient and AC analyses on a mode (`transient`, `ac`), SPICE models as part facts (`spice_model`, `ideal`, `with_model`), the verdicts `pcbdc.sim` stores (`content_key`, `simulating`) and the evaluator of `circuit_analyses`; data only, no simulator ([../simulation.md](../simulation.md), [../internals.md](../internals.md) section 9) |
| `support.py` | Datasheet needs: `bypass`, `series`, `pull`; `declare` (called by `Board.add` and `Spec.device`); the evaluator of `circuit_support`; `match`; `bind`, run by the compile pass `bind_support` (section 16) |
| `system.py` | Boards as instances, mates, cables, joints, end-to-end expectations; control maps and their export |
| `options.py` | What-if substitution (`Substitute`, `substitute`, `compare`) and build options (`option`, `exclusive`, `configure`, `across`, `combine`, `sweep`) |
| `report.py`, `__main__.py` | The report (`collect`, `markdown`, `write`, `Rows`) and `python -m pcbdc.circuit` |
| `testing.py` | Mutations of the evaluation input and `flips` |

A new device kind, contract, evaluator, `Spec` method or report section is a function that registers itself with a
decorator of `spec.py`; nothing outside the registering code names its key. A hardware project registers its own
the same way from a module of its own. The registries (`spec.py`); a name registers once:

| Decorator | Registers | Signature of the decorated function |
|---|---|---|
| `kind(name, *, roles, symmetric=False)` | A device kind. `roles`: `{role: word in diagnostics}`, or None when each device names its own (ic, connector) | `(device, part value) -> [(R, C, D, SW or PORT, role a, role b, value, tags, control)]`; a `D` runs from a to b, a `PORT` has role b None, the control of a `SW` names its controlling roles as `plus`, `minus` |
| `contract(name, *, family, params, cls='hard', subject=None)` | A contract. `params`: `{name: Param}` from `REF`, `NET`, `PIN`, `VALUE`, `SUPPLY`, `RETURN` (nets that are thereby rails), `many(p)`, `optional(p, default)`, `one_of(...)`, in the order positional arguments are taken. `subject`: the parameter(s) that name the row (default: the first). `cls`: the class of a declaration that states none | `(graph, p) -> [checks]`; `p.NAME` are the declared parameters |
| `evaluator(key)` | The rows of the declarations a board keeps under `intent[key]` (`circuit_contracts`, `circuit_modes`, `circuit_clearances`, `circuit_control_maps`, `circuit_substitutes`, `system_expectations`, or any key of a new package) | `(graph, items) -> [rows]`; `graph.netlist` is the netlist under evaluation; a row is `contracts.row(graph, id, checks, **evidence)` |
| `extension(name)` | The method `board.circuit.NAME` of a board's `Spec`, and `c.circuit.NAME` in a component definition | `(spec, *args, **kwargs)` |
| `report_section(name)` | A section of the circuit report, asked once per subject of the report | `(subject, rows) -> JSON value or None` (None: nothing for this subject) |
| `simulator(name)` | An outside simulator for the analyses of `analyses.py` (`pcbdc.sim.spice` registers `spice`); called only inside `analyses.simulating()`, never while compiling | `(graph, items) -> [rows]`, one row per expectation item |

What an extension builds on, all of it public and exercised by a throw-away plug-in (`tests/test_circuit_compile.py:
PlugIn`):

| A package that adds | Uses |
|---|---|
| a method of `board.circuit` (`mode`, `clearance`) | `@extension`. Inside: `spec.ref(name)`, `spec.pin('REF.ROLE')`, `spec.net(net)` validate and translate names (in a component: local parts, terminals, inner nets), `spec.rail(net, 'supply' or 'ground')` makes a board net a rail, `spec.declare(key, id, cls, text, **item)` stores `{id, **item}` under `intent[key]` with its requirement (`check='netlist'`) and, the first time, the baseline row; `spec.board`, `spec.devices`, `spec.netlist(...)` |
| rows for what it declared | `@evaluator(key)` with the same key. `findings`, `compile_design`, `pin_plan.apply`, `Board.to_dict` and the report act on every registered key; none is named in their code. An evaluator that reads `graph.netlists`, nodes and parts rather than `graph.netlist` also serves a joined graph |
| a row | `contracts.row(graph, id, checks, **evidence)`: status (worst check), reason (failures in words; for unverified what to supply or review) and the evidence block of section 5, for one board or for a joined graph (`evidence['instances']` per instance path) |
| a contract or a device kind | `@contract` or `@kind` in any module that is imported (the package's own `contracts.py`, `kinds.py`, or a module of the project); `board.expect.NAME` and `c.expect.NAME` exist at once |
| rows that are not board requirements (a system) | its own `Graph` (`add`, `insert`), `contracts.row`, `contracts.gaps`; `Expect(scope)` gives it an `expect` whose calls arrive as `scope.contract(contract, args, params, id=, cls=, reason=, source=)`. A scope that offers `ref`, `pin`, `net`, `rail` and `declare` can be handed to an extension, so `system.mode` is the function behind `board.circuit.mode`. An object with `.name` and `.findings()` (rows may carry `cls`, `text`) is a subject of `report.collect`, of `flips` and of `python -m pcbdc.circuit --system` |
| a report section | `@report_section(name)`; the report keeps `{name: {subject name: value}}`, and markdown renders a list of flat dicts as a table |

Hooks in the rest of pcbdc:

| File: function | What it does for the circuit checks |
|---|---|
| `functions.py: Part.__init__` | Keyword `device=None` (its role pads must be pads of the part); `Part.with_device(device)` returns a copy. `reviewed=` also accepts an `Evidence` and takes its source when the `pads` claim is checked with no pad open (`Evidence.pad_review()`), so one statement serves `function:part-data-review` too |
| `board.py: Board` | `circuit` (a lazy `Spec`), `expect`, `device()`, `circuit_report()`; `to_dict` adds `Spec.record()`, which is `Spec.netlist().to_intent()` (`circuit_devices`, `circuit_netlist`) when the board declares a circuit check and nothing otherwise. `expect.*` and `device()` work at any time, also after the build function has returned |
| `annotations.py: Annotations._checked` | `Spec.declare` registers each declaration through it, under the key of a registered evaluator, with `check='netlist'` |
| `components.py: Integration` | `circuit` (`spec.Local`), `expect`, `device(local, device)`: the board's `Spec` with local parts, `PART.ROLE` pins and the definition's nets (terminals and inner nets; an unknown name is an error, no net is created) |
| `annotations.py: findings` | Appends `pcbdc.circuit.findings(board)` after the function and component rows |
| `board.py: Board.add`, `spec.py: Spec.device` | A model with needs declares them (`support.declare`) |
| `compiler.py: bind_support` | Pairs the slots of needs with `within_mm` with providers and declares their pin proximities (`support.bind`), before `check_layout` |
| `compiler.py: gather_intent` | `intent.update(board.circuit.record())`; the keys of `spec.EVALUATORS` join the keys that trigger `annotation_findings` |
| `pin_plan.py: apply` | After the permutation, and after `provenance['pin_swaps']` is set, `pcbdc.circuit.refresh(intent, data)` replaces the `circuit:` rows with rows evaluated on the swapped pads (beside `pin_plan.refresh_contracts`) |
| `check.py: requirement_verdicts` | Nothing circuit-specific: it copies `annotation_findings` rows by id for `check='netlist'`, and `_check_kicad` lists hard rows that are not `pass` as `blocking_requirements` |

A board without circuit declarations compiles to the same `intent_json` as without this package, even if its parts carry device
models: `circuit_devices` and `circuit_netlist` are written only when a contract, mode or clearance exists.
`circuit_netlist` is `{rails, variants}`: the rails of the source netlist (function pads and `Board.rail()` are not
in a compiled design otherwise) and the board's assemblies, so that the compiled netlist equals the source one.

## 3. Part model: devices and evidence

```
from pcbdc.circuit import Evidence, nmos, diode, resistor, ic, port

EV_NFET = Evidence('Maker', '2N7002', 'SOT-23', source='datasheet rev C: p.1 pinning, p.2 characteristics',
                   reviewed='A. Reviewer', checked=('pads', 'electrical'), lcsc=('C8545',))
NFET = Part('2N7002', 'Package_TO_SOT_SMD:SOT-23', (1, 2, 3), untyped=(1, 2, 3),
            device=nmos(g=1, s=2, d=3, vgs_th=(1.0, 2.5), vgs_on=4.5, rds_on=5.0, vgs_max=20, vds_max=60,
                        height_mm=(1.0, 1.12), evidence=EV_NFET))

board.device('Q7', NFET.device)                       # a part added with Board.part and passive pins
board.device(('R1', 'R2'), resistor())                # several references
board.device(lambda c: c.footprint.startswith('Resistor_SMD:'), resistor())   # or a predicate on Component
c.device('Q', pmos(g=1, s=2, d=3, evidence=EV_PFET))  # inside a component definition, local name
```

| | |
|---|---|
| `Evidence(manufacturer, mpn, package, *, source, reviewed='', checked=(), lcsc=(), open=None)` | `checked`: subset of `('pads', 'electrical', 'mechanical')` actually compared with `source`. `open={'pads': ('2', '3')}`: pads (or property names) of a checked claim that are still unresolved |
| `evidence.also(mpn, *, source, reviewed, checked, open=None, lcsc=())` | A second exact part the same model is claimed for, with its own review state: data borrowed from a sibling part |
| `Device(kind, roles, props, evidence, height_mm)` | `roles`: `{role: pad or pads}` by physical pad number (`Pin.number`). The pads of one role are one terminal: they are joined inside the part. Built by the constructors below; `to_dict`/`from_dict`, and `dump`/`load` for a `{ref: device}` set, give and read plain JSON |
| `claim(ref, device, fitted, name, uses=None)` | Status of one claim for the part fitted: `{ref, claim, status: verified or unverified, reason}`. `uses`: the pads (or property names) a check relies on; None: the whole claim |
| `review(ref, device, fitted)` | The whole review state in words, for `part_evidence` rows: which data the model is claimed from, what is open, which claims were never checked for this part |

| Constructor (kind) | Roles | Elements it contributes | Properties |
|---|---|---|---|
| `resistor(a='1', b='2')`; `link(a='1', b='2')` (inductor, ferrite, fuse, 0R, net tie) | `a`, `b` | `R` | `ohms` (resistor default: `parse_ohms(value)`; a link's is unknown unless stated), `tol`, `i_max` |
| `capacitor(a='1', b='2')` | `a`, `b`; polarised: `a` is + | `C` | `farads` (default `functions.parse_farads(value)`), `v_rated`, `polarised` |
| `diode(a=, k=)` (`style=` schottky, led, zener, tvs) | `a`, `k` | `D` a→k; `bidirectional`: neither way below breakdown | `vf` (min, max), `v_r`, `i_f`, `vz`, `cj` (farads, the largest: edge times), `bidirectional` |
| `mosfet(channel, g=, s=, d=)`, `nmos`, `pmos` (kinds `nmos`, `pmos`) | `g`, `s`, `d` | `SW` s↔d controlled by Vgs; body `D` (n: s→d, p: d→s) tagged `body` | `vgs_th` (min, max), `vgs_on`, `rds_on`, `vgs_max`, `vds_max`, `id_max`, `body_vf`; for edge times `ciss`, `coss` (farads, the largest; both contain crss = Cgd, which is therefore not a property of its own) and `qg` (coulombs, at volts: the total gate charge at a drive, Miller plateau included) |
| `bjt(polarity='npn', b=, c=, e=)` (kinds `npn`, `pnp`) | `b`, `c`, `e` | `D` b→e (pnp: e→b) tagged `junction`, `SW` c↔e controlled by Vbe | `vbe`, `hfe_min`, `vce_sat` |
| `switch(a='1', b='2')` | `a`, `b`: one pole (several poles: `array`) | `SW`, manual | `default` (`open`, `closed`) |
| `connector(contacts)` | one contact per pad, named by its number, or `{contact: pad or pads}` | `PORT` of character `contact` per contact (mates in a system) | `order` (the contacts along the mating axis; default as given), `contact_side`, `rated_a` |
| `ic(ports, passes=())` with `ports={name: port(pads, character, **limits)}` | named ports | `PORT` per port; each `passes` entry `dict(a=, b=, control=None, active='high', ohms=None)` adds an internal `R` between two ports, or with `control` a `SW` that port closes, tagged `pass` | per `port`: character (`push_pull`, `open_drain`, `input`, `tristate`, `supply`, `ground`, `analog`, `nc`), `supply`, `vih`, `vil`, `voh`, `vol` (value at current: the weakest drive), `i_short` (amps into a short: the strongest), `i_max`, `leak_ua`, `abs_max`, `pull`, `default`, `c_in` (pin capacitance in farads: edge times) |
| `regulator(ports, feedback=, vref=None, passes=())` (kind `regulator`, `kinds.py`) | as `ic` | as `ic` | `feedback`: the port held at `vref` volts (`feedback_voltage`) |
| `crystal(a='1', b='2', c_load=None)` (`kinds.py`) | `a`, `b` (a case pad is no role) | `C` (no DC path) | `c_load` farads (`crystal_load`) |
| `tvs(a=, k=, v_r=None, v_clamp=None, cj=None, bidirectional=False)` (kind `diode`, style `tvs`; `kinds.py`) | `a`, `k` | as `diode` | `v_r` stand-off, `v_clamp` (`clamp_rating`), `cj` |
| `shift_register(inputs, q=, ser=None, clk=None, load=None, vcc=None, gnd=None)` (`kinds.py`) | the inputs, `q`, `ser`, `clk`, `load`, `vcc`, `gnd` | `PORT` per role | `sequence`: the inputs in the order they appear at `q` (scan maps) |
| `encoder(a, b, c, push=None)` (`kinds.py`) | `a`, `b`, `c`, `s1`, `s2` | manual `SW` a↔c, b↔c (tagged `phase`) and s1↔s2 (`push`), open by default | |
| `array(*devices, **named)` | `MEMBER.role` of its members, named 1, 2, ... or by keyword | union (ESD array, dual FET, resistor network); the elements of a member carry the ref `REF.MEMBER` | |

Wherever a device is named (`terminal`, `states=`, `through=`, a contract's `device=`), `REF.MEMBER` addresses one
member of an array and `REF` all of it. Where the pads of one role sit on different nets, the graph joins them
with an `R` of 0 Ω tagged `internal`: the part shorts those nets.

Parts without an explicit device: a two-pad `Part` whose `kind` is `resistor`, `capacitor`, `inductor`, `ferrite`
or `fuse` (the kinds the hardware libraries already set) gets the symmetric device of that kind. Nothing else is
inferred: not from a reference, a value or a footprint. A diode or LED has no default, because its polarity is a
pad fact. A device declared on the board (`board.device`) comes before the one of the part library (`Part.device`),
which comes before this default. A part without a device contributes no element; a check that names it
(`terminal`, `through=`, `only=`, `cut`) or whose result it could change (`blocks`, section 4) is unverified
("D3 has no device model").

Claim status, per claim and per pad, evaluated for the part fitted at each reference:

1. Fitted identity: `Component.procurement` (`Board.sourcing`, `Board.supplier`; carried into compiled
   `metadata_json`). A report run may pass `selections=` (the project's `selections.json`, read with
   `pcbdc.project.assignment`); it then decides, its hash is recorded, and a disagreement with the source is
   listed, not resolved. No identity: unverified ("Q7: no fitted part declared"). An MPN is never inferred.
2. The fitted MPN (or LCSC code) matches neither `evidence.mpn` nor an `also()` entry: every claim is unverified:
   "U5: fitted IMU-V (C17496470); evidence is for IMU-16X: re-review pads, electrical, mechanical".
3. Matching entry: a claim is verified iff `reviewed` is set, the claim is in `checked` and no pad the check uses
   is in `open`. An `also()` entry is judged alone: data borrowed from a sibling verifies exactly the claims that
   entry lists in `checked`, so `also(mpn, checked=())` leaves every row that rests on the part unverified, and
   `checked=('pads',)` asserts that the pad map was compared for the fitted part, whatever `reviewed` says in words. Otherwise: "U5 pads 2, 3: pad map open (own datasheet not obtained)" (the open pads among those
   the check uses; the text in brackets is the entry's `source`), "U5: electrical not checked for IMU-V" or
   "U5: evidence for IMU-V is not reviewed".
4. Symmetric two-terminal devices need no `pads` claim. Their value is a board fact. Symmetric means two single-pad
   terminals that may be exchanged: resistor, link, unpolarised capacitor, crystal, one-pole switch, bidirectional
   diode; a device of one pad (a test point) needs none either. An array, or a role of several pads, is a pad fact. Electrical and mechanical claims need evidence as for any part
   ("R1: the device model has no evidence").

Each contract is downgraded only by the claims it uses: a contract on pads 12 to 14 of U5 passes while pads 2, 3
stay open. One baseline row `circuit:part-evidence` (class Unknown, registered by the first `Spec.declare`, as
`Board._function_baseline` does) lists every gap with the rows it affects, each sentence once (one that several
claims share, such as another part fitted, names them all under `claim`): unverified claims, and the part data a
contract or mode needed and the model does not state; it is evaluated after all evaluators
(`contracts.close`), for every intent that holds the requirement.

## 4. Conduction graph and primitives

One graph per netlist, built once and used by contracts, systems and modes. Input:

```
Netlist.from_board(board, devices=None, *, variant=None, dnp=(), selections=None)            # source netlist
Netlist.from_design(data_or_bundle, devices=None, *, variant=None, dnp=(), selections=None)  # compiled design.json
board.circuit.netlist(devices=None, *, variant=None, dnp=(), selections=None, design=None)   # the evaluation input
netlist.with_wiring(design)                          # a board's netlist on the pads of its compiled or routed design
# .board, .stage ('source' | 'compiled' | 'swapped'), .variant, .dnp, .variants (the board's assemblies)
# .wiring: None for the source's pads, else {semantic_hash, path, sha256 (of a file), only_board, only_design, moved}
# .parts[ref] -> {value, footprint, side, population, populated, fitted: {manufacturer, mpn, lcsc, origin} or None,
#                 pads: {pad: net or None}, box: (x0, y0, x1, y1) mm or None, package: {height_mm, source} or None}
# .rails {net: 'supply' | 'ground'};  .series;  .devices {ref: Device};  .sha256;  .to_intent();  .copy()
```

- `Spec.netlist` is `from_board` with the devices declared on the board (`Spec.devices`) and the rails its
  declarations name (`Spec.rails`); `findings`, the report and `flips` evaluate a board through it. With `design=`
  (a compiled design, its design.json or its bundle directory) it returns `with_wiring(design)`: the parts and pad
  nets of the design, after its pin swaps, with the board's devices, rails, series parts, variants and fitted
  identities. That is the path for a board routed before it declared anything (section 5, adoption): the design
  needs no `circuit_*` record. `wiring` then lists the references only one side has and the pads whose net
  differs from the source (`moved`: the swaps); a design of another board is an error.
- `devices` is the set declared on the board (`Board.device`, kept by its `Spec`). `from_board` puts it before
  `Part.device` and the kind defaults (section 3); `from_design` reads `intent['circuit_devices']` and adds
  `devices` to it (contracts adopted on a design that was compiled without them). The netlist carries the
  resulting set as `.devices`, so that one object is the evaluation input and mutations act on one thing; the
  graph still takes roles from the device and nets from `parts`, and neither from the other.
- `to_intent()` is what the board serialises: `{circuit_devices: {ref: device}, circuit_netlist: {rails, variants}}`.
  With it `from_design` returns the same netlist as `from_board`. Without it (a design compiled before any circuit
  declaration) `from_design` knows the rails of `Net.rail` and of the power tree only, and takes the variants from
  the populations it finds.
- `sha256` covers the board name, variant, DNP list, rails, series parts and of each part value, footprint, side,
  population, `populated`, `fitted` and pads. It is the same for the source and the compiled netlist of one board,
  and does not cover the stage, the devices, `box` or `package`.
- `fitted['origin']` is `source` (`Component.procurement`) or `selections`: with `selections=` the catalogue part
  of `pcbdc.project.assignment(...)['part']` decides, and a source identity that differs is kept under
  `fitted['source']`.
- `box` bounds the part's position where the netlist's source fixes it (`At`, `InRegion`, `OnSegment`; in a compiled
  design the fixed, region, segment and edge domains) and is None otherwise; `package` is the height declared with
  `Board.geometry`. Both are there for the clearance check.

| Existing mechanism | How the graph respects it |
|---|---|
| Pin plans (`pin_plan.py: McuPins.assign`, `Board.replay_pin_map`) | They bind nets while the board is built, so `from_board` already sees the result |
| Pin swaps (`pin_plan.apply`, run by the hardware project through `write_bundle(transform=)`) | They permute compiled pad nets after `annotation_findings` exist. Devices and contracts are therefore serialised in `intent_json`, evaluation needs no `Board`, and `apply` re-evaluates. Roles are pad facts, so a swap moves nets under them; on pins the board declared interchangeable (swap groups, processor pin functions) `circuit.follow_swaps` first moves the role pads and the `REF.PAD` references of the declarations with their signals |
| Population | A part is fitted (`populated`) iff `population in (None, variant)` and it is not in `dnp` (set per board instance: DNP decided at packaging). Unfitted parts contribute no element; their pads stay as lands on their nets. `exclude_from_bom` and `hand_assembly` parts are fitted. `findings` evaluates a board with `Board.assemblies` in each variant (or in the one asked for); per row id the worst status counts |
| `Board.series(*refs)` | Stays what it is for `connect()`. In the graph a series part conducts through its device like any other; `graph.logical(net)` gives the nets joined through declared series parts. A series part without a device is a `link` of unknown resistance |
| Rails | Declared, never matched by name: `Net.rail` (its reference net is a ground), `Board.rail()`, nets on `PWR`/`GND` function pads, power-tree source and converter-output nets, and nets a declaration names as supply or return (`SUPPLY`, `RETURN` parameters, `spec.rail`; kept in `Spec.rails`, added by `Spec.netlist` and serialised with `circuit_netlist`, so a hand-built netlist states them itself). A net declared both ways is a ground |

Nodes are nets; an unbound pad is a private node `REF.PAD` (`graph.private`); in a system a node and a reference
carry the instance path (`A/panel/SCK`, `A/panel/Q1`). `Graph(netlist)` is one board. A system builds `Graph()`,
adds each instance with `graph.add(netlist, path)` and each mated contact pair with `graph.insert(Element(...),
*names)`; the names are what the element answers to in selectors besides its own ref and kind. The graph exposes
`netlists`, `parts` (pads as nodes), `devices`, `rails`, `nodes`, `private` and `elements`.

`Element(ref, kind, a, b, pads, value, tags, control)`: `ref` is the device (`REF`, or `REF.MEMBER` in an array);
`a`, `b` are nodes and `pads` the pad at each (a `D` runs from a to b; a `PORT` has b None); `value` holds the
numbers of the kind (`ohms` of an `R` and of a `SW` when on, `farads`, `vf`, the limits of a port); `tags` are
`body`, `junction`, `internal`, `pass`, `polarised`, `bidirectional` or a diode style; `control` of a `SW` is `{by:
vgs | vbe | manual | level, plus, minus, pads, ...}` with the controlling nodes and pads, the sign (+1: n-channel,
npn) and the thresholds the device states (`threshold`, `on`, `limit`).

| Element | Conducts at DC | Under a query |
|---|---|---|
| `R` | both ways | yes |
| `C` | no (both ways when `ac=True`) | no |
| `D` | anode to cathode; reverse only when `breakdown=True` (a bidirectional one: only then, both ways) | yes forward, no reverse |
| `SW` | both ways while on | `states={ref or kind: 'on' or 'off'}` (`closed`, `open` mean the same): yes or no; unstated: maybe |
| `PORT` | never passes; ends a path | - |
| `MATE` (system) | both ways, 0 Ω | yes |

A path is a list of steps `{ref, element, pad_in, pad_out, node_out, tags, maybe}`, with `ohms` in the step of an
`R`. `maybe` marks an element whose state the query does not state; the tag `breakdown` marks a diode crossed in
reverse. A path may start and end at a rail and never passes through one (otherwise every net meets every other
through ground); `blocks(via_rails=True)` (`no_path(..., via_rails=True)`) lets it pass through every supply rail,
never a ground, for back-feed from one rail to another across the rails between them. A supply contributes the body diode of its
power stage only when its model states `body_diode=True`; `kinds.idle_paths` names the diodes, and where an unstated one
would complete a path `blocks` returns unverified (`Graph._idle_gaps`), never pass. Rails that `MATE` elements join (a system: the grounds of mated boards) are one rail, `graph.group(node)`:
a path may pass between the members of its ends' groups, and an endpoint on one member is reached at any of them. `through=`, `only=`, `avoid=` and the keys of `states=` select elements by reference (`Q1`, an
array member `Q1.2`, a mate), by device kind (`resistor`, `nmos`) or by element kind (`R`, `D`, `SW`); a name that
matches nothing selects nothing. Primitives are methods of `Graph`; each returns a check `{what, status, ...}`
that goes into the row's evidence unchanged, with a `reason` sentence unless it passes and, when part data it
rests on is not verified, the claims under `unverified` (`[{ref, claim, reason}]`; a gap that is no claim, such as an
unstated value, has `ref`, `reason` and optionally `state`, the property to state). `settle(check, claims, gaps)`
downgrades any check by such items, and every package builds its checks with it:

| Primitive | Result |
|---|---|
| `terminal(ref, role)`, `pin('REF.ROLE')` | `pads` of the role (device model), their `node` and `net` (netlist; `net` is None for an unbound pad), the `word` for the role and the status of the `pads` claim for these pads. A pad number in place of a role needs no claim. Fails for a part that is not fitted, a role the device lacks, or pads of one role on different nets |
| `on_net(ref, role, net, *, label=None)` | Pass iff the role's node is `net` (`expected`); `net=None`: iff the pads are on no net. On failure `found_on_expected` and `found_pads` name the role of the same device that is on `net` (the exchanged terminal). `label` says what the net is to the caller ("the common node") |
| `among(ref, roles, net)` | Pass iff one of the roles is on `net`: the `on_net` check of that role. A failure says where each of them is |
| `meet(pins, *, apart=(), label='the common node')` | A list: one `on_net` check per role `REF.ROLE` against the node they have to share, which is where the first of them is that is on a net and on none of `apart`. Without such a node, one failing check. The one place where a node is taken from the wiring: the intent is a relation between roles, not a net |
| `unfitted(ref)` | Pass iff the part is on the board and not fitted (unpopulated in this variant, or DNP) |
| `conducts(a, b, *, states=None, through=None, only=None, avoid=(), directed=True, ac=False, max_ohm=None)` | Pass iff a path of `yes` elements carries current from node `a` to node `b`; the check holds the `path`. `through`: references or kinds the path contains in this order; `only`: nothing else; `avoid`: none of these; `directed=False`: either direction; `max_ohm`: bound on the sum of `R` on the path (`ohms`), unverified when it holds only if a part of unknown resistance is small. Where only switches of unstated state stand in the way, the failure holds that path |
| `blocks(a, b, *, states=None, through=None, avoid=(), directed=True, ac=False, breakdown=False)` | Pass iff no path of `yes` or `maybe` elements exists (`through`: only paths containing these parts count). On failure: the shortest such `path`, `maybe` elements marked |
| `cut(a, b, refs, *, states=None, directed=True, ac=False)` | Pass iff `conducts(a, b)` and `blocks(a, b, avoid=refs)`: every path runs through the named parts. Both checks are kept under `conducts` and `blocks` |
| `resistance(a, b, *, min_ohm=None, max_ohm=None)` | `ohms` of the network of `R` elements that joins two nodes, reduced exactly (series, parallel, bridges), and its `parts`. Fails without a resistor-only connection or outside the bounds; unverified, without a value, when a part of it has no known resistance |
| `reach(start, *, states=None, avoid=(), ac=False, breakdown=False, maybe=True, reverse=False)` | Not a check: the nodes current can reach from `start`, or with `reverse` the nodes it can reach `start` from |
| `logical(net)` | Not a check: the nets joined with `net` through declared series parts |
| `capacitance(a, b, *, min_farads=None, max_farads=None)` | The capacitors (device kind `capacitor`) directly between two nodes, in parallel: `farads`, `parts`, `values` per part. Fails without one or outside the bounds; unverified without a value |
| `load(node, *, stated=0.0)` | The capacitance an edge on the node charges, to any node: capacitors, a MOSFET gate (`qg` over the drive it is stated at, else `ciss`) and drain (`coss`), a diode junction (`cj`, not a body diode or a BJT junction), a port pin (`c_in`; not supply, ground, nc or contact ports), plus `stated`: `farads`, `values` per element. Unverified, without a sum, where an element there states none (the reason names the property and where to state it), where a fitted part with a pad there has no model, or where nothing is known at all |
| `pads_on(node)`, `ports_on(node)`, `role(element)`, `group(node)` | Not checks: `(ref, pad)` of fitted parts on a node; `(ref, port, limits)` of the device ports there; the role an element's first pad belongs to; the rails mated into one |
| `diverge(a, b)` (system) | The first mate at which what `a` reaches and what reaches `b` part: both contacts, expected and actual |
| `solve(mode)` (modes) | Voltage interval per node, current per element, or the reason no value exists |

`conducts` is "must conduct" and `blocks` is "cannot conduct": a switch whose state the contract does not state
helps neither. Body diodes are ordinary `D` elements tagged `body`, present in every state. `worst(checks)` gives
the status of a row, `describe(path)` a path in words ("Q2 body (pad 3 -> 2, CAP_MID), ...") and `placed(check)`
a terminal or `on_net` check ("Q1 drain (pad 3) is on GND, expected SRC_EN").

What a passing path check rests on, and so what can leave it unverified:

| Check | Rests on the `pads` claim of |
|---|---|
| `terminal`, `on_net` | The device, for the pads of the role |
| `conducts`, `resistance` | The parts on the path or in the network, for the pads used |
| `blocks` with `through` | The parts named |
| `blocks` without | Every fitted part with a pad on a node current can reach from `a` and a pad on a node from which it can reach `b`: one wrong pad map among them could join the two sides. A part of that set without a device model leaves the check unverified; a part whose device has ports only, or is symmetric, changes nothing |

A failed check stays failed whatever the evidence, with one exception: `conducts` and `cut` find no path and a part
they name has no device model. That is unverified, because nothing is known through such a part.

Under `through` a path is a simple path (no node twice): a loop beside the route does not count as passing through
its parts. Where the cheapest walk repeats a node, the simple paths are enumerated up to `graph.SEARCH_LIMIT`
steps; a search that exceeds it leaves the check unverified.

## 5. Contracts

```
e = board.expect
e.open_drain_pulldown(device='Q1', control=n['ID_N'], output=n['SRC_EN'], return_net=n['GND'], active_when='high')
e.bidirectional_isolation(devices=('Q2', 'Q3'), a=n['VBUS_A'], b=n['VBUS_B'], control=n['CAP_GATE'], common='source')
e.reverse_polarity(device='Q4', input=n['VIN'], output=n['VSYS'], return_net=n['GND'])
e.diode_orientation(device='D1', anode=n['SW_NODE'], cathode=n['12V'], reason='freewheel diode of the relay coil')
e.clamp(device='U_ESD', lines=(n['DP'], n['DM']), return_net=n['GND'], rail=None)   # rail=None: supply pad open
e.divider(top=n['VBAT'], tap=n['VBAT_SENSE'], bottom=n['GND'], ratio=0.5, tolerance=0.02)
e.series_element(a='U1.TX', b='J1.3', through=('R5',), min_ohm=22, max_ohm=47)
e.pull('U2.EN', to=n['GND'], max_ohm=10e3, cls=Hard, reason='switch off until driven')
e.pin_on('U5.scl', n['IMU_SCL'])                     # REF.ROLE rests on the pad map; REF.PAD needs no claim
e.path(n['VIN'], n['VSYS'], through=('Q4',))         # on=, off= state switches; avoid=, only=, max_ohm=
e.no_path(n['VSYS'], n['VIN'], off=('Q4',), through=('Q4',), id='circuit:no-path:backfeed')
e.not_fitted('R9', variants=('base',))               # variants=: asked of these population variants only
e.part_evidence('U5', claims=('pads',))              # class Unknown unless stated

@component('switched divider', terminals=dict(bat='cell', gnd='ground', enable='run rail', sense='ADC input'))
def switched_divider(c):
    ...
    c.expect.high_side_switch(device='Q', control='GATE', supply='bat', output='SW', active_when='low')
    c.expect.open_drain_pulldown(device='Q_DRV', control='enable', output='GATE', return_net='gnd', active_when='high')
    c.expect.pull('Q.g', to='bat', max_ohm=2e6, reason='gate follows the cell: off by default')
```

- A contract is a registered function with a parameter schema: `@contract('open_drain_pulldown',
  family='switching', params=dict(device=REF, control=NET, output=NET, return_net=RETURN, active_when=one_of('high',
  'low')))`, body `(graph, p) -> [checks]` (vocabulary: section 2; `RETURN` and `SUPPLY` nets become rails). A
  declaration gives the parameters in order or by name, then `id=`, `cls=`, `reason=`, and returns the id. `Expect`
  validates when the contract is declared (unknown part, net, parameter or choice: `DesignError`, as `Board._pin`
  does), stores `{id, contract, params, source}` under `circuit_contracts` (`params` complete, with defaults;
  `source` is `file.py:line` of the declaration) and registers the requirement. `PIN` parameters take `REF.ROLE`
  or `REF.PAD`; `REF` also `REF.MEMBER` of an array. Selectors (`through`, `avoid`, `on`, `off`) are parts.
- Id: `circuit:<contract>:<subject>`, dashes in the contract name; the subject is the value of the contract's
  subject parameter(s) joined by `+`: the device reference(s), the pin of a `pull`, the tap of a `divider`, the
  parts of a `series_element`, both nets of a `path` (`circuit:open-drain-pulldown:Q1`). `id=` overrides. In a
  component the subject is the board reference, which carries the instance name, so instances never collide.
  Modes: `circuit:mode:<mode>:<expectation>:<subject>`; clearance: `circuit:height:<region>`; systems:
  `system:<system>:<expectation>:<name>` (not board requirements).
- Class: `cls=Hard` by default; `part_evidence` and preconditions default to Unknown. A hard row that is
  unverified blocks, exactly as a failed one (`blocking_requirements`). A board that accepts an evidence gap for
  now says so with a class. There is no `accepted=`: a known conflict stays a failing row, and its class decides
  whether it blocks.
- Adoption: a new board revision declares its contracts in its source. An already routed board adopts them through
  overlay functions that call `board.device` and `board.expect.*` on the board `build()` returned (the hardware
  project's report tool or system definition applies them), so its `intent_json`, source hashes and routed outputs
  stay as they are. Its routed bundle was compiled before the declarations existed and its pads may have been
  swapped since, so the rows are evaluated with the declarations, devices and rails of the overlaid board on the
  wiring of that design: `findings(board, design=PATH)`, `report.collect(board, designs={name: PATH})`, `python -m
  pcbdc.circuit BOARD --design PATH` (`Netlist.with_wiring`, section 4). `Board.circuit_report()` stays the rows on
  the source netlist. The report names the wiring each board's rows used and what differs from the source.
- Row (`contracts.row`): status is the worst check. Evidence is `{board, variant, netlist: {stage, sha256},
  contract, family, source, expected: params, devices: {ref: {value, fitted, model: {kind, mpn, source, reviewed},
  claims}}, checks: [...], unverified: [{ref, claim, reason}]}`: `devices` holds every part the checks name, with
  the whole claims of its model, and `unverified` what this row actually rests on. pcbdc boards have no revision
  field: the board name and the netlist digest identify what was checked.
- Reason. Fail: the failing checks as sentences; two roles of one device found on each other's net are one
  sentence ("... are exchanged"), a path that must not exist is said with the switch states, the body diode when
  that is the whole path, and the direction that still holds. Unverified: per gap, what to supply or review
  (below). Pass: the notes, or the number of checks. A contract this pcbdc does not know is an unverified row.

The basic, passive, switching and protection contracts, in primitives (`dev` = device, body diode included in every path search). Each body first
checks the kind of the device model (`is_kind`) and goes on to roles only when that passes:

| Contract | Passes when |
|---|---|
| `open_drain_pulldown(device, control, output, return_net, active_when='high')`, `low_side_switch(load=)` | n-channel or npn for `active_when='high'`, p-type for `'low'`; `on_net` gate/control, drain/output, source/return (a p-type part: source on the output); `conducts(output, return, states={dev: on}, only=dev)`; `blocks(output, return, states={dev: off}, through=dev)` |
| `high_side_switch(device, control, supply, output, active_when='low')` | p-type for `'low'`, n-type for `'high'` (its gate drive above the supply is not checked); `on_net` gate/control, drain/output, source/supply (n-type: the reverse); `conducts(supply, output, on, only=dev)`; `blocks(supply, output, off, through=dev)`. The reverse body-diode path output→supply is recorded as a note, which is the reason of the passing row |
| `bidirectional_isolation(devices, a, b, control, common='source', avoid=())` | Two FETs of one channel type, the first on `a`; `meet` of the `common` roles apart from `a`, `b`; both gates on `control`; outer roles on `a`, `b`; `conducts(a, b, both on, only=devices)`; `blocks(a, b, both off)` and `blocks(b, a, both off)` on the whole graph (`avoid=` names a declared bypass) |
| `reverse_polarity(device, input, output, return_net, avoid=(), backfed=False, guard=None)` | p-channel FET in the supply line: `on_net` drain/input, source/output; `cut(input, output, dev, off)` (the body diode conducts forward, nothing else joins the two); `blocks(output, input, off, through=dev)`; gate `conducts` to `return_net` through resistors and links only. Or a series `diode`: anode/input, cathode/output, the same `cut` and `blocks`. `backfed=True` (a charger can hold the output up): a `guard` is required, a p-channel FET with `on_net` source/output and drain/the protected FET's gate; its drive is left to modes (`expect.off` of the device with the input reversed) |
| `diode_orientation(device, anode, cathode)` | `on_net(dev, a, anode)` and `on_net(dev, k, cathode)` (freewheel, LED, OR-ing and matrix diodes) |
| `clamp(device, lines, return_net, rail=None)` | `among(dev, I/O roles, line)` per line, ground roles on `return_net`, supply roles on `rail` or unconnected (`None`). Roles: an `ic` by port character; a `diode` cathode I/O, anode ground (bidirectional: either); an `array` its members together |
| `pull(pin, to, min_ohm, max_ohm)` | `resistance(node of the pin, to)` exists and is within the bounds |
| `series_element(a, b, through, min_ohm, max_ohm, avoid=())` | Pins `a`, `b`; `conducts(a, b, through=parts, only=parts)` (order as given); `blocks(a, b, avoid=parts)` (no second path); with bounds, `resistance(a, b)` within them |
| `divider(top, tap, bottom, ratio, tolerance=0.01)` | `resistance(tap, bottom) / (resistance(top, tap) + resistance(tap, bottom))` within the relative tolerance of `ratio` |
| `path`, `no_path`, `pin_on`, `not_fitted`, `part_evidence` | `conducts`, `blocks`, `on_net`, `unfitted` and the claim status (`claim`, said with `review`), for cases no named contract covers |

Diagnostics, as `tests/test_circuit_contracts.py` asserts them (`fitted` and `model` are present in each row):

```text
circuit:open-drain-pulldown:Q1  fail
  Q1 drain (pad 3) is on GND, expected SRC_EN; source (pad 2) is on SRC_EN, expected GND: drain and source are
  exchanged. With Q1 off, SRC_EN still conducts to GND through the body diode (Q1 pad 2 -> pad 3).
  checks: [{what: on_net, ref: Q1, role: d, word: drain, pads: ['3'], net: GND, expected: SRC_EN,
            found_on_expected: s, found_pads: ['2'], status: fail, reason: ...}, ...]
circuit:bidirectional-isolation:Q2+Q3  fail
  Q3 source (pad 2) is on VBUS_B, expected the common node CAP_MID; drain (pad 3) is on CAP_MID, expected VBUS_B:
  source and drain are exchanged. With both off, VBUS_A conducts to VBUS_B: Q2 body (pad 3 -> 2, CAP_MID), Q3 body
  (pad 3 -> 2, VBUS_B). Direction VBUS_B to VBUS_A is blocked.
circuit:part-evidence:U5  unverified
  U5: fitted IMU-V (C17496470); the model is claimed for it from IMU-16X data (register drivers; own datasheet not
  obtained). Open: pad map of pads 2, 3. Not checked for IMU-V: electrical, mechanical. Affects: circuit:pin-on:U5.sdo
```

An unverified row says what to supply or review:

| Gap | Row says |
|---|---|
| A part the contract names has no model | "Q7 has no device model: declare board.device('Q7', nmos(...))": the kind the contract needs, all of them where it accepts several ("declare board.device('U3', ic(...)) (or diode(...), array(...))" under `clamp`) |
| An unmodelled fitted part touches both sides of a `blocks` on the whole graph | "U3 is unmodelled and touches both sides (VBUS_A, VBUS_B): model it (board.device('U3', ic(...))) or name it in avoid=" |
| No fitted identity; no evidence | "Q4: no fitted part declared: state it with board.sourcing('Q4', manufacturer=..., mpn=...)"; "Q2: the device model has no evidence: give the device evidence=Evidence(...) for the part fitted" |
| Another part fitted | "U5: fitted OTHER; evidence is for IMU-16X, IMU-V: re-review pads, electrical, mechanical, or claim the model for the fitted part with evidence.also(...)" |
| Open pads, unchecked claim, unreviewed evidence | The claim's reason (section 3), which names the pads and the source |
| A value | "R5: resistance is not known: state ohms= in its device model" (the gap names the property, `state`) |
| A limit the further families or a mode need | The gap's own sentence, which names the part, the property and where to state it ("U7.rx: vih is not stated: give the port vih= ..."); listed under that part in the baseline |

The `blocks` rule on unmodelled parts is the one of section 4, unchanged. On the fixture four unmodelled parts
(processor, load switch, two connectors) leave no row unverified, because none has pads on both sides of a query.
A part that does must be modelled or avoided: a power-path IC between the two nets, or a processor that senses both
through dividers (a divider tap is on its net's side). `ic(ports)` without `passes` is enough to say that it does
not conduct.

The further families (M = would need `modes`; rows marked "not built" are designs that do not exist yet):

| Family | Contract | Passes when | Built |
|---|---|---|---|
| switching | `load_switch` | `high_side_switch` and the gate bias gives the stated default state in each mode | not built (M) |
| switching | `ideal_diode(device, input, output, control=None)`, `supply_or(sources, devices, output, avoid=())` | A diode, or a FET along its body diode (p: drain on input; n: source on input; gate on `control`): off, `conducts(input, output, only=dev)` and `blocks(output, input, through=dev)`. `supply_or`: that per source and its device, and with all off `blocks` between every two sources on the whole graph | yes |
| switching | `level_shifter(device, low, high, low_rail, high_rail)` (single FET) | n-channel; gate on the low rail, source on the low side, drain on the high side; `resistance` from each side to its own rail; off, `conducts(low, high, only=dev)` (body diode) and `blocks(high, low, through=dev)` | yes |
| protection | `flyback(device, load, supply, switched)` | Diode cathode on `supply`, anode on `switched`; one of the named load pads (`load=('K1.1', 'K1.2')`) on each of the two nets (`among`); `conducts(switched, supply, only=dev)` | yes |
| protection | `polarised_capacitor` | + role on the higher rail in every mode; `v_rated` at least rail maximum over the derating | not built (M) |
| protection | `clamp_rating(device, line, v_max, protects=())` | A pad of the diode on `line`; its stand-off `v_r` at least `v_max` (the highest voltage the line carries, stated in the declaration); its `v_clamp` at most `abs_max` of each port in `protects` (device `tvs(...)`) | yes |
| passive | `led_current` | Current through LED and resistor within `i_f` and the stated range, at the Vf range | not built (M) |
| passive | `rc_time(node, charge, return_net, min_s=None, max_s=None)` | `resistance(node, charge)` times the capacitors between `node` and `return_net` within the range, at nominal values. Its modal form, with thresholds, corners and every capacitance on the net, is `m.expect.settles`, `rise`, `fall` (section 7) | yes |
| passive | `feedback_voltage(device, output, return_net, volts, tolerance=0.02)` | `regulator(ports, feedback=, vref=)`: `vref · (1 + resistance(output, fb) / resistance(fb, return))` is `volts` within the tolerance | yes |
| passive | `termination(driver, receiver, through, min_ohm, max_ohm)` | `series_element(driver, receiver, through)` within the range, and nothing but the driver and the first resistor on the driver's net | yes |
| passive | `crystal_load(device, return_net, stray, tolerance=0.1)` | `crystal(a, b, c_load=)`: a capacitor from each pad to `return_net`; their series value plus `stray` (stated in the declaration) is `c_load` within the tolerance | yes |
| power | `decoupled(device, min_farads=None, max_farads=None)` | Each supply port of the ic or regulator has capacitors (device kind `capacitor`) in range directly between the net of its pads and the net of a ground port of the same device; a capacitor from that rail to another net does not count and is named. Fails for a supply pad that is unconnected or on the device's ground, or a device whose ground pads are on no net. The check gives `count` and `values` (distance stays `Board.decouple`) | yes |
| logic | `strap`, `default_level` | `pull` exists and the node level in the named mode is beyond VIH or VIL of the port | not built (M) |
| logic | `levels(net, v_max, ports=None)` | Static, from port limits in volts at the pad: for every driver and receiver among the ports on the net (or `ports`), VOH minimum at least VIH, VOL maximum at most VIL (open drain: low only); every port's `abs_max` at least `v_max`, the highest voltage on the net, stated in the declaration (rails carry no voltage outside modes). An unmodelled part on the net is unverified | yes |
| logic | `i2c_bus(sda, scl, rail, volts, min_ohm=1e3, max_ohm=10e3)` | Per line: `resistance(line, rail)` in range, no resistor path to another supply rail, no push-pull port, every port's `abs_max` at least `volts` (the rail's maximum). An unmodelled part on the bus is unverified | yes |
| logic | `single_driver`, `contention_bounded` | At most one enabled push-pull driver per mode, or the contention current within the drivers' limits | not built (M) |
| logic | `no_floating_input` | Every `input` port has a driver or a pull in every mode | not built (M) |
| access | `test_access(net)` | A contact of a fitted `connector` (a test point is `connector((1,))`) is on the net or on one joined with it through series parts, resting on the connector's pad map (a one-pad test point needs no claim); an unmodelled part there is unverified | yes |
| interconnect | `connects`, `pin_map`, `not_fed`, `isolated` | Section 6 (system expectations, not registered contracts) | yes (system) |
| interconnect | `pair_polarity` | P and N of a differential pair arrive on P and N across every mate | yes (system) |
| interconnect | `scan_map`, `encoder_map` (`scan_matrix`, `encoder` extensions; rows `circuit:scan-map:`, `circuit:encoder-map:`) | The derived control map equals the independently stated one | yes (system); `shift_map` not built |
| mechanical | `height` (`board.circuit.clearance`) | Section 8 | yes |

## 6. Systems: several boards

Files: `system.py`, `kinds.py` (`shift_register`, `encoder`); tests `tests/test_circuit_system.py` on
`circuit_system_fixture.py`.

```
from pcbdc.circuit.system import System, straight, reversed_, mapping, facing

unit = System('unit')
main = unit.board('main', 'main_fixture')                       # a Board, a board module, a Netlist or a compiled design
panel = unit.board('panel', 'panel_fixture')
left = unit.board('left', 'daughter_fixture')
right = unit.board('right', 'daughter_fixture', rotated=180)              # dnp=('U_SENSE',) would leave it unfitted
unit.cable('ffc', main['J_PANEL'], panel['J_MAIN'], reversed_(10))        # same-side FFC: contact n meets 11 - n
unit.joint('left-joints', {panel.pad(f'J_L{k}.1'): left.pad(f'J_S{k}.1') for k in range(1, 8)})
unit.joint('right-joints', [panel.pad(f'J_R{k}.1') for k in range(1, 8)],          # each side in its own order:
           [right.pad(f'J_S{k}.1') for k in range(1, 8)])                          # paired by orientation

pair = System('pair')
a, b = pair.unit('A', unit), pair.unit('B', unit)
pair.mate('dock', a['right']['J_DOCK'], b['left']['J_DOCK'], reversed_(5))

pair.expect.connects('link-a-to-b', a['main'].pin('U1.TX1'), b['main'].pin('U1.RX0'), max_ohm=100, through=a['right']['R_OUT'])
unit.expect.pin_map('panel-cable', {main.net('SCK'): panel.net('SCK'), main.net('LOAD_N'): panel.net('LOAD_N')})
unit.expect.not_fed('right-sensor-off', right.pin('U_SENSE.vdd'), right.pin('U_SENSE.sdo'))
unit.expect.isolated('link-lines', panel.net('TX'), panel.net('RX'))
unit.expect.pair_polarity('usb', (main.net('DP'), main.net('DN')), (panel.net('DP'), panel.net('DN')))
```

- `System.board(name, source, *, variant=None, dnp=(), rotated=0, mirrored=False, design=None, build_args=None)`: an
  instance is a board's netlist under a name. `source` is a Board, a board module of the active project (its name
  or the module; `build(**build_args)`), a `Netlist`, or a compiled design (dict, design.json, bundle directory);
  `design=` puts a Board's declarations on the wiring of its routed design (`Netlist.with_wiring`). `System.unit(name,
  system, rotated=, mirrored=)` nests a copy of a system. Both return an `Instance`: `inst['J1']`/`part`/`parts`,
  `pin('U1.TX')`, `pins(ref, *roles)`, `pad('J1.1')`, `net('SCK')`, and `unit['panel']` for a board inside a unit.
  They give the names of the joined graph (`A/panel/U1.TX`), checked against the instance's netlist when written.
- The joined graph is every instance under its path (`Graph.add`) plus one `MATE` element per mated contact pair;
  nothing else. `system.graph()` returns it, and is the hook for modes and any later evaluator: a `MATE` has
  the mate's path as `ref` (`A/ffc`; it also answers to `ffc` in `through=`, `avoid=`), and `value = {kind, a, b}`
  with each end `{ref, contact, word: contact | pad, pads, node}`. A System is also a declaration scope like a
  board's `Spec` (`ref`, `pin`, `net`, `rail`, `declare`): `system.NAME(...)` calls the `spec.extension` NAME,
  `system.expect.CONTRACT(...)` declares a registered contract in system names, and `findings()` runs the
  registered evaluator of each key on the joined graph. An id `circuit:REST` becomes `system:<system>:REST`.
  A system evaluates its own declarations only; those of a nested unit are the unit's rows.
- `mate` and `cable` take two connector parts (device kind `connector`) and a contact map: `straight(n)`,
  `reversed_(n)`, `mapping({1: 3, ...})` or `facing(n, flip=False)`. `joint` takes `{pad: pad}`, or two pad lists
  that are paired like `facing`; `joint(name, pads, to, stated={pad: pad})` makes the stated pairs and compares them
  with the facing pairs, so a wrong instance orientation fails the joint's row as it fails a mate's. Orientation is one-dimensional: a connector's `order` (a joint's list) runs along
  its board's axis; an instance that is `rotated=180` or `mirrored` (not both; a unit's turn applies to its
  boards) has that axis against the system's; contacts at the same place meet, and `flip` is a cable that reverses.
  `facing` derives the map, so turning an instance changes the pairing. A stated map of a `mate` is compared with
  the derived one in the row `system:<system>:mate:<name>` (a cable decides its own map and is not compared); that
  row also fails for a contact that does not exist and is unverified on a connector's unreviewed pad map.
  Maps from pad coordinates are not built.
- End-to-end expectations (`system.expect`, rows `system:<system>:<expectation>:<name>`, Hard unless `cls=`) name
  endpoints, pins or nets, and never a mate or contact, so they are independent of every map on the way:

| Expectation | Passes when |
|---|---|
| `connects(name, a, b, max_ohm=None, through=())` | `conducts` either way across mates, links and resistors, within `max_ohm`, through the named series parts. It rests on the pad maps of the connectors crossed (`mates` in the check). A supply or ground endpoint is the rail mates join it into (`graph.group`, section 4) |
| `pin_map(name, {a: b, ...})` | each pair connects |
| `isolated(name, a, b)` | `blocks` both ways |
| `pair_polarity(name, (p, n), (p, n))` | P connects to P and N to N; "P and N arrive exchanged" when each reaches the other |
| `not_fed(name, *pins)` | no certain or possible DC path from a supply rail or from a driver port (`push_pull`, `open_drain`, `tristate`) of another part, anywhere in the system, to the pin. Ground does not feed. Unverified while an unmodelled part that can conduct (pads on two nodes or more) touches what reaches the pin |

- `diverge(graph, a, b)` says where a failed connection parts. A mate that the two sides arrive at from its two
  ends, on different contacts, is where an exchange explains the failure:

```text
system:pair:connects:link-a-to-b  fail
  A/main/U1 TX1 (pad 10) does not reach B/main/U1 RX0 (pad 9): A/panel/J_R5 pad 1 (A/panel/LINK1_TX) meets
  A/right/J_S5 pad 1 (A/right/SENSE_SDO) through A/right-joints; B/main/U1 RX0 (pad 9) is reached from
  A/right/J_S3 pad 1 (A/right/TX_L), which meets A/panel/J_R3 pad 1 (not connected).
```

  The check holds the same under `diverge`: `[{mate, kind, arrives, meets, expected, expected_from}]`. Where the
  wrong contact carries a twin line that runs on through further mates (TX beside RX), several mates qualify and
  connectivity cannot tell them apart; the row lists all, nearest to `a` first, and says so. A `pin_map` across
  one mate is then the row that names it. Without such a mate the row says how far each side is carried ("...
  nothing joins the two on B/left").
- Row evidence is that of section 5, with `instances: {path: {board, variant, netlist: {stage, sha256}}}`, `system`,
  `expectation`, `name`, `source`, `expected` and, under `devices`, the fitted parts on the path and the connectors.
  `System.findings()` makes a system a subject of `report.collect`, `flips` and `python -m pcbdc.circuit --system`
  (`[*pair.boards(), unit, pair]`); the report sections `mates` (every contact pair) and `maps` come with it.
- Mutations (`system.py`; each gives a changed copy, a name is a path `A/ffc` or its end `ffc`): `reverse_map(mate)`,
  `move_joint(mate, a, b)`, `reorient(instance, rotated=, mirrored=)` and `on(instance, netlist mutation)` for the
  mutations of `testing.py` on one board. `testing.flips` takes a system as it is.
- Control maps (`circuit/system.py`) are extensions, so a board has them too (`board.circuit.scan_matrix`). They are
  traced on the graph and compared with a map stated separately:

```
unit.scan_matrix('keys', switches=panel.parts(*SWITCHES), drive=main.pins('U1', 'ROW0', 'ROW1', 'ROW2'),
                 sense=unit.shift_register(panel['U_SR1'], panel['U_SR2'], out=main.pin('U1.MISO')),
                 diode='drive-to-switch', expect={f'SW{r}{c}': (r, c) for r in range(3) for c in range(8)})
unit.encoder('enc1', panel['ENC1'], a=main.pin('U1.GP4'), b=main.pin('U1.GP5'), push=main.pin('U1.GP6'), common=panel.net('GND'))
unit.export_maps(directory)        # <system>-control-map.json (schema pcbdc-control-map/1) and .h
```

  `scan-map:<name>`: each switch (kind `switch`) is closed alone, all others open, and must join one drive line to
  one sense line; `expect` states control -> (drive index, sense index or bit read). `sense` is a list of pins or
  `shift_register(*parts, out=)`: which register is read first comes from the wiring (serial output to `out`, the
  next one to its serial input), the bit order from the device model `shift_register(inputs, q=, ser=, ...)` of
  `kinds.py`, whose `inputs` are listed in the order they appear at `q`. `diode=` (`drive-to-switch`,
  `switch-to-drive`) requires a diode in that direction on every switch path; `axes=` (default `('row', 'column')`)
  names the drive and sense lines in diagnostics. `encoder-map:<name>`: the phases A, B
  and the push switch of an `encoder(a, b, c, push=)` device reach the stated pins, the common contact `common`.
  Each map rests on the `pads` claim of every device whose roles it uses: the encoder for the pads of its phases
  (and common), the switches, diodes and registers on each traced path and the registers' inputs and `q`.
  `shift_register` pins `q`, `ser`, `clk`, `load`, `vcc`, `gnd` are pads or `port(...)` as for `ic`, so a register
  carries its limits (`q=port(9, 'push_pull', voh=(4.4, 0.004), supply='vcc')`) into modes and the logic contracts.
  Failures name the controls: "SW02 and SW03, SW12 and SW13 are exchanged: column 2 ↔ 3", "SW13 conducts from
  column 3 to row 1 only: its diode is reversed (panel/D13)", "panel/ENC1 A and B are exchanged: ...". The export
  holds the netlist digest of every instance and, per entry, the control, drive index and pad, the bit, byte and bit
  in the byte read, and the pad it is read at; the header has one X-macro list per matrix. A map whose row does
  not pass is not exported. Not built: a `shift_map` of register inputs outside a matrix, and the pin-plan function
  of each pad in the export.

## 7. Operating modes

Files: `circuit/modes.py`, `circuit/solve.py`; tests `tests/test_circuit_modes.py` on
`tests/project/designs/circuit_mode_fixture.py`.

```
m = board.circuit.mode('reset', reason='processor in reset, pins released')       # in a component: c.circuit.mode
m.rail(n['3V3'], 3.3, tol=0.05)                       # relative tolerance; the net becomes a rail of the board
m.rail(n['GND'], 0)
m.release('U1.GP7')                                   # high-Z: leakage bound from the port, and its internal pull
m.drive('U_TCPC.ID', 'high')                          # push-pull, tristate or open-drain port in a stated state
m.state('SW1', 'open')                                # open, closed, on, off: a switch, or a transistor not to be solved
m.assume('firmware', 'grant line is not driven before the controller reports attach')
m.expect.level(n['SRC_EN'], below='vil', of='U_SW.EN')   # above=, below=: volts, or 'vih' / 'vil' of the port `of`
m.expect.margin('U1.MISO', low=0.2, high=0.4)         # volts beyond VIL or VIH of the receiver (one given: that level)
m.expect.contention(n['MISO'], max_ma=4)
m.expect.current('D1', min_ma=1, max_ma=5)            # magnitude through a part (a transistor: drain, collector)
m.expect.on('Q1'); m.expect.off('Q2')                 # the solved state of a transistor or switch at every corner
m.expect.ratings('Q1')                                # |Vgs|, |Vds| within vgs_max, vds_max at every corner

m.rail('U_MOD.3V3', 3.3, tol=0.05)                    # a pin: the level of a supply pad without a net (below)
m.capacitance(n['SDA_5V'], 100e-12)                   # traces, a cable: capacitance no part states
m.expect.rise(n['SDA_5V'], within_s=0.3e-6, to='vih', of='U2.sda')      # from start= (default: the lowest rail)
m.expect.fall(n['RESET_N'], within_s=1e-3, to=0.8)                      # from start= (default: the highest rail)
m.expect.settles(n['EN_N'], within_s=20e-6, to=4.4, after=on)          # from where the net stands in mode `on`
```

- Condition methods return the mode; an expectation takes `id=`, `cls=` (default hard), `reason=` and returns its
  id `circuit:mode:<mode>:<expectation>:<subject>` (subject: the net, pin or part). Each expectation is one
  declaration `{id, expect, params, source, mode: {name, reason, rails {net: [volts, tol]}, ports {pin: high | low |
  released}, states {ref: on | off}, assumptions}}` under `intent['circuit_modes']` and one requirement
  (`check='netlist'`). The conditions are held by reference until the intent is serialised (so they may follow the
  expectations) and are repeated in each declaration afterwards: a row is evaluated from its own item alone.
- Hosting without a `Board`: `modes.mode(scope, name, reason='')` is the function behind `board.circuit.mode`, for
  any scope that offers `ref`, `pin`, `net`, `rail(net, kind)` and `declare(key, id, cls, text, **item)` (it must
  keep the item's values as given); `modes.evaluate(graph, items)` gives the rows of such items on any `Graph`. A
  system translates names to those of its joined graph (`A/panel/SCK`, `A/main/U1.MISO`), keeps the items and calls
  `evaluate(joined graph, items)`; mates are 0 Ω branches (`tests/test_circuit_modes.py: Joined`).
- A rail may name a pin, `REF.ROLE` or `REF.PAD`, in place of a net: the mode then states the level of that pad's
  node, in this mode only (the net is not made a rail of the board). That is the supply a part makes itself on a
  pad the board leaves without a net, such as a module's 3V3 regulator output: its private node `REF.PAD` is what
  the module's ports' `supply=` resolves to, so their levels and drive solve. Stated by role, the rows rest on the
  pads claim of that role; a system names it `PATH/REF.PAD`. Before, both scopes refused the name (`unknown net`).
- `solve.solve(graph, mode, nodes=(), refs=(), strong=False, thevenin=False)` is the primitive (a function beside `Graph`, whose
  linear algebra, `graph.solve_linear`, it shares with `resistance`): voltage interval per node, current interval
  per element, the states seen, or the gaps that say why no value exists. A gap for a property the model does not
  state carries the part's `ref`, so the baseline row lists it.

| Modelled | As |
|---|---|
| Rail | Ideal source, nominal and both tolerance ends. A board rail the cut meets without a voltage in the mode is a gap |
| Driving port | Ideal source behind a series resistance from the limits: (VDD − VOH) / I_OH to its supply port, VOL / I_OL to its ground port (0 V when the model has none), VDD the nominal rail. This is the weakest driver the data allows, which levels and margins use. With `strong=True` (contention) a port that states `i_short` is the strongest instead: VDD at its low end / `i_short`, at most the weak value; `ports[label]['bound']` says which was used |
| Released or input port | Leakage of both signs up to `leak_ua` (the ports at one node together are one quantity), plus a declared internal pull `pull=('up' or 'down', ohms)`. A push-pull, tristate or open-drain port the mode does not state is a gap; open-drain driven high is released; supply, ground, nc and contact ports are open |
| Resistor, link, mate | Linear; `tol` gives both ends, without it the nominal value alone (the value is a board fact, the tolerance part data under the `electrical` claim). 0 Ω, a mate, a closed contact and a conducting junction are 1 mΩ, so every branch has a resistance and plain nodal analysis suffices. A capacitor is open |
| Diode | Off, or on at a forward voltage, solved at both ends of `vf`; `vf` is needed only where it is forward biased. Reverse voltage reaching `vz` is a gap (breakdown is not solved) |
| MOSFET | Off at Vgs below the threshold minimum (body diode remains, `body_vf`); on as `rds_on` at Vgs at or beyond `vgs_on`; between: unverified |
| BJT | Junction as a diode at `vbe`; while it conducts the collector path is `vce_sat`, and must be saturated (collector current within `hfe_min` times base current), else unverified |
| Manual switch; switch inside an ic (`passes` with control) | `m.state`, else the switch's `default`; an internal switch must be stated (its control level is not solved) |
| `vih`, `vil` | Volts, or a share of the port's supply in the same corner: `'0.7*vdd'` |

The solver (`solve.py`, pure Python, no dependency) cuts the sub-circuit that reaches the queried nodes without
passing a rail of the mode (through resistors, diodes, switches not stated off and mates, and on to the control
nodes of transistors), assumes junction and channel states, solves the nodal equations by elimination and
corrects the states until they agree with the voltages (at most 30 rounds per corner). Corners: the nominal one,
then every combination of the two ends of each quantity with a spread (rail tolerance, resistor tolerance, `vf`
range, leakage sign per node). For fixed states a node voltage is monotonic in each quantity, so these corners hold
its extremes. More than 12 such quantities (4096 corners) in one cut is unverified, with the count; nothing is
sampled. Results are intervals over the solved corners; thresholds that depend on the supply are compared corner by
corner. An unmodelled fitted part on a node of the cut, the pad maps of the elements used and the `electrical`
claim of every limit read are what a row rests on; a part that cannot conduct (one pad, or all its pads on one node:
a test point, a land, a mounting pad; `Graph.inert`) needs no model.

Edge times (`settles`, `rise`, `fall`; rows `circuit:mode:<mode>:<expectation>:<net>`) are a first-order RC
estimate on the same solution, and every such row says so: no Miller plateau unless `qg` is given, no
transmission-line effects. In each solved corner of the mode (`solve(..., thevenin=True)`) the net settles at V_end
and sees R_th, the resistance of the corner's settled network with every rail, source and leakage at zero (a
driving port is its weakest resistance, so the estimate is the slow side). C is `graph.load(net)` (section 4) plus
the mode's `m.capacitance`. The time to cross the threshold is R_th · C · ln((V_end − V_start) / (V_end − V_th)),
the worst over the corners, with V_th per corner (`'vih'`, `'vil'` of the port `of`, a share of its supply, or
volts). V_start: `settles` takes the net's level in the mode `after` (the lowest end when rising, the highest when
falling: the far side), solved there with its own gaps; `rise` and `fall` take `start=` or the lowest / highest rail
end of the mode. A net that settles short of the threshold fails ("never above"); a start beyond it takes 0 s. A
missing capacitance or limit is unverified and names the property (`Q2 gate: ciss is not stated: state ciss= or
qg=(coulombs, at volts)`, `U2.in: c_in is not stated`). `rc_time` is the static form (nominal resistance from the
net to its charge rail times the capacitors to return, no mode); both report through `contracts.bounded`.

| Outcome | When |
|---|---|
| fail | A level, margin, current or state is outside its bound at some solved corner; or a queried node, or a node that controls a transistor of the cut, has no resistive path to a rail or driver (floating): a removed bias resistor fails although every terminal contract passes; or a pin the mode names is not there |
| unverified | Vgs between threshold minimum and `vgs_on`; a limit the computation needs is missing or its `electrical` claim is not verified; an output port, internal switch or rail the mode does not state; the states do not settle; too many corners. Each names the part, the property and the remedy. A corner that fails outranks a corner without solution |
| recorded | `m.assume(...)`: one row per mode, `circuit:mode:<mode>:preconditions` (in a component `circuit:mode:<mode>:preconditions:<instance>`), class Unknown, status unverified, listing the preconditions hardware cannot show |

Margin: `VIL max − V` and `V − VIH min` at the receiver's supply, the worst over the corners. Contention: the
largest current a driver in the cut sources or sinks while drivers of opposite level reach the net, against
`max_ma`, and each driver's current against its `i_max` when stated; the voltage every released port sees
meanwhile is reported. It is solved with every driver as strong as its limits allow, so that the figure is an upper
bound. A driver that states only `voh`/`vol` is taken at its weakest, and the figure is then a lower bound: above the
limit the row fails (even the lower bound exceeds it), within it the row is unverified and asks for `i_short` of
that port (the evidence says which drivers were `strongest` or `weakest` under `bound`). Two drivers joined through 2.2 kΩ pass; the same netlist with 0 Ω fails on current and on
the receiver level, though connectivity is unchanged. Rails that mates join are one rail: a voltage stated for one
member holds for all. Row evidence (`contracts.row`): `mode`, `expectation`,
`conditions`, `expected`, `source`, and in the first check the value judged, `limits [{ref, property, of, value}]`
(their source and review state are under `devices`) and `solved {corners, volts, milliamps, states, ports}`. The
report section `modes` lists mode, expectation, row, status and solved value.

## 8. Height against clearance regions

```
board.circuit.clearance('display-strip', rect=(52, 15.3, 78, 19), side='F', max_height_mm=0.8,
                        reason='parts under the cover glass', allow={'J1': 1.0})
```

Files: `circuit/clearance.py`; tests `tests/test_circuit_clearance.py` on `circuit_clearance_fixture.py`.
`board.circuit.clearance(region, *, rect=(x1, y1, x2, y2) or polygon=, side='F' | 'B' | 'both', max_height_mm, reason,
allow=None, cls='hard')` records an `Exclusion(kind='enclosure', maximum_height_mm=...)` (`physical.py`; compiled as
`exclusions[].height_nm` and read by nothing else: the placer acts on kind `component` only) and one requirement
`circuit:height:<region>`, stored under `circuit_clearances` as `{id, region, polygon, side, max_height_mm, allow}`.

- Parts asked: every fitted part on that side whose outline can lie in the region, edge included. The position is
  the netlist's `box` (section 4): the point of an `At`, the bounds of a placement domain (source: `InRegion`,
  `OnSegment`; compiled: the fixed, region, segment and edge domains), or nothing (`Near`, a source `AlongEdge`), in
  which case the part can be anywhere and is asked. A compiled design gives the pose of a fixed part, and a placed
  design is one whose placement run pinned the poses (`compile_design(poses=)`, `Board.pin_poses`), so each placed
  part is fixed there; the domain of the others. Around the position lies the outline (`Netlist` part `body`): the
  declared package body (`Board.geometry`), else, on a compiled design, the bounding box of the footprint's
  courtyard; taken at every rotation the placement allows (`rotations`: exact at right angles, the circumscribed
  circle otherwise or when unknown) and, on the back, mirrored either way. Without an outline the origin alone is
  compared. Each check states which was used (`extent`: `package body`, `courtyard` or `origin`), and so does the
  reason ("at (56, 13.8), body from its courtyard").
- Height: the maximum of the device's `height_mm=(nominal, max)` when its `mechanical` claim is verified for the
  part fitted; else `PackageGeometry.height_mm` (`Board.geometry`, which carries a `source`); else the device's
  height on its unverified claim. Against `allow[ref]` if stated, else `max_height_mm`.
- Outcome per part, one check `{what: height, ref, region, side, placement, extent, height_mm, source, limit_mm,
  allowed, excess_mm}`: over the limit fails whatever the evidence ("U_KSR (SR-1, at (60, 17), origin only) is 1 mm
  high (device model): 0.2 mm over the 0.8 mm of display-strip"), and stays in the report until the region, the part
  or a stated `allow` changes; no height is unverified (a gap of that part, in the baseline) and says what to supply (`height_mm=` with mechanical evidence, or
  `board.geometry`); a height on an unverified mechanical claim is unverified by that claim. A region no part can
  lie in passes with a note.
- Report section `clearances`: every part in each region with placement, extent, height, where the height is
  stated, limit, excess and status. Mutations (`clearance.move(ref, x, y, rotation=0)`, `to_side(ref, side)`,
  `package(ref, height_mm)`; a device height with `testing.model`) act on the netlist like the others.
- Limits: the outline is a bounding box (of the body or courtyard), not the body polygon; a source netlist knows no
  courtyard, so a part without `Board.geometry` is compared by its origin until the design is compiled; a
  through-hole part counts on its own side only.

## 9. What-if part substitution

Files: `circuit/options.py`; tests `tests/test_circuit_whatif.py`. Stock decides parts often; the question is what
changes if another part is fitted at named references, with the board as it is:

```
from pcbdc.circuit.options import Substitute, substitute
OTHER_FET = Substitute(nmos(g=1, s=2, d=3, ..., ciss=..., evidence=EV_OTHER), footprint='Package_TO_SOT_SMD:SOT-23')
rows = findings(board, substitute={'Q1': OTHER_FET, 'Q2': OTHER_FET})       # a Part, a Device or a Substitute
data = report.write(board, 'docs', substitute={'Q1': OTHER_FET})          # leads with the rows that change
unit_after = substitute({'main/Q1': OTHER_FET})(unit)                     # a System: a changed copy
flips(self, build, substitute({'Q2': BIG_CISS}), 'circuit:mode:off:settles:EN_N', to='fail', also=('circuit:substitute:Q2',))
```

```text
python -m pcbdc.circuit main_board --design PATH --parts circuit.parts:BY_NAME --substitute Q1=OTHER_FET --substitute Q2=OTHER_FET
```

- `Substitute(device, *, mpn=None, lcsc=None, manufacturer=None, footprint=None, value=None)`: the device model with
  its evidence and the fitted identity (default: the evidence's manufacturer, MPN, first LCSC code); `footprint` is
  compared with the board's land pattern; `value` replaces the part value (it sets a resistor's default ohms),
  default the board's. A `Part` of the library gives its device (or its kind's default), footprint and value; a
  `Device` alone gives no footprint.
- `substitute(table)` returns a `Substitution`, a mutation in the sense of section 13: called on a `Netlist` or a
  `System` it gives a changed copy in which each named reference has the substitute's device and fitted identity
  (`fitted.origin = 'substitute'`); any other row source is returned as it is. A key is `REF`, `BOARD/REF` or
  `PATH/REF` (an instance path, matched from its end like the system mutations); two keys on one part are an
  error, and so is a key that names no part (`check`, run by `findings` and `collect`). Nothing else changes, so a
  different pinout fails the `on_net` rows that rest on it, different limits reach every mode, a different height
  the clearance rows and different evidence the claims; nothing is re-derived for the substitute.
- Each substitution adds one row `circuit:substitute:<REF>` (in a system `system:<system>:substitute:<PATH/REF>`,
  class Hard): the substitute's footprint against the board's (fail when it differs; unverified when the substitute
  states none, naming its package), and pads of its device that the land pattern lacks (fail). The items travel
  with the netlist (`Netlist.declarations`, which `evaluate` adds to the intent), and in a system with the system's
  declarations, so the row exists wherever the substituted netlist is evaluated.
- `findings(..., substitute=)` and `netlists(..., substitute=)` evaluate with it; `report.collect(..., substitute=)`
  evaluates every subject twice, as fitted and substituted, reports the substituted one and adds `substitution`:
  the parts and `options.compare(before, after)`, every row whose status or figures differ (`figures`: each check's
  `value`, else its ohms, farads, seconds, height or margins), a row on one side only being `absent` on the other.
  Markdown puts that section first, after the counts: one table of parts, one of changes (row, before, after,
  reason).
- CLI: `--parts MODULE[:TABLE]` names where `--substitute REF=NAME` looks NAME up: TABLE of a project module (else
  an importable module, such as a project's own `circuit.parts` run from its root), a dict or a function of the
  name, or without TABLE the module's attribute NAME.

## 10. Build options

Files: `circuit/options.py`, `kinds.py` (`jumper`, `land`); tests `tests/test_circuit_options.py`. A board is often
delivered in one state and configured by hand: solder bridges closed or cut, links and DIP switches set, parts
soldered to lands. `board.circuit.option(name, *, closed=, open=, fit=, unfit=, attach=, variant=, forbidden=)`
declares one configuration (in a system, `system.option` in `PATH/REF` names; `system.board(..., option=)` puts an
instance in a board's option). `jumper(default=)` models a manual link in one certain state (a bridge closed in
copper is `default='closed'`); `land(*pads)` an empty footprint that conducts nothing.

- Evaluation: `evaluate(netlist, intent)` configures a copy of the netlist per option (`configure`: jumper states,
  `populated`, attached parts with their device and fitted identity `origin='attached'`), runs every evaluator on
  each (`in_option`) and combines per id the worst row of the options that are not forbidden (`combine`). It composes
  with population variants (each variant's netlist is configured; an option with `variant=` only in that one) and
  with `substitute=` (the substituted netlist is configured).
- Scope: `options=` on a contract (`board.expect.X(..., options=)`), a mode or an expectation; the item stores
  `options`, `in_option` leaves it out elsewhere, and one scoped to an undeclared option fails.
- Rows: `circuit:option:<name>` on the option's own fit; a forbidden option's row is its hazard (unverified, class
  Unknown) and lists what fails when it is built; `circuit:exclusive:<a+b>` fails for an option that is not
  forbidden and meets two of its conditions. `options.sweep` evaluates every combination of a small group.
- Report: `options` (per option: configuration, forbidden, outcome), `option rows` (per row and option: status and
  figures), `points` (the truth table of check points per option).

## 11. Part behaviours, conditions and check points

Files: `circuit/devices.py`; `modes.py` (`condition`, `reading`, `points`, `crossings`). A mode states named
conditions (`m.condition(temperature_c=45, light_lux=200)`; open vocabulary, nominals in `devices.NOMINAL`). Any
device property can be a behaviour of them, stored as plain data `{behaviour, depends, basis, source, valid,
**params}` and evaluated by a registered helper (`spec.behaviour_helper`): `beta`, `table`, `tempco`, `linear`;
`behaviour(fn, depends=, at=)` samples a function into a table when it is declared, so nothing callable is ever
serialised and a compiled design evaluates the same. `thermistor(...)` is a resistor whose `ohms` is `beta(...)` or
an R-T `table(...)`; the solver has no thermistor case.

- Where: `Graph.add` stores each element's properties at the nominal conditions (static contracts see 25 °C) with the
  behaviours under `value['behaviours']`; `solve._Cut` re-resolves the elements it uses at the mode's conditions. Spread:
  `ohms` gives solver corners (with a resistor's `tol` on top), `vf`-like properties their `(min, max)`, `leak_ua` its
  highest, others the nominal. Outside `valid`, or a condition without value: a gap. Each solution's limits record
  the value, the conditions and the basis; rows say what they rest on ("B-value estimate" is weaker than "datasheet
  table"), and the electrical claim of the property is used as for any limit.
- Check points: `reading(net, of=PORT or ratio_of=NET, **bands)` names bands between thresholds (port
  `thresholds=`, shares of its supply, with their tolerance; or numbers). `m.expect.points(name, reads=, vary=,
  at={value: band})` evaluates the reading at each value: computed share (nominal and corners), band read, expected,
  margin to the band's thresholds at the worst corner; a point passes only with a non-negative margin. `m.expect.
  crossings(name, reads=, vary=, within={threshold: (low, high)}, span=)` solves for where the reading crosses each
  threshold (Illinois false position on the corner envelope). Both are `_Reading`: one share function, one band rule.

## 12. Report, entry points, acceptance

- Compile: `compile_design` records the rows in `annotation_findings`; `pin_plan.apply` refreshes them. After
  routing, `check.py: _check_kicad` copies them into the board check and hard rows that are not `pass` block.
  Nothing else is needed for per-board gating.
- `Board.circuit_report()` returns the rows on the source netlist, as `function_report()` does.
- `python -m pcbdc.circuit ... --parts MODULE[:TABLE] --substitute REF=NAME ...`: either form below with a what-if
  substitution (section 9).
- `python -m pcbdc.circuit BOARD [--variant V] [--design PATH] [--selections] [-o DIR]` and `python -m pcbdc.circuit
  --system MODULE[:FUNCTION] [-n NAME] [-o DIR]`, in the active project (the form of `python -m pcbdc.functions`; the
  module form, unlike `pcbdc circuit` which forwards to it, imports no native or review stack: `pcbdc/cli.py` pulls in Pillow). `--design`: the
  wiring of a compiled or routed design of the board (design.json or its bundle directory). `--system`: FUNCTION
  (default `system`) of a project module returns what to report, a row source or a list of boards and row
  sources; `__main__` knows nothing of systems beyond that. Exit status 1 when a hard row is not `pass`.
- `report.collect(subjects, *, name=None, variant=None, selections=None, designs=None, project=None, substitute=None)` returns the
  data, `markdown(data)` renders it, `write(subjects, directory, **options)` stores both. A subject is a `Board`
  (overlays applied; evaluated here in every variant, on `designs[board.name]` if given) or a row source: anything
  with `.name` and `.findings()`, whose rows may carry `cls` (default hard) and `text`; `report.Rows(name, rows)`
  wraps plain rows. So one report covers the boards of an assembly and its system.
- Output `<name>-circuit.json` and `.md`:

```text
schema: pcbdc-circuit-report/1
name, subjects: [names]
runtime: {pcbdc_version, revision, dirty, modified,       # as compile_design's inventory['toolchain'] + machine_profile;
          python, platform}                             # dirty, modified: tracked files changed in the pcbdc checkout
                                                        # (untracked ignored; None outside one); the .md: clean, or dirty: N files
inputs: {boards: [{name, variant, stage, netlist_sha256,                          # one entry per board and variant
                   design?: {semantic_hash, path, sha256}, only_board?, only_design?, moved?}],  # a design's wiring
         sources?: {path: sha256}, selections_sha256?}
summary: {pass, fail, unverified, blocking: [ids]}      # hard rows that do not pass; subject/id with several subjects
contracts: [row + {subject, cls, text, source}]         # every circuit row of every subject, with its evidence
devices: {subject: {ref: {kind, roles, props, evidence, value, fitted, claims}}}   # the parts the rows name
gaps: [{subject, ref, claim, reason, affects: [ids]}]   # unverified part data, once per gap
conflicts: [{subject, id, cls, reason}]                 # rows that fail; kept until the design changes
<section>: {subject: value}                             # per registered report_section: modes, mates, maps, ...
substitution?: {parts: {key: {name, manufacturer, mpn, lcsc, footprint, package, kind, pads}},   # with substitute=
                changes: [{subject, id, before: {status, figures}, after: {status, figures}, reason}], compared}
```

  Markdown: counts and blocking ids; a wiring table (per board and variant: source netlist, or the design file
  with its sha256 and stage, the references only one side has and the pads on another net than in the source);
  one table each for the rows (status, class, id, first sentence of the reason), the gaps and the conflicts; the
  plug-in sections; then, for every row that does not pass, its full reason, its checks and the parts with their
  fitted identity and model. Sources and hashes come from `Project.sources()` and `artifacts.py`.

- Coverage: `report.coverage(board, rows=None, ...)` inventories what the rows look at (models, evidence, `used`,
  supplies, modes, analyses, needs) from the netlist and the declarations. It is no row and never enters the
  compiled design, the counts or `blocking`; the Markdown headline and `pcbdc check` print it, and `pcbdc check
  --fail-unchecked` turns an `unchecked` area into a failure of the board (`cli.py`). Areas and statuses:
  [reference.md](reference.md) section 11.
- First-power-on sheet: `python -m pcbdc.circuit ... --bringup DIR` (and `pcbdc circuit`) calls `bringup.write`, which
  reads the collected report and arranges it as `first-power-on.json` and `.md` (schema `pcbdc-first-power-on/1`):
  failing rows first, then per mode its setup and a measurement table, then every unverified row as a checklist. It
  adds, changes and judges no row. A value appears only where a decided row solved it on verified part data;
  otherwise the line reads "not established" and names the missing fact. `bringup.RULES` is printed in the sheet.

## 13. Testing

- Fixtures in `tests/project/designs/`: `circuit_switch_fixture.py` (pull-down FET with pull-up, back-to-back
  pair with gate driver and bias, reverse-polarity FET, divider, LED, clamp, one part with borrowed evidence, two
  instances of a component that declares its own contracts, a link only a service variant fits, four parts
  without a model; `build(declared=False)` and `declare(board)` are the routed board and its overlay),
  `circuit_system_fixture.py` (two boards, reversed FFC, daughter with joints, a docked second unit),
  `circuit_mode_fixture.py` (two drivers on one line through a resistor; an enable with a bias resistor),
  `circuit_timing_fixture.py` (a single-FET level shifter with a stated cable, a p-channel switch whose gate pull-up
  turns it off, a module whose output's supply pad has no net; `PARTS`, a project-style part table),
  `circuit_families_fixture.py` (one case per further contract), `circuit_clearance_fixture.py` (parts under a
  height limit) and `circuit_docs_fixture.py` (every example of `docs/circuit/`, run by `tests/test_circuit_docs.py`).
- Mutation tests are the main form. A mutation is a callable that returns a changed copy of the evaluation input
  (a netlist with its device set, or a system), not of the board source, so one helper (`pcbdc/circuit/testing.py`)
  serves boards, compiled designs and systems. `swap_pads(ref, a, b)`, `rewire('REF.PAD', net)` and `set_value(ref,
  value)` change the wiring; `remove(ref)` leaves the part unfitted; `refit(ref, mpn=, lcsc=, manufacturer=)`
  changes the fitted identity (no argument: none declared); `strip_evidence(ref, *claims)` takes claims out of what
  the device's evidence has checked (no claim: drops the evidence); `fit(ref)` fits an unpopulated part; `model(ref,
  device=None)` gives the part another device model or takes it away:

```
from pcbdc.circuit.testing import flips, swap_pads, set_value, remove, fit, rewire, refit, strip_evidence, model
from pcbdc.circuit.system import reverse_map            # system.py, clearance.py, options.py ship their own mutations

flips(self, fixture.build, swap_pads('Q1', '2', '3'), 'circuit:open-drain-pulldown:Q1',
      to='fail', says=('drain', 'pad 3', 'exchanged', 'body diode'))
flips(self, fixture.build, refit('U5', mpn='OTHER'), 'circuit:pin-on:U5.scl', to='unverified', says=('re-review',),
      also=('circuit:pin-on:U5.sdo', 'circuit:part-evidence:U5', 'circuit:part-evidence'))
flips(self, system_fixture.pair, reverse_map('ffc'), 'system:pair:connects:link-a-to-b', to='fail', says=('contact',))
```

  `flips(case, build, mutation, id, *, to, says=(), also=(), variant=None)` requires the row to pass before, applies
  the mutation, and asserts the row's new status, the words of its reason and that exactly the rows in `also`
  change besides it (status or reason; the baseline row changes with every gap). `build()` gives a Board or a
  compiled design (evaluated on its netlist, in its first variant unless `variant`), or anything with `findings()`
  that the mutation takes whole (a system). It returns the positions of the row's checks whose status changed; one
  test runs the mutation matrix and asserts that every basic contract has a case and every check in it a mutation.
- Board and compiled rows are equal apart from the netlist stage, and the rows `compile_design` records are the
  source rows (compiles on the fixture footprints, no native library); a swap test permutes two pads with
  `pin_plan.apply` and expects the refreshed row; the routed-wiring tests evaluate the overlaid board on a design
  compiled without declarations and swapped since.
- A board without circuit declarations compiles to an unchanged `intent_json`: the fixture without its overlay,
  whose parts carry device models, has no `circuit` key; an existing fixture compiles to the same `intent_json`
  and semantic hash with the hooks and with them patched out.
- A plug-in defined inside a test (a `Spec` method, an evaluator, a report section) works on the board, in a
  component, through `flips` and in the report without touching a package file.

## 14. Design decisions

| Choice | Why |
|---|---|
| Evaluate from serialised devices and contracts, on `Netlist`, not on `Board` | Pin swaps act on compiled data after the compile-time rows exist; one code path for source, compiled and swapped netlists |
| `check='netlist'` and the id prefix `circuit:` | `check.py: requirement_verdicts` then needs no change; a new check kind would add nothing but an edit there |
| Fitted identity from `procurement` at compile, `selections.json` only in report runs | Compilation stays a function of the board sources; the selection database is not in `Project.sources()` |
| Mutations act on the netlist | Works for raw `Board.part` boards, components, compiled designs and systems alike; no board rebuild hooks |
| `python -m pcbdc.circuit` is the implementation; `pcbdc circuit` only forwards its arguments | The module form runs on a check-only machine without the engine and check stack (Pillow) that `pcbdc/cli.py` imports; `pcbdc.functions` set the precedent |
| Reuse `Exclusion(kind='enclosure')` | The region type and its height limit exist and are compiled; only the check was missing |
| The netlist carries the device set (`Netlist.devices`); `to_intent()` serialises it with `circuit_netlist` (rails, variants) | One evaluation input for source, compiled and mutated netlists. Function-pad rails, `Board.rail()` and assemblies are not in a compiled design otherwise, and the compiled netlist has to equal the source one |
| A part without a device model contributes no element; checks that name it, and `blocks` across it, are unverified | Nothing is inferred about a part, and "cannot conduct" must not pass on a part nobody described |
| `blocks` rests on the parts that touch both sides, not on every part of the board | A contract is downgraded only by the claims it uses; a wrong pad map elsewhere cannot join the two nodes |
| Paths under `through` are simple paths, enumerated within a bound when the cheapest walk is not simple | A loop beside the route must not count as "through"; the general problem has no cheap exact answer, so exceeding the bound is unverified, never pass or fail |
| Everything a board declares goes through `Spec.declare` under the key of a registered evaluator; the compiler, `Board.to_dict`, the swap refresh and the report act on `spec.EVALUATORS` | An extension adds code that registers itself, and nothing in the rest of the package names its key |
| `Spec` keeps the rails that declarations name; `Spec.netlist` is the one place a board's evaluation input is built | Rails must be in the netlist before the graph exists, and are serialised with it; an evaluator gets a finished graph |
| Wiring of a routed design under the declarations of the board (`Netlist.with_wiring`), not declarations merged into a copy of the design's intent | The routed design is read as it is and stays untouched; rails, devices and fitted identities have one source, the overlaid board; the differences are recorded for the report |
| The baseline row and the "Affects" of `part_evidence` rows are computed after all evaluators (`contracts.close`), only for an intent that holds the requirement | They need the rows of every evaluator, modes and clearances included; an intent without the requirement gets exactly the rows of its evaluators |
| The reason of a row is composed from the checks' fields in `contracts.row`, not in the primitives | Exchanged roles, the direction that still holds and the remedy need the whole row; primitive reasons stay local and stable |
| `path`, `no_path` take nets, and switch states as `on=`, `off=` lists of parts | Every name in a declaration is then validated and translated in a component; a `states` mapping keyed by local names would not be |
| `pull` is `resistance` within bounds alone; `series_element` is `conducts(through, only)` + `blocks(avoid)` + `resistance` | `resistance` already fails without a resistor-only connection; `cut` does not state the order of the named parts |
| `not_fitted(variants=)` | A board is evaluated in every population variant and the worst row counts; a part that one variant fits can only be asked to be absent in the others |
| A report subject is a Board or anything with `.name` and `.findings()`; sections are kept per subject | One report for an assembly without the report knowing systems |
| A what-if substitution is a mutation of the evaluation input (`Netlist`, `System`), its fit row an item the netlist carries (`Netlist.declarations`) | The board stays as it is; every evaluator, `flips`, `system.on` and the report see the substituted part through the one graph, and no evaluator learns about substitution |
| Edge times are expectations of modes, on the DC solver's network (`thevenin`), not a contract of their own | The after-state, thresholds per corner, drivers and rails are the mode's; `rc_time` stays the static form and shares its time check |
| Build options roll up worst-of per row id, like population variants, rather than ids per option | One scheme for both; the reason names the option and `evidence['options']` keeps every option's status, figures and tables, from which the report's per-option tables are drawn |
| An option is a mutation of the evaluation input (`options.configure`), carried by the netlist (`Netlist.options`) | Every evaluator, `flips`, systems and substitution see a configured board through the one graph; tests mutate an option without editing the board |
| A forbidden option is evaluated, its rows count only in its hazard row | "What would happen" is the point of labelling it; it must not block the board it is forbidden on |
| A jumper is a 0 ohm `R` when closed and nothing when open, not a switch | It is in one certain state per option; a switch of unstated state would make every path "maybe" |
| Behaviours are plain data resolved per element (`devices.resolve`), not callables in device models | Devices stay JSON and a compiled design evaluates the same; an arbitrary function is sampled at declaration into a table |
| `points` and `crossings` share one reading (`modes._Reading`): evaluate at values, or solve for the value | One mechanism, two views; the same thresholds, corners and margins |
| Crossings solve only the two extreme corners found at the start of the span, and verify them against every corner at the end of the span and at each crossing (else every corner) | Exact where the extremes stay the same corners, as in dividers; about five times fewer solves |

Two decisions shape how the code is used:

- A hard row that is unverified blocks acceptance, exactly as a failed one. `expect.*` defaults to Hard;
  `part_evidence` and mode preconditions default to Unknown. There is no `accepted=`: a known conflict stays a
  failing row and its class decides whether it blocks; the per-part `allow=` of a clearance region stays.
- An already routed board adopts contracts through overlay functions applied after `build()`, so its `intent_json`
  and source hashes stay unchanged, and its rows are evaluated on the wiring of the routed design
  (`Netlist.with_wiring`). Nothing prevents calling `board.expect.*` or `board.device` after a build function has
  returned. `compile_design` never reads `selections.json`; only report runs take `selections=`.

## 15. Known limits and gaps

- `diverge` cannot single out one mate when the wrong contact carries a twin line that runs on through further mates
  (TX beside RX): it lists every mate where the two sides arrive on different contacts; a `pin_map` across one mate
  is then the row that names it.
- Numeric checks (`divider`, `rc_time`, `crystal_load`, `feedback_voltage`, `decoupled`, `levels`) use nominal
  values unless a tolerance is stated (a resistor's `tol` in modes, a contract's `tolerance=`); part tolerances are
  not propagated into the static contracts.
- `not_fed` treats every driver port of another part as enabled: a driver that is off in the state of interest still
  counts as a feed; state such cases as a mode.
- The DC solver does not solve a BJT in its linear region or a diode in breakdown (zener, TVS): such a corner is
  unverified and asks to state a rail or a state.
- Expectations of a nested unit are the unit's rows; a parent system does not re-evaluate them on its own joined
  graph.
- Edge times are first-order: one R_th (the settled after-state of each corner, so a transistor that changes state
  during the edge is taken as it ends) times one C (nominal, no capacitor tolerance; Miller multiplication only
  through `qg`, taken as qg over its stated drive for the whole swing). No transmission-line, slew-rate or driver
  current-limit effects; a BJT contributes no capacitance; a capacitor to another free net counts as to ground.
- A rail stated by pin holds for that node in the mode only; a pin whose pad is on a net gives that net the voltage
  without making it a board rail, so path primitives still pass through it.
- A substitution changes the device, identity and value at a reference, not the footprint, the board's sourcing or
  its selections; the fit row compares footprint names exactly, so an equivalent land pattern under another name
  fails and has to be named as the board's.
- Contention is an upper bound only for drivers that state `i_short`; levels and margins use the weakest drive,
  which is the conservative side for a single driver, not necessarily for two drivers that fight.
- A crossing assumes the read net changes monotonically with the swept condition; a non-monotonic curve gives one
  crossing of several.
- A point that straddles a threshold at some corner fails; there is no "unverified because of tolerance" status.
- A behaviour's spread enters the corners only for `ohms`; `vf`-like properties take (min, max), others the nominal
  (`leak_ua` its highest). Behaviours of more than one condition need a helper of their own.
- `exclusive` and `sweep` work on boards; on a system, options are declared and evaluated but not swept.
- A bridge closed in copper is routed as two separate nets unless it is declared with `Board.net_tie`; the exported
  KiCad checks judge the copper.
- A declaration scoped to several options keeps its default id; two of them on one subject need names or `id=`.
- `Board.pulled` recognises rails by net-name patterns (`annotations.py`), unlike the declared rails
  used here.
- The function rows (`part:`, `function:`) are not re-evaluated after pin swaps; only the `circuit:` rows are.
- `Netlist.box` is None for `Near` and, in a source netlist, `AlongEdge` placements: the clearance check has to
  treat such a part as possibly anywhere, or run on the compiled design.
- A compiled design written before a board declared any circuit check has no `circuit_netlist`: `from_design` alone
  then misses the rails of function pads and of `Board.rail()`. Such a board is evaluated with `with_wiring`
  (board declarations, design wiring), which takes value, footprint, side and population from the design and only
  reports references that differ; a value changed in the source since is not flagged.
- `blocks` on the whole graph (`bidirectional_isolation`, `reverse_polarity`, `series_element`, `no_path` without
  `through`) is unverified while an unmodelled fitted part has pads on both sides. The fixture shows none, but a
  real board will: a power-path IC between the two nets, a processor sensing both through dividers or supplied
  from one of them. Each needs an `ic(ports)` model or a place in `avoid=`.
- `high_side_switch` with an n-type part does not check the gate drive; `reverse_polarity` knows a p-channel FET in
  the supply line or a diode, not an n-channel FET in the return line; `clamp` takes the I/O, ground and supply
  roles of an `ic` from its port characters.
- `meet` takes the common node of a back-to-back pair from the wiring (the first common role that is on neither
  outer net); with both devices wired wrongly the sentence may name the wrong one of the two.
- The `source` of a declaration (`file.py:line`) is part of `intent_json`, as component sources are: moving a
  declaration to another line changes the semantic hash.
- pcbdc boards have no revision field; rows carry the board name and the netlist digest. The digest of a routed
  design (file sha256, semantic hash) is in the report inputs, not in the rows.
- The switches inside one `ic` (`passes`) share the state given for its reference; they cannot be stated one by one.
- Datasheet needs: exclusive matching serves as many slots as it can, not the pairing a designer meant; the compile
  pass pairs by geometry only where a fixed pose or cell slot decides it. A need's distance is pad centres. A need
  does not see providers on another board.

## 16. Datasheet needs

`support.py` adds a fourth fact beside part, wiring and intent: what the part's datasheet asks for around it. It is
stored on the `Device` (`needs`, plain JSON, serialised only when present, so every existing model and compiled
design is unchanged) because it comes from the same document as the pad map and rests on the same evidence: an
unreviewed pad claim of the owner leaves its need rows unverified.

### Declared by fitting

`Board.add` (a `Part` whose `device` has needs) and `Spec.device` call `declare`, which
resolves roles to pads and stores one item per need under `circuit_support` through `Spec.declare`, so each is an
ordinary requirement with `check='netlist'` and travels in `intent_json`. A model without needs at the same
reference does not remove them: the obligation belongs to the part, and a board cannot switch it off by stating a
thinner model.

### Providers from the wiring

`_nodes` joins nets through `R` elements of exactly 0 ohm (net ties and 0R links are
`link(ohms=0.0)`), because a feedback pin tied to the output at the output capacitor is electrically that node; a
ferrite of unknown resistance does not join. `_offers` lists every fitted part other than the owner with an element
between the two nodes and judges it (`_judge`): wrong kind and out-of-range values fail; values not stated are gaps;
properties beyond a capacitor's `farads` or a resistor's `ohms` rest on the provider's `electrical` claim. A fitted
part there without a model is an unverified offer, never ignored.

### Exclusive against shared

Needs that ask for a part of their own (per-pin bypass, series parts) become slots;
`match` is a bipartite matching by augmenting paths over all slots of the board, the most constrained first, each
slot trying its offers in rank order. Counting providers per need would let two chips claim one capacitor; matching
per board cannot. Pull-ups and banks are shared by nature and judged as the network at the pad
(`Graph.resistance`, a sum of capacitance), which is what makes a single bus pull-up pair pass for every device
on the bus and makes parallel pull-ups fail for each device whose minimum they cross.

### Layout from binding

The netlist cannot say where a capacitor is, so `within_mm` becomes a layout requirement.
`compiler.bind_support` runs after the poses of anchored parts are settled and before `check_layout`: `bind`
re-plans the exclusive needs on the board's own netlist, ranks offers by (a pair the board already relates with a
`pin_proximity`, the distance `intent.slot_distance` gives from fixed poses or cell slots, reference order), matches,
and declares one `Board.pin_proximity` per pair, measured on the pad on the near pin's node. The pairing is stored in
the item (`bound`) and the evaluator ranks it first, so the netlist row and the layout row name the same capacitor.
Everything downstream (the placer's pull, compile-time bounds, the saved-board checker, `pcbdc check`) is the
existing pin-proximity machinery.

### Sharing and anchors

`own=False` makes a per-pad bypass a shared slot: each pad takes its best offer
(`assign`), so "100 nF close to the pin" can be met by the capacitor an adjacent pin uses, and the distance decides.
`beside` measures a need's distance from the provider bound to another need of the same part (an output capacitor
at the inductor's output); `bind` assigns all slots first and declares the proximities after, so the anchor is
known. Before binding, a slot of a need with `beside` ranks by its own pad.

### Routed copper

A need with `path_mm` or `loop_nh` is paired like one with `within_mm`, and `bind` declares
`<row id>@<pad>:path` and `:loop` (check `routed-path`, the need's class). The netlist cannot judge them: after each
seed's KiCad check, `pcbdc run` (stage `flow.measure_support_paths`) calls `pcbdc.sim.extract.support_paths`, which
takes the shortest copper path by length between the pair's pads (for `loop_nh`, plus the return from the provider's
other pad to the return pad named by `returns=` or the only pad of `to`) and measures length, DC resistance and
inductance. A filled zone is one node, so a path through a plane is not measured and the row stays unverified;
unreadable copper, a stackup without dielectric data and a provider joined through a part do the same. A failing
row needs no copper at all (no joining copper, or the measured part already over the limit). Pairs without a limit
get the measurement as plain figures in their pin-proximity row. `pcbdc check` alone leaves `routed-path` rows
unverified. Limits in [datasheets.md](datasheets.md) section 5.

### Conditions

`when` (pads that must reach another part) and `unless` (a pad on another pad's node) cover the
modes datasheets describe by strapping. A condition on connectivity alone cannot tell a disabled block from a
forgotten part; `unless` on the strap that selects the mode can.

