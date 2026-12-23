#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The `pcbdc` command: one subcommand per row of `commands()`, from running a whole board to pricing it.

    pcbdc run core --seeds 1 2                  # compile, place, route and check, seed by seed (docs/flow.md)
    pcbdc --project ../my-board compile core --output out/core
    pcbdc cost --order A=core,keys              # pass-through: everything after the name goes to pcbdc.jlc

Each row of `commands()` names a subcommand, its one-line help and the function that implements it. A row with
`options` gets its arguments parsed here; a row without forwards everything after the command name verbatim
(options and `-h` included) to the module that owns it. Commands that produce a report print a few summary lines;
`--json` prints the whole report instead. Every function imports what it needs itself, so a light
command such as `pcbdc parts` loads neither the native library nor Pillow.

Parts
  1. The command table and main
  2. Commands that run the flow, the checks and the tools of other modules (pass-through)
  3. Commands on a compiled bundle
  4. Build, self-test and replay
  5. Summaries of the reports: compile_summary, native_summary, attempt_summary, check_summary, ...
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from pcbdc.board import Report

# ---- Part 1: the command table and main -----------------------------------------------------------------------


class Command(NamedTuple):
    name: str
    help: str
    run: Callable[[argparse.Namespace], Any]  # run(args) -> exit status, or a result to print as JSON
    options: Callable[[argparse.ArgumentParser], None] | None = (
        None  # options(parser) adds the arguments; None = pass everything through
    )


def commands() -> list[Command]:
    """The subcommands, in the order `pcbdc --help` lists them."""
    return [
        Command('run', 'compile, place, route and check boards seed by seed, as a recipe says', run_flow),
        Command(
            'check',
            'the check in seconds: netlist, power budget, limits and circuit rows, no engine',
            check,
            check_options,
        ),
        Command('place', 'placement only: distance report and placed KiCad boards (pcbdc.flow)', run_flow),
        Command('recipes', 'list the run recipes and the values they set (pcbdc.flow)', run_flow),
        Command(
            'summary', 'what a run found and what to do next: summary.md of a run directory (pcbdc.diagnose)', summary
        ),
        Command(
            'quality', 'route quality of the routed boards of a run, measured from the files (pcbdc.diagnose)', quality
        ),
        Command('compile', 'compile a board of the project into a bundle directory', compile_board, compile_options),
        Command('circuit', 'circuit report of a board or a system (pcbdc.circuit)', circuit),
        Command('sim', 'simulate the declared analyses of a board with ngspice (pcbdc.sim)', sim),
        Command('receipts', 'receipts of the function checks of a board (pcbdc.functions)', receipts),
        Command('inspect', 'report of a bundle or a saved candidate', inspect_bundle, bundle_options),
        Command('review', 'save, export and render a bundle or a saved candidate', review, bundle_options),
        Command('route', 'place if needed, route exactly, export and check with KiCad', route, route_options),
        Command('global', 'place if needed, plan globally, export and render the guides', global_plan, global_options),
        Command(
            'finish', 'one finishing case with the default policy; `run` is the full recipe', finish, finish_options
        ),
        Command('panel', 'several checked boards on one panel: tabs, mouse bites, channels (pcbdc.panel)', panel),
        Command(
            'export',
            'fabrication and assembly files of a checked board or panel, with a manifest (pcbdc.export)',
            export,
        ),
        Command('handoff', 'review pack of a routed board and whether it is complete (pcbdc.handoff)', handoff),
        Command('clean', 'list or delete generated directories that nothing current uses (pcbdc.clean)', clean),
        Command('benchmark', 'time repeated geometry queries on a bundle', benchmark, benchmark_options),
        Command('replay', 'pack, inspect or run a self-contained replay package', replay, replay_options),
        Command('build', 'configure and build the native library with CMake', build, build_options),
        Command('selftest', 'run the test suite and record machine and source identities', selftest, selftest_options),
        Command('bridge', 'file-based job queue for the machine with the engine and KiCad (pcbdc.bridge)', bridge),
        Command('parts', 'JLCPCB parts index: update, status, show, alt, find, compare, bom (pcbdc.jlc)', parts),
        Command('cost', 'JLC assembly cost of board sets grouped by function (pcbdc.jlc)', cost),
    ]


