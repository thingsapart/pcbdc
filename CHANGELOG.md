# Changelog

The changelog follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Dangling tracks: the final cleanup also runs after polish, and after the held-back partners of pairs are routed.
  Polish could leave the end of a pad's escape, or a track end just past a joint, that nothing removed.
- `library` AP22653W6-7: the model states the switch between IN and OUT (135 mohm, closed while EN is high) and the EN and
  FAULT leakage. Before, a `no_path` across the part passed without looking at it.
- The router no longer joins a power branch to a track too thin for both currents when that track runs straight from pad
  to pad: a track counts as a pad neck only when all of it lies in one, not just its two ends.
- `no_path` no longer passes across a supply whose model says nothing about reverse conduction: `linear_supply` and
  `switching_supply` take `body_diode=`, True conducts, False blocks, and unstated leaves a row that depends on it
  unverified. Before, back-feed into a battery through a buck's high-side FET passed.

### Changed

- Circuit coverage `exposed` counts IC pins a contact reaches, through parts as well, and only answers of
  `circuit.scenarios` cover them. A `levels(v_max=)` no longer does: its voltage is typed in.
- Smaller artifacts. A lean run copies the sources to `reproduction/` only with `--replay` (`report.json` names them by
  digest), no longer writes `progress.json`, and drops the cached planning grids of a finished seed. A hand-off pack
  holds no 3D models, footprint library table or `.kicad_prl`.

### Added

- `board.circuit.scenarios()`: state what each connector contact can be put at (normal, absent, reversed, surge, driven
  while the board is off) and what the board makes; every IC pin these reach is judged in every combination against new port
  limits `abs_min`, `abs_max_over_supply`, `abs_max_unpowered` and `clamp_ma` (`with_limits` adds them to any model). Before,
  a battery divider ahead of the input diode put -2.3 V on an ADC pin with every row passing.
- Scenarios say how long a filter keeps a pin within its limit in a surge, from the parts the board already states.
  `outside(..., lasts_s={'surge': 50e-6})` judges the pin where it is when the event is over.
- Circuit coverage areas `source_states`, `bypasses` and `clamps`.
- `sense_tap`: a feedback or Kelvin pin joins its net at the pad named, not on the way.
- `keep_nets_out`: copper of chosen nets stays out of a region around a part or of a polygon; the router obeys it (exclusion
  kind `net-copper`, `schema/physical.fbs`) and the saved board is checked.
- Soft row `paste-vias`: vias under solder paste, on every board. `allow_via_in_pad(..., treatment='filled-capped')` answers
  it, and `pcbdc export` writes the order instruction.
- `power_source(capacity_a={mode: amps})`: a source whose limit depends on the state, such as USB before enumeration.
- `plane_path`: how many vias take a pad to its plane, through copper of a stated width, measured on the saved board; the
  coverage area `ground_pads` lists the IC ground pads without one. Before, a processor whose only ground pad had one
  0.1 mm track to one via passed every check.
- `Board.signal_path(name, a, b, *, through, reason, max_length_mm, max_vias, layers, source_within_mm, sink_within_mm,
  pair, max_skew_mm)`: a signal limited end to end through its series parts, measured on the saved board
  (`audits.audit_signal_paths`, connectivity key `signal_paths`), with stubs; checked requirement `signal-path:<name>`.
- `Board.risk(id, severity, text, *, basis, alternatives, accepted_by)`: a known fault. Critical, and major until a
  person accepts it, fails the check.
- Circuit coverage areas `signal_paths` and `exposed`, and `pcbdc check --require-covered AREA ...`.
- `pcbdc handoff --verify DIRECTORY`: judges a package from a clean copy (project file, links, manifest, named files,
  KiCad DRC again). A pack now holds the pin map, verifies itself this way, and is incomplete while a critical or major fault is open.
- `Board.net_class(net, kind, *, reason, max_length_mm, max_area_mm2, max_vias, layers, away_from, pair)`: limits
  on a critical net's routed copper (switch node, crystal, feedback, pair, high current...), measured on the saved
  board by the KiCad check (`audits.audit_net_classes`, connectivity key `critical_nets`) and decided as a checked
  requirement `net-class:<net>`; filled-zone copper is unverified. `summary.md` tables each class per seed, and the
  circuit coverage gains a `critical_nets` area: switch, feedback and crystal pads whose net has no class.
