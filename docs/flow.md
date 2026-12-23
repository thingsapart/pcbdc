# Running a board: `pcbdc.flow`

`pcbdc run` compiles each board once. Each combination of board and seed forms a **case** with its own
placement, routing, repair and cleanup stages. KiCad checks the exported layout for each case.
A **recipe** supplies the options for the run.

The machine running the job needs both the engine and KiCad. The [job bridge](bridge.md) can run cases
on another machine. For failed cases, see [troubleshooting](troubleshooting.md).

`python/pcbdc/flow.py` defines the stages, recipes and drivers. `python/pcbdc/lowering.py` derives run
settings from the design, and `python/pcbdc/stages.py` handles checks and routing transactions.
Tests are in `tests/test_flow.py`.

## Running a board

    pcbdc run sensor --seeds 1 2 3 4
    pcbdc run main --seeds 1 2 --recipe dense --output runs/main-dense
    pcbdc run sensor remote --seeds 1 2 --finish-seconds 300 --no-polish

- `BOARD` is a board module of the project or a short name from `[boards]` in `pcbdc.toml`. Several boards can
  share one run, and each is compiled once.
- `--seeds` lists the cases; placement and routing start from the seed (default 1 2 3). Results differ from seed
  to seed, so four to six seeds are worth trying before keeping the best. The same seed and sources give the same
  board again.
- `--recipe NAME` selects `small` (the default), `dense` or one of the project's own recipes.
- `--output DIR` names a new directory (default `runs/<board>-<recipe>-<time>`). A run never writes into an
  existing directory.
- Any recipe option given as a flag overrides the recipe: `--finish-seconds 300`, `--no-probe`, `--workers 2`,
  `--engine-option maze_labels=500000`, `--build-arg variant=b`. `--help` lists all options, grouped, with their
  defaults. The list is generated from the `Recipe` table in `flow.py`, which is the reference.
- `pcbdc recipes` prints every recipe and the values it sets.

Cases run in `workers` parallel processes (4 in the built-in recipes). As each seed finishes, the run prints a
progress line with the board, seed, status, opens and the minutes since the run started:

    done 2/4: main s3 checked-complete opens 0 (3.1 min)

A small board takes one to two minutes per seed and a dense board a few minutes. A seed that takes more than five
to eight minutes usually has a stage that is struggling; the case's `timing` shows which, and is worth reading
before adding seeds.

## Run stages

Each board is compiled once into `bundles/<board>`. Each case then runs two bundle passes and the stages of
`stages()` in `flow.py`, in the order below. A stage that the recipe switches off is skipped.

| Stage | What it does |
|---|---|
| (free modules) | places the parts a board declares as free modules first, then builds the board again with them fixed |
| (pin swaps) | assigns the declared pin-swap groups on a first placement; the case then routes the swapped netlist |
| `try_placement_seeds` | with `placement_trials` > 1, tries several placement sub-seeds and keeps the cheapest quick trial plan |
| `open_board` | opens a fresh database and candidate for the case; nothing from earlier runs is reused |
| `place` | joint placement with the recipe's placer settings, including declared placement-trial scopes |
| `lay_cells` | reports cell members off their slot and lays the cells' declared copper |
| `correct_pin_locality` | makes small legal moves toward unmet pin-locality targets (`pin_locality`) |
| `refine_rail_placement` | turns and shifts parts on power nets where the finish's own plan gets cheaper (`rail_refine`, see "Power rails") |
| `review_placement` | checks the placement; an illegal placement fails the case here |
| `check_cable_entry` | requires flat-cable connectors to open toward a board edge (`ffc_entry`) |
| `route_links` | routes declared links (`Board.link`) and local connections on their own layer |
| `route_critical_nets` | routes pairs and plane-reference nets on the bare board (`critical_first`) |
| `fan_out` | lays the escapes of fine-pitch packages before the plan; trial plans decide for the large packages |
| `reserve_access` | reserves the guided router's package access (`router = "guided"` only) |
| `route_power_skeleton` | routes the power nets as their own checked stage (`power_skeleton`) |
| `route_and_repair` | runs the optional probe and the finish: plan, realization as copper, repair rounds, cleanup, polish and a second cleanup |
| `route_pair_ends` | joins the partner nets of fat-trace pairs to their split track (`pairs`) |
| `review_with_kicad` | runs one KiCad DRC and connectivity check of the result (`kicad_check = "final"`) |
| `repair_checked_links` | repairs the opens that KiCad found, from its checked groups (`checked_links`) |
| `publish` | writes the final board files, measurements and the case status |
| `measure_support_paths` | measures the routed copper of each datasheet need's bound pair on the saved board and judges its `path_mm` and `loop_nh` rows; a Hard row that fails or stays unverified blocks the seed ([circuit/datasheets.md](circuit/datasheets.md) section 5). It runs only on boards with such pairs. |
| `simulate_layout` | evaluates the board's declared analyses on the routed copper (`layout_sim`, see "Simulating the routed board") |