def main(argv: list[str] | None = None) -> int:
    """Run one pcbdc command line; returns the exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    project, rest = _global_options(argv)
    table = {c.name: c for c in commands()}
    if rest and rest[0] in table and table[rest[0]].options is None:
        args = argparse.Namespace(command=rest[0], project=project, arguments=rest[1:])
    else:
        args = parser().parse_args(argv)
    result = table[args.command].run(args)
    if isinstance(result, int):
        return result
    if result is not None:
        print(json.dumps(result, indent=2))
    return 0


def parser() -> argparse.ArgumentParser:
    """The argument parser built from `commands()`."""
    from pcbdc import __version__

    top = argparse.ArgumentParser(prog='pcbdc', description='pcbdc: PCB design compiler')
    top.add_argument('--version', action='version', version=f'pcbdc {__version__}')
    top.add_argument('--project', type=Path, help='hardware project directory (with pcbdc.toml)')
    sub = top.add_subparsers(dest='command', required=True, metavar='COMMAND')
    for command in commands():
        item = sub.add_parser(command.name, help=command.help, description=command.help, add_help=bool(command.options))
        if command.options:
            command.options(item)
        else:
            item.add_argument('arguments', nargs=argparse.REMAINDER)
    return top


def _global_options(argv):
    """(project, the rest of argv) after the --project option that may come before the command name."""
    project, index = None, 0
    while index < len(argv):
        word = argv[index]
        if word == '--project' and index + 1 < len(argv):
            project, index = Path(argv[index + 1]), index + 2
        elif word.startswith('--project='):
            project, index = Path(word.partition('=')[2]), index + 1
        else:
            break
    return project, argv[index:]


# ---- Part 2: commands that run the flow, the checks and the tools of other modules (pass-through) --------------


def run_flow(args: argparse.Namespace) -> int:
    from pcbdc import flow

    _select_project(args)
    return flow.main([args.command, *args.arguments])


def summary(args: argparse.Namespace) -> int:
    from pcbdc.diagnose import main as summary_main

    return summary_main(args.arguments)


def quality(args: argparse.Namespace) -> int:
    from pcbdc.diagnose import quality_main

    return quality_main(args.arguments)


def check_options(p: argparse.ArgumentParser) -> None:
    p.add_argument('boards', nargs='+', metavar='BOARD', help='board names or modules in the selected project')
    p.add_argument(
        '--fail-unchecked',
        action='store_true',
        help='fail a board when an area of its circuit coverage is unchecked (nothing in it is checked)',
    )
    p.add_argument(
        '--require-covered',
        nargs='+',
        metavar='AREA',
        default=[],
        help='fail a board when one of these areas of its circuit coverage has anything uncovered, for example '
        'backfeed exposed source_states bypasses critical_nets signal_paths ground_pads; each uncovered name is printed',
    )


def check(args: argparse.Namespace) -> int:
    """Build each board, run Board.check() and decide every requirement the compiler decides from the netlist
    (the circuit rows, the checked annotations, the compile-time impedance rows), without the engine or a
    simulator. One line per problem and per Hard row that fails or is unverified, then one line per board and
    the counts. Exit status 1 when any board fails: a DesignError or a missing asset, at build or at check, or a
    Hard row that does not pass (an unverified one blocks too, as it blocks after compiling). One line per board
    says what the circuit checks cover (pcbdc.circuit.report.coverage); with --fail-unchecked an unchecked area
    fails the board, with --require-covered so does a named area with anything uncovered, else coverage never
    changes the exit status. A board with part cards (Board.part_spec) gets one
    line from its receipt (`pcbdc parts verify`, pcbdc.specs): a current receipt with a failing card fails the board;
    a missing or stale one is said and changes nothing."""
    from pcbdc.board import DesignError
    from pcbdc.circuit.report import AREAS, coverage, coverage_line, unchecked
    from pcbdc.project import Project
    from pcbdc.specs import receipt_line

    required = getattr(args, 'require_covered', None) or []
    if unknown := sorted(set(required) - set(AREAS)):
        print(f'no coverage area {", ".join(unknown)}; the areas are {", ".join(AREAS)}')
        return 2
    _select_project(args)
    project = Project.open()
    failed = problems = unverified = 0
    with project.activate():
        for name in args.boards:
            try:
                module = project.module(name)
            except ModuleNotFoundError as error:
                if not str(error.name or '').endswith('.' + name):
                    raise  # a missing import inside the board file: the traceback says where
                failed, problems = failed + 1, problems + 1
                print(f'{name}: no such board in {project.root}')
                continue
            try:
                board = module.build()
                result = board.check()
                blocking = netlist_blocking(board, project)
                covered = coverage(board)
            except (DesignError, FileNotFoundError) as error:  # a declaration, or a missing asset
                lines = [line for line in str(error).splitlines() if line.strip()] or ['DesignError']
                failed, problems = failed + 1, problems + len(lines)
                print('\n'.join(f'{name}: {line}' for line in lines))
                continue
            fails = [row for row in blocking if row['status'] == 'fail']
            for row in blocking:
                print(f'{name}: {row["status"]} {row["id"]}: {" ".join(str(row.get("reason", "")).split())}')
            for note in board_notes(board):
                print(f'{name}: note {note["id"]}: {note["text"]}')
            print(f'{name}: {coverage_line(board, covered)}')
            cards = card_state(board, name, project)
            if cards['state'] != 'none':
                print(f'{name}: {receipt_line(cards)}')
            for row in cards['rows'] if cards['state'] == 'fail' else ():
                for line in (x for x in row['lines'] if x['status'] == 'fail'):
                    print(f'{name}: fail part-card:{row["ref"]} {row.get("lcsc") or row["code"]}: {line["what"]}: '
                          f'{line["said"]}')  # fmt: skip
                    problems += 1
            card_fails = cards['state'] == 'fail'
            gap = getattr(args, 'fail_unchecked', False) and bool(unchecked(covered))
            short = [line for line in covered if line['area'] in required and line['missing']]
            for line in short:
                print(f'{name}: uncovered {line["area"]}: {", ".join(line["missing"])}: {line["remedy"]}')
            layout_errors = 0
            for row in layout_rows(name, project):
                print(f'{name}: {row["severity"]} {row["id"]}: {row["text"]}')
                layout_errors += row['severity'] == 'error'
            if layout_errors:
                failed, problems = failed + 1, problems + layout_errors
            failed += bool(blocking or gap or short or card_fails)
            problems, unverified = problems + len(fails), unverified + len(blocking) - len(fails)
            assemblies = result.get('assemblies')
            verdict = (
                f'failed, {_count(len(fails), "hard row")} failing, {len(blocking) - len(fails)} unverified'
                if blocking
                else 'failed, circuit coverage unchecked'
                if gap
                else f'failed, circuit coverage incomplete: {", ".join(line["area"] for line in short)}'
                if short
                else 'failed, a part card fails'
                if card_fails
                else 'passed'
            )
            print(
                f'{name}: {verdict}, {_count(result["components"], "component")}, {_count(result["nets"], "net")}'
                + (f', assemblies {", ".join(assemblies)}' if assemblies else '')
            )
    print(
        f'{_count(len(args.boards), "board")} checked: {len(args.boards) - failed} passed, {failed} failed, '
        + _count(problems, 'problem')
        + (f', {unverified} unverified' if unverified else '')
    )
    return 1 if failed else 0


def card_state(board: Any, name: str, project: Any) -> Report:
    """The part-card receipt of a board (pcbdc.specs.receipt_state), read without the parts index."""
    from pcbdc.specs import receipt_state

    selections = json.loads(project.selections.read_text()) if project.selections.exists() else None
    return receipt_state(board, name, selections, project.root)


def board_notes(board: Any) -> list[Report]:
    """Findings that are no failure but change what to expect of a placement: distance rules between two free
    parts, which the placer pulls on but does not hold (intent.loose_relations)."""
    from pcbdc.board import At
    from pcbdc.intent import loose_relations

    fixed = {ref for ref, c in board.components.items() if isinstance(c.placement, At)}
    intent = board.intent
    return loose_relations(intent.get('pin_proximity', []), intent.get('relative_placement', []),
                           intent.get('cells', []), fixed)  # fmt: skip


def layout_rows(name: str, project: Any) -> list[Report]:
    """The layout readiness findings of a board (intent.layout_readiness on its compiled design): an error is an
    authoring mistake that would fail every routed board or placement; notes are left out here. When the board
    does not compile here (a missing asset), one note says the layout checks were skipped."""
    from pcbdc.compiler import compile_design
    from pcbdc.intent import layout_readiness

    try:
        design, _ = compile_design(name, project=project.root)
    except Exception as error:  # the netlist check above already reported what a board author must fix
        return [dict(severity='note', id='layout', text=f'layout checks skipped: {type(error).__name__}: {error}')]
    return [r for r in layout_readiness(design) if r['severity'] != 'note']


def netlist_blocking(board: Any, project: Any = None) -> list[Report]:
    """The verdict rows of the board's Hard requirements that the compiler decides from the netlist and that do
    not pass, computed here as the compiler computes them (annotations.findings on the board and its power tree;
    with the project, the distances fixed geometry decides, from the board's footprints)."""
    from pcbdc.annotations import findings

    rows = findings(board, board.power_tree() if hasattr(board, 'power_tree') else None)
    if board.intent.get('pin_proximity') and project is not None:  # distances that fixed geometry decides
        from pcbdc.compiler import fixed_distances, geometry_of

        rows += fixed_distances(board, *geometry_of(board, project))
    return blocking_rows(board.intent.get('requirements', []), rows)


def circuit(args: argparse.Namespace) -> int:
    from pcbdc.circuit.__main__ import main as circuit_main

    _select_project(args)
    return circuit_main(args.arguments, prog='pcbdc circuit')


def sim(args: argparse.Namespace) -> int:
    from pcbdc.sim.feedback import main as sim_main

    _select_project(args)
    return sim_main(args.arguments, prog='pcbdc sim')


def receipts(args: argparse.Namespace) -> int:
    from pcbdc.functions import main as receipts_main

    _select_project(args)
    return receipts_main(args.arguments, prog='pcbdc receipts')


def parts(args: argparse.Namespace) -> int:
    from pcbdc import jlc

    _select_project(args)
    return jlc.parts_main(args.arguments) or 0


def cost(args: argparse.Namespace) -> int:
    from pcbdc import jlc

    _select_project(args)
    return jlc.cost_main(args.arguments) or 0


def panel(args: argparse.Namespace) -> int:
    from pcbdc.panel import main as panel_main

    _select_project(args)
    return panel_main(args.arguments)


def handoff(args: argparse.Namespace) -> int:
    from pcbdc.handoff import main as handoff_main

    _select_project(args)
    return handoff_main(args.arguments, prog='pcbdc handoff')


def export(args: argparse.Namespace) -> int:
    from pcbdc.export import main as export_main

    _select_project(args)
    return export_main(args.arguments, prog='pcbdc export')


def clean(args: argparse.Namespace) -> int:
    from pcbdc.clean import main as clean_main

    _select_project(args)
    return clean_main(args.arguments)


def _count(number, word):
    """'1 net', '2 nets'."""
    return f'{number} {word}' + ('' if number == 1 else 's')


def _select_project(args):
    """Make --project the project that Project.open() finds, here and in worker processes."""
    if args.project is not None:
        os.environ['PCBDC_PROJECT'] = str(args.project.resolve())


def bridge(args: argparse.Namespace) -> int:
    from pcbdc.bridge.bridge import main as bridge_main

    arguments = args.arguments
    if args.project and arguments:
        arguments = [arguments[0], '--project', str(args.project), *arguments[1:]]
    return bridge_main(arguments)


# ---- Part 3: commands on a compiled bundle ----------------------------------------------------------------------


# Each command here prints a few summary lines (the functions of Part 5) and, with --json, its whole report
# as JSON instead.


def json_option(p: argparse.ArgumentParser) -> None:
    p.add_argument('--json', action='store_true', help='print the whole report as JSON instead of a summary')


def compile_options(p: argparse.ArgumentParser) -> None:
    p.add_argument('board', help='board name or module in the selected project')
    p.add_argument('--output', type=Path, required=True)
    json_option(p)


def compile_board(args: argparse.Namespace) -> Report | int:
    from pcbdc.compiler import write_bundle

    report = write_bundle(args.board, args.output, project=args.project)
    return _show(args, report, lambda r: compile_summary(r, args.output))


def bundle_options(p: argparse.ArgumentParser) -> None:
    p.add_argument('bundle', type=Path)
    p.add_argument('--state', type=Path)
    json_option(p)


def inspect_bundle(args: argparse.Namespace) -> Report | int:
    return _show(args, _on_candidate(args, lambda db, candidate: candidate.report()), native_summary)


def benchmark_options(p: argparse.ArgumentParser) -> None:
    """The bundle options without --json: the timings are printed as JSON."""
    p.add_argument('bundle', type=Path)
    p.add_argument('--state', type=Path)
    p.add_argument('--repeat', type=int, default=10000)


def benchmark(args: argparse.Namespace) -> Report:
    return _on_candidate(args, lambda db, candidate: candidate.benchmark(args.repeat))


def review(args: argparse.Namespace) -> Report | int:
    return _show(args, _on_candidate(args, lambda db, candidate: _save_attempt(args, db, candidate)), attempt_summary)


def route_options(p: argparse.ArgumentParser) -> None:
    bundle_options(p)
    p.add_argument('--seconds', type=float, default=1)
    p.add_argument('--expansions', type=int, default=100000)
    p.add_argument('--seed', type=int, default=0)
    p.add_argument('--predicates', type=int, default=1000000)
    p.add_argument('--grid-mm', type=float, default=0.1)
    p.add_argument('--via-cost-mm', type=float, default=2)
    p.add_argument('--fresh', action='store_true', help='Discard reusable copper for this evaluation')
    p.add_argument(
        '--backbone-only', action='store_true', help='Route only nets requiring explicit copper, before ordinary access'
    )
    p.add_argument('--no-cache', action='store_true', help='Use exhaustive geometry checks and discard reusable copper')
    p.add_argument(
        '--no-check', action='store_true', help='Explicit native-only diagnostic; never a checked completion'
    )


def route(args: argparse.Namespace) -> Report | int:
    def work(db, candidate):
        if args.state is None:
            _place(candidate, args.seed, 'Detailed routing')
        _route_cancellable(candidate, args)
        return _save_attempt(args, db, candidate)

    return _show(args, _on_candidate(args, work), attempt_summary)


def global_options(p: argparse.ArgumentParser) -> None:
    bundle_options(p)
    p.add_argument('--grid-mm', type=float, choices=(0.1, 0.2), default=0.1)
    p.add_argument('--seconds', type=float, default=5)
    p.add_argument('--expansions', type=int, default=100000000)
    p.add_argument('--connection-expansions', type=int, default=1000000)
    p.add_argument('--iterations', type=int, default=8)
    p.add_argument('--seed', type=int, default=1)


def global_plan(args: argparse.Namespace) -> Report | int:
    from pcbdc.check import export_kicad
    from pcbdc.project import ENGINE_ROOT
    from pcbdc.views import render_global

    def work(db, candidate):
        if args.state is None:
            placement = candidate.place(seed=args.seed)
            if candidate.placement_report()['status'] != 'native-legalized':
                raise RuntimeError('Global planning requires a legal placement: ' + json.dumps(placement))
        plan = candidate.global_plan(
            grid_nm=round(args.grid_mm * 1e6),
            seconds=args.seconds,
            expansions=args.expansions,
            connection_expansions=args.connection_expansions,
            iterations=args.iterations,
            seed=args.seed,
            cache_directory=ENGINE_ROOT / '.cache/global',
        )
        stem = _next_stem(db.path, f'{db.design["name"]}-global')
        candidate.save(db.path / (stem + '.pcst'))
        guides = candidate.global_guides()
        (db.path / (stem + '.guides.json')).write_text(json.dumps(guides, indent=2) + '\n')
        exported = export_kicad(candidate, db.path / (stem + '.kicad_pcb'), global_guides=guides)
        result = dict(
            global_plan=plan,
            export={k: v for k, v in exported.items() if k != 'pad_positions'},
            render=render_global(candidate, guides, db.path / (stem + '.png')),
        )
        (db.path / (stem + '.attempt.json')).write_text(json.dumps(result, indent=2) + '\n')
        return result

    return _show(args, _on_candidate(args, work), global_summary)


def finish_options(p: argparse.ArgumentParser) -> None:
    bundle_options(p)
    p.add_argument('--output', type=Path)
    p.add_argument('--seed', type=int, default=1)
    p.add_argument('--seconds', type=float, default=10)
    p.add_argument('--global-grid-mm', type=float, choices=(0.1, 0.2), default=0.2)
    p.add_argument('--global-seconds', type=float, default=30)
    p.add_argument('--global-iterations', type=int, default=4)


def finish(args: argparse.Namespace) -> Report | int:
    from pcbdc.project import ENGINE_ROOT
    from pcbdc.stages import run_case

    def work(db, candidate):
        policy = json.loads((ENGINE_ROOT / 'benchmarks/default-policy.json').read_text())
        policy['finish']['seconds'] = args.seconds
        policy['global'].update(
            grid_nm=round(args.global_grid_mm * 1e6), seconds=args.global_seconds, iterations=args.global_iterations
        )
        if args.state is None:
            _place(candidate, args.seed, 'Finishing')
        output = args.output
        if output is None:
            sequence = 1
            while (db.path / f'finish-{sequence:04d}').exists():
                sequence += 1
            output = db.path / f'finish-{sequence:04d}'
        if output.exists() and any(output.iterdir()):
            raise ValueError('Use an empty finish output directory to preserve earlier checkpoints')
        return output, run_case(candidate, output, policy, args.seed)

    output, report = _on_candidate(args, work)
    print(json.dumps(report, indent=2) if args.json else '\n'.join(finish_summary(report, output)))
    return 0 if case_finished(report) else 1


def case_finished(report: Report) -> bool:
    """True when a finishing case ended on a board KiCad found complete, with no blocking requirement. Anything
    else (a placement the check refused, opens, DRC errors, a Hard row that does not pass) is exit status 1."""
    last = next((row['check'] for row in reversed(report.get('iterations', [])) if row.get('check')), {})
    return report.get('outcome') == 'checked-routing-complete' and not last.get('blocking_requirements')


def _show(args, report, summary):
    """The report itself for main() to print as JSON with --json; else print summary(report) and return 0."""
    if args.json:
        return report
    print('\n'.join(summary(report)))
    return 0


def _on_candidate(args, work):
    """work(db, candidate) on the bundle and the saved state the arguments name."""
    from pcbdc.engine import Database

    with Database(args.bundle) as db, db.candidate(args.state) as candidate:
        return work(db, candidate)


def _place(candidate, seed, what):
    placement = candidate.place(seed=seed)
    if placement['status'] != 'native-legalized':
        raise RuntimeError(f'{what} requires a legal placement: ' + json.dumps(placement))


def _route_cancellable(candidate, args):
    """Route in a worker thread, so the main thread answers Ctrl-C; cancelling keeps the committed copper."""
    from concurrent.futures import ThreadPoolExecutor

    from pcbdc.engine import Cancellation

    with Cancellation() as cancel, ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(
            candidate.route,
            seconds=args.seconds,
            expansions=args.expansions,
            predicates=args.predicates,
            seed=args.seed,
            grid_nm=round(args.grid_mm * 1e6),
            via_cost_nm=round(args.via_cost_mm * 1e6),
            fresh=args.fresh,
            cache=not args.no_cache,
            cancel=cancel,
            backbone_only=args.backbone_only,
        )
        try:
            future.result()
        except KeyboardInterrupt:
            cancel.request()
            print('Cancelling native work; saving the committed partial result.', file=sys.stderr)
            future.result()


def _save_attempt(args, db, candidate):
    """Save the candidate, export and render it beside the bundle; `route` also checks it with KiCad."""
    from pcbdc.check import check_kicad, export_kicad
    from pcbdc.views import render

    kind = 'routing' if len(candidate.copper()) else 'placement'
    stem = _next_stem(db.path, f'{db.design["name"]}-{kind}')
    candidate.save(db.path / (stem + '.pcst'))
    exported = export_kicad(candidate, db.path / (stem + '.kicad_pcb'))
    result = dict(
        native=candidate.report(),
        export={k: v for k, v in exported.items() if k != 'pad_positions'},
        render=render(candidate, db.path / (stem + '.png')),
    )
    if args.command == 'route' and not args.no_check:
        result['check'] = check_kicad(db.path / (stem + '.kicad_pcb'))
    (db.path / (stem + '.attempt.json')).write_text(json.dumps(result, indent=2) + '\n')
    return result


def _next_stem(directory, prefix):
    sequence = 1
    while (directory / f'{prefix}-{sequence:04d}-native.pcst').exists():
        sequence += 1
    return f'{prefix}-{sequence:04d}-native'


# ---- Part 4: build, self-test and replay ------------------------------------------------------------------------


def build_options(p: argparse.ArgumentParser) -> None:
    p.add_argument('--jobs', type=int, default=min(os.cpu_count() or 4, 8))
    p.add_argument(
        '--configure-arg', action='append', default=[], help='extra CMake setting, e.g. --configure-arg=-DX=Y'
    )


def build(args: argparse.Namespace) -> int:
    build_native(args.jobs, args.configure_arg)
    return 0


def build_native(jobs: int, configure_args: Sequence[str] = ()) -> None:
    """Configure and build the native library of this checkout with CMake into `build_root()`."""
    import subprocess

    from pcbdc.project import ENGINE_ROOT, build_root

    if not (ENGINE_ROOT / 'native').is_dir():
        raise SystemExit('pcbdc build needs a pcbdc source checkout (with native/)')
    configure = ['cmake', '-S', str(ENGINE_ROOT), '-B', str(build_root()), '-DCMAKE_BUILD_TYPE=Release']
    subprocess.run([*configure, *configure_args], check=True)
    subprocess.run(['cmake', '--build', str(build_root()), '-j', str(jobs)], check=True)


def selftest_options(p: argparse.ArgumentParser) -> None:
    p.add_argument('--output', type=Path, required=True, help='new directory for tests.log and report.json')


def selftest(args: argparse.Namespace) -> int:
    """Run the test suite of this checkout; report.json records the machine, the source digests and whether
    the sources stayed unchanged while the tests ran."""
    import subprocess
    import time

    from pcbdc.artifacts import source_inventory
    from pcbdc.project import machine_profile
    from pcbdc.project import ENGINE_ROOT

    if not (ENGINE_ROOT / 'tests').is_dir():
        raise SystemExit('pcbdc selftest needs a pcbdc source checkout (with tests/)')
    args.output.mkdir(parents=True, exist_ok=False)
    sources = source_inventory()
    start = time.monotonic()
    env = dict(os.environ, PYTHONPATH=str(ENGINE_ROOT / 'python'))
    with (args.output / 'tests.log').open('w') as log:
        result = subprocess.run(
            [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-v'],
            cwd=ENGINE_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    report = dict(
        returncode=result.returncode,
        elapsed_s=time.monotonic() - start,
        machine=machine_profile(),
        sources=sources,
        source_unchanged=sources == source_inventory(),
    )
    (args.output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    return result.returncode or (0 if report['source_unchanged'] else 1)


def replay_options(p: argparse.ArgumentParser) -> None:
    commands = p.add_subparsers(dest='replay_command', required=True)
    pack = commands.add_parser('pack', help='pack the lineage a JSON spec describes')
    pack.add_argument('spec', type=Path)
    pack.add_argument('--output', type=Path, required=True)
    inspect = commands.add_parser('inspect', help='verify a package and summarise it')
    inspect.add_argument('package', type=Path)
    inspect.add_argument('--json', action='store_true', help='Emit the full verified manifest for jq/tools')
    rerun = commands.add_parser('run', help='run the steps of a package again')
    rerun.add_argument('package', type=Path)
    rerun.add_argument('--output', type=Path, required=True)
    rerun.add_argument('--details', action='store_true', help='Regenerate optional detailed diagnostic geometry')


def replay(args: argparse.Namespace) -> Report | int:
    from pcbdc import replay as replays

    if args.replay_command == 'pack':
        return replays.pack(args.output, **json.loads(args.spec.read_text()))
    if args.replay_command == 'inspect':
        result = replays.inspect(args.package)
        if not args.json:
            result = {k: v for k, v in result.items() if k != 'files'} | dict(files=len(result['files']))
        return result
    result = replays.run(args.package, args.output, details=args.details)
    print(json.dumps(result, indent=2))
    return 1 if any(s['status'] == 'failed' for s in result['steps']) else 0


# ---- Part 5: summaries of the reports ------------------------------------------------------------------------
#
# A few lines per report, for a person reading the terminal; --json prints the report itself. Each line names
# one finding, so that nothing that needs attention is hidden behind a count.


def compile_summary(report: Report, bundle: Path) -> list[str]:
    """The board and its counts, where the bundle is, then one line per finding: layout conflicts, compatibility
    issues and hard requirements that the compiler decided (from the netlist) and that do not pass."""
    lines = [
        f'{report["board"]}: compiled, {_count(report["components"], "component")}, '
        f'{_count(report["pads"], "pad")}, {_count(report["nets"], "net")}, {_count(report["layers"], "layer")}',
        f'bundle: {Path(bundle).resolve()}',
    ]
    findings = [
        f'layout {item.get("severity", "")}: {item.get("id", "")}: {item.get("text", "")}'
        for item in report.get('layout', [])
    ]
    findings += [_compatibility_line(item) for item in report.get('compatibility', {}).get('issues', [])]
    findings += [f'blocking: {row["id"]}: {row["status"]}: {row.get("reason", "")}' for row in compile_blocking(bundle)]
    findings += [f'note: {item["id"]}: {item["text"]}' for item in compile_notes(bundle)]
    return lines + (findings or ['no findings'])


def _compatibility_line(issue):
    """'compatibility: R1.3: unbound physical pad (isolated obstacle)' from one compatibility issue."""
    subject = issue.get('ref', issue.get('footprint', '?')) + (f'.{issue["pad"]}' if 'pad' in issue else '')
    rest = {k: v for k, v in issue.items() if k not in ('ref', 'pad', 'footprint', 'feature', 'status')}
    detail = ', '.join(([str(issue['status'])] if 'status' in issue else []) + [f'{k} {v}' for k, v in rest.items()])
    return f'compatibility: {subject}: {issue.get("feature", "")}' + (f' ({detail})' if detail else '')


# The checks whose requirements the compiler decides (impedance also has a saved-board decider: a declared width
# that misses its target blocks before routing).
COMPILE_DECIDED = ('netlist', 'impedance')
# Checks the compiler decides only where it can: a pin-proximity row exists when fixed geometry bounds the
# distance (it blocks then if it fails); without a row the saved board decides it.
COMPILE_DECIDED_WHERE_FIXED = ('pin-proximity',)


def compile_blocking(bundle: Path) -> list[Report]:
    """The verdict rows of the hard requirements decided at compile time that do not pass, read from the
    bundle's design.json (and the distances its fixed geometry decides); a requirement without a row is
    unverified."""
    from pcbdc.compiler import decided_distances

    design = json.loads((Path(bundle) / 'design.json').read_text())
    intent = json.loads(design.get('intent_json') or '{}')
    rows = [*intent.get('annotation_findings', []), *decided_distances(design)]
    return blocking_rows(intent.get('requirements', []), rows)


def compile_notes(bundle: Path) -> list[Report]:
    """board_notes from a bundle's design.json: the distance rules between two parts that both stay free."""
    from pcbdc.intent import loose_relations

    design = json.loads((Path(bundle) / 'design.json').read_text())
    intent = json.loads(design.get('intent_json') or '{}')
    fixed = {c['reference'] for c in design.get('components', []) if c.get('domain', {}).get('kind') == 'Fixed'}
    return loose_relations(intent.get('pin_proximity', []), intent.get('relative_placement', []),
                           intent.get('cells', []), fixed)  # fmt: skip


def blocking_rows(requirements: Sequence[Report], findings: Sequence[Report]) -> list[Report]:
    """The rows of the Hard requirements in COMPILE_DECIDED whose verdict is not pass, in requirement order; a
    requirement without a row is unverified ('no verdict'). Both `pcbdc compile` and `pcbdc check` block on them."""
    rows = {row['id']: row for row in findings}
    blocking = []
    for requirement in requirements:
        if requirement.get('cls') != 'hard':
            continue
        if requirement.get('check') in COMPILE_DECIDED_WHERE_FIXED and requirement['id'] in rows:
            if rows[requirement['id']]['status'] != 'pass':
                blocking.append(rows[requirement['id']])
            continue
        if requirement.get('check') not in COMPILE_DECIDED:
            continue
        row = rows.get(requirement['id'], dict(id=requirement['id'], status='unverified', reason='no verdict'))
        if row['status'] != 'pass':
            blocking.append(row)
    return blocking


def native_summary(report: Report) -> list[str]:
    """The engine's report of a state: placement status, routing outcome and the engine's own count of
    unresolved pads (KiCad's check decides whether the board is complete)."""
    routing = report.get('routing', {})
    lines = [f'state {str(report.get("physical_digest", "?"))[:12]}: {report.get("status", "?")}']
    if routing.get('outcome'):
        lines.append(
            f'engine count: {routing["outcome"]}, {routing.get("unresolved_pads")} pads unresolved, '
            f'{routing.get("termination")} (not checked: `pcbdc route` checks with KiCad)'
        )
    return lines


def attempt_summary(report: Report) -> list[str]:
    """`review` and `route`: the state, the files written beside the bundle and, after `route`, KiCad's check."""
    png = report.get('render', {}).get('png', '')
    lines = native_summary(report.get('native', {}))
    lines.append(f'board: {png[: -len(".png")] + ".kicad_pcb" if png.endswith(".png") else "?"}')
    lines.append(f'picture: {png}')
    if report.get('check'):
        lines += check_summary(report['check'])
    return lines


def check_summary(check: Report) -> list[str]:
    """KiCad's verdict: status, opens and DRC counts, then one line per blocking requirement."""
    lines = [
        f'KiCad check: {check.get("status")}, {check.get("missing_connection_records")} opens, '
        f'{check.get("physical_errors")} DRC errors, {check.get("warnings")} DRC warnings'
    ]
    lines += [f'blocking: {r.get("id")}: {r.get("status")}' for r in check.get('blocking_requirements', [])]
    return lines


def global_summary(report: Report) -> list[str]:
    """`global`: the plan's outcome and the files it wrote."""
    plan, png = report.get('global_plan', {}), report.get('render', {}).get('png', '')
    words = ', '.join(f'{k} {plan[k]}' for k in ('status', 'outcome', 'termination') if k in plan)
    return [f'global plan: {words or "done"}', f'picture: {png}']


def finish_summary(report: Report, output: Path) -> list[str]:
    """`finish`: the case outcome, its directory and the check of its last pass."""
    iterations = report.get('iterations', [])
    lines = [
        f'{report.get("board")} seed {report.get("seed")}: {report.get("outcome", "?")}, '
        f'{len(iterations)} pass{"es" if len(iterations) != 1 else ""} in {output}'
    ]
    last = next((row['check'] for row in reversed(iterations) if row.get('check')), None)
    return lines + (check_summary(last) if last else [])


if __name__ == '__main__':
    from pcbdc.engine import UnsupportedError

    try:
        raise SystemExit(main())
    except UnsupportedError as error:
        print(json.dumps(dict(outcome=error.outcome, reason=str(error)), indent=2))
        raise SystemExit(2)