- `pcbdc handoff SEED_DIR [-o DIR] [--no-renders]` (`pcbdc.handoff`): the review pack of a routed board. It holds
  the board with its `.kicad_pro` and stored check, every verdict worst first, the critical nets, kicad-cli layer
  and 3D renders, the selection database and part-card receipt, and a manifest with hashes and tool identities. Its
  hand-off check says whether the pack is complete; exit 1 when it is not. Complete is not a manufacturing release.
- `no_path(..., via_rails=True)` (`Graph.blocks(via_rails=True)`): the path may cross other supply rails, never a
  ground, so back-feed across several rails (5V -> body diode -> VBUS_F -> fuse -> VBUS) is found; by default a
  path still passes through no rail. The parameter is not stored unless given (`optional(..., quiet=True)`), so
  existing declarations compile as before. Circuit coverage gains a `backfeed` area: each supply rail a power
  source or a connector model can drive, against each other power source, covered by a `no_path` between them.
- `Board.part_spec(refs, *conditions, function=, subcategory=, package=, reason=)`: a part card, and
  `pcbdc parts verify BOARD` (`pcbdc.specs`), which judges the part each ref is bought as (the selection database,
  else the source) in the parts index: kind, package and conditions pass, fail or unverified, plus an advisory
  price note against the cheapest parts that meet the same card (economic ones for an economic part). It writes a receipt that `pcbdc check` reads; a failing card in a current receipt fails the board.
- Recipe option `rails = "legacy" | "planned"`: `planned`, the default of `small`, plans power nets at their width with
  `rail_cost`, `rail_bend_nm`, `rail_orders` (24; `dense` 4), `rail_body_pct` (200), `rail_pad_access` and
  `polish_rails`, plans light pads narrow (computed per case from stated branch currents and resistor device models),
  adds placement halos for trunk corridors and refines placement by the plan (`refine_rail_placement` stage, bounded
  by a number of plans). Each part has its own option. See [flow](docs/flow.md).
- `pcbdc_placement_clusters` / `Candidate.placement_clusters()`: the placer's clusters (owner and members).
- `route_quality` (`audits.py`), computed by the KiCad check of every board and stored as `route_quality` in the
  check result: per power net the length against a spanning tree of its pads (detour), share at the preferred
  width, narrow track in the open, width steps, short pieces and passages between pads of another part, the detours
  of signals, and a ranking score. Soft rows `detour:<net>`, `necks:<net>` and `detour:signals`; a route-quality table in `summary.md`; the best seed
  is now the one with the fewest opens, then no failing hard rows, then the lowest score.
- `pcbdc quality RUN_DIR [--nets] [--json]`: the same measurement of the saved boards of an existing run, from the
  board text and no KiCad.
- Run pictures draw pads with their real shape, size and hole and tracks with round ends at their real width.
- Global planner engine options for power nets planned at their preferred width (`plan_power_widths`), all off
  by default: `rail_cost=1` prices a trunk step by its resistance and narrows a trunk only where its wide class is
  blocked; `rail_orders=N` plans N net orders and keeps the cheapest plan; `rail_bend_nm` prices trunk bends;
  `rail_light_pads` plans the connections of listed pads in the narrow class. The plan report then gains
  `plan_cost`, `plan_orders`, `strained` and `rail_necks`.
- Engine option `polish_rails=1`: the copper polish shifts a power track sideways (up to 0.5 mm) before narrowing
  it, gives each obstacle one neck instead of a ladder of widths, aligns junction jogs and removes pieces under
  0.3 mm. Off by default.
- With `polish_rails=1`, a stretch blocked on one side moves over at full width instead of narrowing, branches to
  `rail_light_pads` stay at their planned narrow width, and polish checks connectivity locally (fast on large nets).
- `pcbdc bridge prune [--days 14] [--keep 50] [--dry-run]`: remove finished jobs (a coordinator with its
  children) older than the given age, keeping the newest; active and detached jobs stay. The worker prunes hourly
  by the same rule (`serve --prune-days`, `--keep-jobs`; `--prune-days 0` turns it off).