Between stages, the engine's own exact connectivity decides whether a stage's result is kept, and later stages build
only on an accepted state. With `power_feedback`, `congestion_feedback` or `sim_feedback`, or a board's feedback
layout strategy, the case then runs the stages again with placement hints taken from the checked result and keeps
the best pass:

| Round | Starts when | Changes | Keeps the pass with |
|---|---|---|---|
| `power_feedback N` | a checked power leg drops 50 mV or more, or carries 0.3 A unrouted | stronger placement pulls on those legs | most passed power requirements, fewest opens |
| `congestion_feedback N` (at most 5) | KiCad counts opens | placement halos around the open pads | fewest opens |
| `sim_feedback N` (at most 3, needs `layout_sim`) | a Hard layout row fails, or keeps less than `sim_feedback_slack` of its limit | stronger placement pulls between the parts at the ends of the copper the row is attributed to | fewest opens, fewest failing Hard layout rows, largest least slack |

Congestion rounds replace the other rounds for a seed. Power rounds run first, and simulation rounds start from the
best power pass and its pulls.

## The built-in recipes

**small**, the default, suits every board that is not unusually dense. It uses joint placement with pin swaps, two
fanout reseeds, no probe pass, a 240 s finish with up to 256 repair transactions and polish, and it has no
cable-entry requirement, because boards that snap off a panel face each other.

**dense** extends small for boards packed with fine-pitch parts and power trunks, such as a main controller board.
It adds congestion-aware placement (`escape_scale_pct`, `inflation_pct`, `route_demand`, `bin_density`,
`bin_target`), hard clearances around declared fanouts, power nets planned at their width together with the
signals (`co_route_power`, hard at 50 %), critical nets first and cable connectors at a board edge, with a 120 s
finish and 128 repair transactions.

`small` is the starting point. `dense` helps when small leaves opens around crowded packages or when power nets end
up narrow.

## Power rails: `rails = "legacy" | "planned"`

One recipe option switches the way power nets are planned, placed for and polished. `planned` is the default of
`small`; `dense` and a recipe that extends neither keep `legacy`, the behaviour before it, which sets none of the
engine options below. `planned` needs the negotiated router:

| Part | Own option | What it does |
|---|---|---|
| plan at width | (`co_route_power`) | power nets are planned at their preferred width with the signals; `hard_power_width` keeps its meaning |
| priced plan | `rail_orders` (24; `dense`: 4) | engine `RAIL_COST=1`, `RAIL_BEND_NM=1000000`, and the cheapest of N net orders (`RAIL_ORDERS`; 0 = one order) |
| part bodies | `rail_body_pct` (200) | a track of a power net under a part body costs this much more, so it goes round a part instead of between its pads (`RAIL_BODY_PCT`) |
| pad entry | `rail_pad_access` | a wide track may enter a large pad anywhere along its edges, not only at its centre (`RAIL_PAD_ACCESS`) |
| polish | (`polish`) | `POLISH_RAILS=1` where polish is on |
| light pads | `rail_light` | pads that the design says carry under 10 % of the net's root current, or that belong to a part declared as a resistor and state no current, are planned at minimum width (`RAIL_LIGHT_PADS`, per case; listed in case.json `rail_light_pads`). The `width:` rows and the route quality leave narrow track out that serves only such pads |
| refinement | `rail_refine`, `rail_refine_orders` (1), `rail_refine_plans` (150) | after placement, every other rotation and 0.5/1.0 mm shifts of each part on a power net are judged by a plan, and a move is kept when it removes an unplanned, conflicting or strained connection or makes the plan over 2 % cheaper (case.json `placement.rail_refinement`) |
| corridors | `rail_corridors` | placement halos: a part with a power pad keeps the net's preferred width plus two clearances from unrelated parts (case.json `rail_corridors`) |