- `pcbdc parts pick`: parts by function (`ldo vout=3.3V "iout>=800mA"`), with unit-aware conditions, class,
  price, SMD/THT and known-footprint filters; each result names its project, library or KiCad footprint.
  `pcbdc parts functions` lists the vocabulary ([parts and cost](docs/parts-and-cost.md)).
- `pcbdc parts easyeda LCSC --personal-use`: last-resort KiCad footprint converted from the house's EasyEDA record,
  carrying the record's source notice; for personal use only.
- Optional Ed25519 job signatures, replay protection and worker resource limits for the [bridge](docs/bridge.md).

- `Panel.board(name)` reads the board and routed seed from `panels/boards.json` when no source is specified.
- `pcbdc parts orient` writes through a symlinked orientations.json instead of replacing the link.
- `pcbdc clean`: list unused generated directories or remove them with `--delete`, respecting retention rules.
- `pcbdc panel`: combine checked boards with manual or grid arrangement, channels or V-cuts, frames and
  mouse-bite tabs. Includes quarter-turn rotation, adaptive tab widths, waste removal and support warnings.
- Automatic pad-1 marks, with bracket fallback, cathode bars and on-axis marks for two-pad parts.
  See [manufacturing](docs/manufacturing.md) for panel and marking options.
- `pcbdc parts orient`: measure assembly-house placement corrections and store them in `orientations.json`.
  Full export requires a confirmed orientation for each assembled part.
- Circuit coverage in reports and `pcbdc check`, including missing declarations and remedies.
  `--fail-unchecked` makes unchecked areas fail; coverage does not change compiled output or requirement verdicts.
- Routed length and inductance limits for datasheet needs (`path_mm`, `loop_nh`, `returns`). Runs measure saved
  copper and block seeds with failing or unverified Hard rows; paths through planes remain unverified.
  Measurements appear in check reports and summaries. See [datasheet needs](docs/circuit/datasheets.md).
- Copper extraction accounts for off-centre contacts without shortening measured centre-line paths.
  Capacitors declared `beside=` another provider are measured from that provider when connected through a zero-ohm part.
- `pcbdc.library`: models for RP2350B/RP2354B, AP22653W6-7, FUSB303BTMX, four Samsung MLCCs and two power
  inductors, with datasheet evidence and review states. See [the library](docs/library.md).
- `pcbdc export`: Gerber, drill, BOM and CPL files with a manifest, gated on the exact board's KiCad check and
  valid selections. `--quote-only` records failed gates; `--add-source-assignments` imports missing source choices.
  See [manufacturing](docs/manufacturing.md) for selection and orientation requirements.
- `pcbdc circuit BOARD --bringup DIR`: first-power-on sheets with failing rows, per-mode measurements and an
  unverified-row checklist. Unverified measurement ranges are labelled as not established.
- `reverse_polarity(..., backfed=True, guard=REF)`: checks gate protection on backfed supply lines and guard drive
  in operating modes. Compiled output now includes `backfed` and `guard`; the `circuit_switch_fixture` golden
  output reflects these parameters. See [circuit reference](docs/circuit/reference.md).
- Mode expectation `ratings(ref)`: checks FET |Vgs| and |Vds| against their limits at every solved corner.
- Bridge jobs display mixed routing results and the exit reason when some seeds succeed. Dependent jobs still
  treat the job as failed. Wrapper reports resolve under the project selected by `--project DIR`.
- Datasheet needs (`pcbdc.circuit.support`, [datasheet needs](docs/circuit/datasheets.md)): a device model states what
  the datasheet asks for around a part with `bypass`, `series` and `pull` (`Device.needing`). Every board that fits the
  part gets a requirement per need, `circuit:support:REF:NAME`: Hard for "must", Soft for "should". Providers are
  found in the wiring, with nets joined by zero-ohm links forming one node; exclusive providers are matched over the
  whole board and pull-ups are judged as the shared network. The compile pass `bind_support` pairs each slot with
  `within_mm` with a provider, by the board's own proximities and then by fixed pose or cell slot, and declares the
  pair as the pin proximity `circuit:support:REF:NAME@PAD`. Also `Board.pin_proximity(cls=)` and
  `intent.slot_distance`.
- `pcbdc run` prints `done n/N: BOARD sSEED STATUS opens K (M min)` as each seed finishes.
- Net ties: `Board.net_tie(ref, a, b, footprint, at, module, reason=)` joins two nets in copper inside a KiCad
  net-tie footprint while routing and checks keep them apart. The part is left out of the BOM and position files and
  appears as a 0 ohm `link` in the circuit. The compiler refuses a footprint without `net_tie_pad_groups` for pads 1
  and 2.
- Cell copper keep-outs: `Board.cell(copper_keepouts=[(polygon, layers[, member])])` forbids copper on those layers,
  anchored to the owner or a member so that it moves with the cell.
- Opt-in simulation (`pcbdc sim BOARD`, [simulation](docs/simulation.md)):
  - Transient and AC analyses are declared on an operating mode (`board.circuit.transient`, `board.circuit.ac`) with
    expectations that pass, fail or are unverified.
  - SPICE models are part facts with source, hash and review (`spice_model`, `ideal`, `with_model`).
  - ngspice runs as an outside checker in a child process, either KiCad's bundled libngspice or the ngspice program
    (`PCBDC_NGSPICE`).
  - Corners come from rail, resistor and capacitor tolerances and the capacitor `derating`.
  - A numerics check and a content-addressed result cache are included.
  - Compiling and `pcbdc check` never start a simulator; they report the stored verdict, or an unverified row with
    what to run.
- `capacitor(tol=, derating=)` and `link(henries=)` for simulation.
- Optional stackup materials: `Stackup(dielectric_er=, loss_tangent=, mask_mm=, mask_er=)`, emitted only when set.
- Trace impedance from the cross-section (`pcbdc.transmission`): microstrip, stripline (symmetric and offset) and
  edge-coupled pairs from published closed forms with stated validity and accuracy, and the width for a target.
  `board.impedance(net or (a, b), ohms=, tolerance_pct=)` is decided at compile time from the declared width and gap
  (a miss names the width that meets it) and on the saved board from the routed widths over the planes beneath them.
- SPICE with layout parasitics: `pcbdc sim BOARD --layout PATH` evaluates the declared analyses with the saved
  board's copper (tracks, vias and planes as R, L, C and transmission lines between pads) as layout rows
  `<id>:layout:<board hash>`. The recipe option `layout_sim` does this for each seed of a run and blocks a seed whose
  hard expectation fails. `ac(..., at='REF.PIN')` places an AC source on the routed copper.
- Simulation results that act on the layout (`pcbdc.sim.feedback`):
  - Every simulated row stores its slack.
  - `pcbdc sim BOARD --budgets` gives each connection an inductance, resistance or capacitance budget, found by
    sensitivity and bisection and translated into a distance, width or length at the stackup with the annotation
    line to paste, and a criticality per net.
  - `pcbdc sim BOARD --layout` attributes a failing or tight layout row to the branches of copper behind it, with the
    action that helps.
  - The recipe option `sim_feedback` (with `sim_feedback_slack`) adds bounded rounds that turn that attribution into
    stronger placement pulls and keep the better pass.
  - Advisory `power-load:` rows compare declared `power_load` currents with the simulated ones.
  - Proposals are written to a file and never applied automatically.
- Distance requirements are decided at compile time where the geometry is fixed: a `decouple` or `pin_proximity`
  between parts fixed with `At(...)` or bound by a `relative_placement` window passes or fails in `pcbdc check` and
  `pcbdc compile` with the note "decided from fixed geometry". Anything that can still move stays with the
  saved-board check, which remains final. The compiled design is unchanged.
- Capacitor parasitics for simulation: `capacitor(esr_ohms=, esl_henries=)` or `srf_hz=`, written as series
  elements; impedance rows name the capacitors treated as ideal.
- Current load as a stimulus: `t.load(net or pin, amps=, to_a=, at_s=, rise_s=, for_s=, reference=)` (constant, step
  or pulse) in a transient, and a constant `load(net, amps=)` in an AC analysis.