A part's own option wins over what `rails` implies, both ways (`--no-rail-refine`). `rail_orders` acts only under
`planned` and sets the finish's plan; the refinement has its own, smaller number, because comparing placements needs
one yardstick rather than the best plan. Its budget is a number of plans, so the result does not depend on the
machine. `rail_refine_seconds` (300) is only a safety net; a run that hits it says so. `rail_root` passes a further
planner option and is off by default. `flow.rail_settings` is the whole mapping. A board that routes better the old
way runs with `--rails legacy` or keeps it in a project recipe:

    [recipe.board-x]
    extends = "small"
    rails = "legacy"

## Project recipes

A project adds its own recipes as `[recipe.NAME]` tables in `pcbdc.toml`. Option names are the `Recipe` field names:

    [recipe.tight]
    extends = "dense"          # optional: start from another recipe (built-in or this file's)
    finish_seconds = 300
    repair_trials = 512
    engine_options = { maze_labels = "500000" }

    [recipe.quick]
    extends = "small"
    workers = 2
    finish_seconds = 60

`pcbdc run main --recipe tight` then uses the first one. A project recipe may not reuse a built-in name. Unknown
options, wrong types and out-of-range values are reported as errors before anything runs.

## Run directory

![Run outputs and inspection order](diagrams/run-directory.svg)

    <output>/
      summary.md                  read this first: headline, opens with pads and blockers, limits, next actions
      summary.json                the same, with the bounded detail and the record each fact comes from
      summary-<board>.png         layout pressure heat map with the opens (needs Pillow)
      report.json                 the run: recipe, options, work budgets, every case, summary_lines, failures,
                                  readiness (the layout findings of each compiled board)
      bundles/<board>/            the compiled board; <board>-swaps-s<seed>/ with pin-swaps.json after swaps
      <board>/seed-<N>/case.json  the case report: status, opens, error, every stage row, timing, measurements;
                                  support_paths (the copper of each datasheet need's pair and the rows of its
                                  path_mm and loop_nh limits) and, with --layout-sim, layout_simulation (the
                                  board's analyses evaluated on this seed's routed copper)
      <board>/seed-<N>/final/     the checked result: <board>-routing-NNNN-final-kicad.kicad_pcb with its
                                  .request.json (the bundle it came from), .check.json, .drc.json and pictures
      <board>/seed-<N>/<stage>/   checkpoints and checks of the earlier stages (placement/, finish/, png/, ...)
      profiles/                   the layout profile each case used
      reproduction/source/        the native library of the run; with --replay or above the lean artifact level also
                                  the sources (pcbdc and the project)
      replay.pdcr                 with --replay: sources, engine and command in one package

`summary.md` (described below) is the first file to read. After it comes the `final/` directory of the chosen
seed: its `.kicad_pcb` opens in KiCad, and its `.png` files show each layer. The board must stay inside its run
directory, because export tools find its bundle through the `.request.json` beside it. [formats.md](formats.md),
"The run directory", lists every file and key.

With the default artifact level `lean`, a seed that ends complete is pruned to its result, while partial and failed
seeds keep every stage's files for diagnosis. `--artifacts stages` keeps everything.