- Switching regulators: the kind `switching_supply(topology=, vin=, gnd=, sw=, out=, fb=, en=, ...)` with datasheet
  bounds, and the contract `switching_supply_range` (input, UVLO, output from the feedback divider with tolerances,
  topology, duty, minimum on and off time, load, enable tied to input or return). The `decoupled` contract accepts
  it. Also `linear_supply(enable_on_v=, enable_off_v=)` and the mode expectation `m.expect.enabled(ref)`.
- Battery charging: the kind `charger(...)` (resistor- or register-programmed), the pack facts `battery(...)` and the
  contract `charge_limits` (programmed current with tolerances, regulation voltage, temperature sensing).
- Missing stackup material messages (compile-time impedance, `pcbdc sim --layout`, `--budgets`) name the exact
  `Stackup(...)` argument and a typical value to confirm with the board house. docs/guide.md has a table of typical
  values.
- `pcbdc check` decides the Hard rows the compiler decides from the netlist (circuit rows, checked annotations,
  compile-time impedance) and fails a board on one that fails or is unverified, one line each.
- `board.circuit.supply_impedance(name, at=, source=, volts=, ground=, ohms=, henries=, start_hz=, stop_hz=)`: the
  impedance a supply pin sees, as two lines with its expectation.

### Changed

- `pcbdc parts pick` conditions on values of several figures (`RDS(on): 47mΩ@10V, 60mΩ@4.5V`): a bound must hold
  for every figure, and a part whose figures disagree is left out; before, only the first figure was read, often
  the flattering one. `=` matches any figure. `FIELD<=VALUE@CONDITION` reads the figure at a test condition, and
  `@<=`/`@>=` accept figures within a bound as stand-ins (`rds<=100mOhm@<=4.5V`). `pick.verdict` gives the same
  judgement as pass, fail or unverified, which `pcbdc parts verify` reports.
- A function alias may name several catalogue fields, tried in order: `mosfet type` reads `Type`, then `Number`
  ("1 P-Channel"), which records such as AO3401A carry instead.
- The recipe `small` routes power nets with `rails = "planned"`, so its boards differ from earlier runs of the same
  seed. `--rails legacy` gives the earlier result.
- The `width:<net>` rows leave out narrow track that serves only light pads (under 10 % of the net's root current, or a
  declared resistor without a stated current) and report it as `light_nm`. Track laid at the preferred width always
  counts, so no share gets lower.
- The bridge defaults to a private local queue and checks project paths on the worker. Shared VM queues
  require explicit configuration. SSH uses `--remote` and a fresh snapshot for each submission. Project
  files no longer choose the queue, host or remote command. See [bridge setup](docs/bridge.md).

### Fixed

- The native build keeps on the compile line any header folder that only `CPATH` (or a similar variable) added to
  the compiler's search, so a build from another shell or by the bridge finds the same FlatBuffers headers.
- `pcbdc finish` exits with status 1 unless the case ended on a board KiCad found complete with no blocking
  requirement. It used to print outcomes such as `placement-check-failed` and exit 0.
- Rule areas drawn inside footprints are honoured: one forbidding tracks or vias becomes a copper exclusion anchored
  to its part (layers flipped on the bottom side), and one forbidding footprints becomes a component exclusion. The
  router used to ignore them, so KiCad's final check rejected every board that routed through one.
- A seed's result depended on which cases ran before it in the same worker process: options left set by one case's
  stages (the previous seed's layout profile among them) reached the next case's free-module and pin-swap passes,
  which then placed and assigned pins differently. Every case now starts from the run's options and its own layout
  profile (`EngineOptions.mark` / `reset`, `flow.start_options`). The engine's per-design option tables (via sizes,
  area and layer costs, the layout profile) are rebuilt whenever a design is opened or closed, instead of being keyed
  by the design's address, which the next design could reuse.
- Cell copper lanes admitted every part the cell's owner owns, including ownership derived from local nets, so the
  placer could put such a part on a cell's via and the cell copper there was refused. Lanes now admit only the
  cell's members.
- A run with several boards set the hard-width nets of all of them on every case. Each board's cases now get only
  that board's nets (`report.json` `hard_width_nets` is per board).
- The placement report now lists the parts with the most rejected poses (`rejected_by_part`). It reads the design
  through the database the placer keeps, because the placed candidate has already been handed back when the report
  is written.