`pcbdc clean` lists generated directories and explains which ones the project still needs.
`pcbdc clean --delete` removes eligible directories and logs each deletion. By default, pcbdc retains
recent changes, runs referenced by panel definitions or `panels/boards.json`, and runs associated with
queued or active bridge jobs. See [Commands](reference.md#commands) for the cleanup options.

## Simulating the routed board

`--layout-sim` (recipe option `layout_sim`, off by default) adds the stage `simulate_layout` after a seed is
published. It evaluates the board's declared analyses (`board.circuit.transient`, `.ac`) again with that seed's
saved board in the circuit, its tracks, vias and planes represented as resistance, inductance and capacitance
between the pads ([simulation.md](simulation.md), level 3). The rows, whose ids end in `:layout:<board hash>`, go
into the case report (`layout_simulation`) and into the check's requirements, so a hard expectation that fails on
the routed copper blocks the seed like a failed copper audit. The stage needs ngspice; KiCad's libngspice is found
automatically. Without ngspice the rows are unverified and the run continues. The same evaluation can be run by
hand for any saved board with `pcbdc sim BOARD --layout <run>/<board>/seed-<N>`.

`--sim-feedback N` (recipe option `sim_feedback`, off by default, at most 3, requires `layout_sim`) adds up to N more
passes for a seed whose layout simulation leaves a Hard expectation failing. `--sim-feedback-slack F`
(`sim_feedback_slack`, default 0) also starts a pass for a Hard row that passes with less than F of its limit as
slack. The layout stage then attributes each such row to its copper (`layout_attribution` in the case report, with
proposals in `sim-proposals.json` beside it). The next pass gets stronger placement pulls between the parts at the
ends of the blamed tracks, is placed, routed and simulated again, and the better pass is kept. Only rows on reviewed
models and extracted (not estimated) copper drive a round, and a round with nothing it may act on is skipped with
the reason. `sim_feedback_rounds` in the case report records each round: what was found and changed, whether it was
skipped, the slack before and after, and whether the pass was kept. [simulation.md](simulation.md), "From results
to layout", has the details and an example.

    pcbdc run main --seeds 1 2 --layout-sim --sim-feedback 2

## Diagnosing a run with `summary.md`

Every `pcbdc run` and `pcbdc place` ends by writing `summary.md` and `summary.json` into its directory
(`pcbdc.diagnose`; recipe option `summary`, on by default). It also prints a headline and one line per board:

    Status: Partial | Stage: Fan-out | Next: Move C7 | Goal: Zero opens
    main: opens 2/0/1/0; most frequent U1.51 (USB_DM) on 2 seeds; next: keep C7 out of the front of U1.51, ...

When a board has power nets whose preferred width is above their minimum, the check measures their copper
(`route_quality`, `audits.py`) and the summary shows a line per seed: score, worst detour and its net, share at the
preferred width, width steps, narrow track further than 1.5 mm from a pad of its net, passages between two pads
of another part, and signal detours. The score is a ranking aid in millimetres, lower is better: the sum over the nets of
`(detour - 1) * reference length + narrow track in the open + 0.5 * width steps + 0.3 * pieces under 0.3 mm +
5 * passages between pads`, plus for every signal without a plane its length above 1.5 times its pad spanning tree.
The best seed is the one with the fewest opens, then the fewest failing hard rows, then the
lowest score. The soft rows `detour:<net>` (at most 1.5 times the pad spanning tree) and `necks:<net>` (at most
2 mm narrow in the open, no passage between pads) report per power net, `detour:signals` names the signals that take a
long way round, and none of them blocks. `pcbdc quality RUN_DIR` makes the
same measurement from the saved boards of an existing run.

`pcbdc summary RUN_DIR` writes the same files for an existing run, including older ones, and `--print` shows the
result. The summary is meant to be read instead of the log. For each board it lists, most important first and
capped in length:

1. **Headline**: the status (`Complete`; `Partial`; `Blocked` when every seed has zero opens but a hard
   requirement does not pass; `Failed`), the stage that left most opens, the first action and the goal. Hard
   requirements that do not pass are listed right after the seeds, and the board's line printed at the end says
   `HARD ROWS NOT PASSING`: a seed with zero opens and such a row is not finished.
2. **Next actions**, numbered. `(automatic)` marks options that keep the design's intent, which the run may take
   itself; `(source change)` marks edits to make in the board; `(budget)` marks a larger allotment for a stage
   that ran out while still improving. Each action states its reason from the records.
3. **Opens**, the ones on most seeds first, with the net, the package pad and side (N, E, S, W in the board frame,
   y down), the position, the seeds and the stage that left it. An open is either *a pad with no copper at all*
   (no escape was laid, at fan-out for a fine-pitch package) or *stubs left unjoined* (routing and repair). For a
   pad without copper the summary lists what stands in front of it, nearest first: `via NET 0.75/+0.3` (0.75 mm
   out, 0.3 mm to the side), `track NET`, `pad REF.N` or `REF (free|owned|cell member|fixed) 1.2 mm` (another
   part's courtyard). The router's attempts follow.
4. **Unplanned connections** of the global plan and **distance rows** that fail, with whether both parts are free;
   the placer only pulls such a pair together.
5. **Reproducibility**: whether every stage stopped on a work budget, a plateau or completion, in which case the
   same source, library and options should repeat the result, or whether one stopped on a wall-clock limit, which
   depends on machine load.
6. **Time and limits**, one line per stage: its time over the seeds, what stopped it (work budget, time limit,
   plateau, done), where the time went and whether more allotment would help, with the option to change or the
   reason it would not. For placement the time is broken down into annealing moves against the budget, starts
   without a legal pose, rejected poses and the parts with the most rejections; for the fan-out trial into plans
   and seconds per plan, base against kept plan; for the finish into the global plan's stop, the opens after each
   re-plan round and the repairs.
7. **Early warnings**: compile-level findings (see "Layout readiness" below), members off their slot with the
   placer's reason, and cell copper refused together with the part sitting on it.
8. **Pressure**: courtyard fill per grid cell with the opens counted in it, package sides (pads, blocked by a
   part, leaving on the wrong side, escape ratio, opens) and local nets placed far from their pin.

**Stage allotments.** Placement stops on its move budget (3 M annealing moves, with 120 s only as a fallback), the
fan-out trial on `fanout_trial_seconds`, the global plan on `global_seconds` and `global_iterations`, and the
finish on `finish_expansions`, `finish_seconds` and `negotiated_rounds`. One option scales any of them, work and
time together: `--budget-scale placement=2 --budget-scale finish=1.5` (names `placement`, `fanout_trial`,
`global`, `finish`; in `pcbdc.toml`, `budget_scale = {finish = 1.5}`). More allotment helps only a stage that ran
out while still improving, and the summary says which stages did.

**Reproducing a seed.** A seed gives the same result alone, together with other seeds and in any worker. Every case
starts from the run's engine options and its own layout profile, whatever ran before it in the same process, and
the engine rebuilds its per-design tables for every design it opens. The summary's `Coupling:` and
`Reproducibility:` lines report when recorded options still differed between seeds at their start.

**Escape feedback** (`--escape-feedback N`, off by default, at most 3) applies when the checked board has a pad
with no copper and a free part stands within 2.5 mm in front of it. The seed is then placed and routed again with a
placement halo on those parts (0.5 mm per round, at most 1.5 mm), and the pass with fewer opens is kept. Parts stay
within their windows. `escape_feedback_rounds` in the case report lists the parts, pads, halos and opens of each
round.

**Layout readiness** (`intent.layout_readiness`, shown by `pcbdc check` and recorded per board in `report.json`)
reports authoring problems that affect every placement or routed board: a placement window or a distance rule's
window crowded by the parts it must hold (placement starts then fail with "no legal pose"), a cell slot touching
its owner, cell tracks narrower than their net's minimum (an error, because KiCad rejects every routed board) and a
net wider than one of its pads (which needs a neck).

## Reading the summary lines and a failed case

    sensor s1: 0 opens | 3 DRC warnings | 1.4 min
    keypad s2: 1 opens | decouple | 6 DRC warnings | 1.8 min
    main s3: failed Fresh source placement failed independent acceptance

Each line starts with the board and seed, followed by the opens (unconnected items that KiCad counts) and DRC
errors. Next come the kinds of hard requirement that do not pass, in red: the id before its first `:`, such as
`decouple` or `part`. Soft requirements and DRC warnings follow in yellow, and the case time comes last. Zero
opens with a failing hard requirement is a routed board that does not meet its declared limits, and zero opens
does not mean the board is ready for manufacturing.

For a case that did not finish (`failed`), `case.json` holds the details. Its `status` is `operation-failed`,
`error` names the stage that stopped and why, and `iterations` holds every checked stage row up to it, each with
`accepted` and, for a rejected row, `selection_reasons`. Rows of routing stages also carry their `operation` report
(plan conflicts, repairs, cleanup). `stage_failures` in `report.json` lists stages that failed inside an otherwise
finished case, and `timing` in `case.json` splits the case time by stage.

## Placement only

    pcbdc place main --seeds 1 2 3 4 --recipe dense
    pcbdc place main --seeds 1 --recipe dense --board-files --render --show U1.1 U1.2

`pcbdc place` places each board as the run's placement stage does with the same recipe, without routing, in
seconds per seed (default seed 1). It prints a table of every declared pin-distance constraint (decoupling and pin
proximity) per seed against its limit, with `*` marking a miss, together with each seed's placement status and cell
report, and writes `<output>/<board>/place-check.json`. It also writes `summary.md` with the placement status,
failed starts, distance misses, readiness findings and layout pressure. The options are:

| Option | Effect |
|---|---|
| `--board-files` | writes an unrouted `<board>-placed-seed-N.kicad_pcb` |
| `--render` | writes a picture (`seed-N.png`) and the pose of every part (`seed-N-poses.json`) |
| `--cell-copper` | also lays the cells' copper and reports refusals |
| `--show REF.PIN ...` | prints pad positions |
| `--soft-relations` | does not enforce `relative_placement` as hard ranges |
| `--moves N` | sets the annealing budget (default 3 000 000) |

Placement only is a quick way to screen a floorplan change before spending routing time on it.
