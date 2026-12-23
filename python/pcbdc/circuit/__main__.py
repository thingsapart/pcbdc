# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""python -m pcbdc.circuit: the circuit report of a board, or of what a system module gives, in the active project.

    python -m pcbdc.circuit BOARD [--variant V] [--design PATH] [--selections] [-o DIRECTORY]
    python -m pcbdc.circuit --system MODULE[:FUNCTION] [-n NAME] [-o DIRECTORY]
    ... --parts MODULE[:TABLE] --substitute REF=NAME [--substitute REF=NAME ...]
    ... --bringup DIRECTORY           # also first-power-on.md and .json there (bringup.py)

BOARD: a board module; its build() is evaluated on its source netlist, or with --design on the wiring of a
compiled or routed design of the same board (design.json or its bundle directory). --system: FUNCTION (default
`system`) of the module returns what to report: a row source (.name, .findings()) or a list of boards and row
sources. --substitute: what if the part NAME were fitted at REF (BOARD/REF or PATH/REF in a system); NAME is
looked up in TABLE of the project module MODULE (else an importable module): a dict, a function of the name, or
without TABLE the module's attribute NAME; it gives a Part, a Device or an options.Substitute. The report then
leads with what changes. Prints the report (report.py's markdown); with -o DIRECTORY (relative to the project)
writes NAME-circuit.json and .md there instead and prints the summary. Exit status 1 when a hard row does not pass.

Parts: main (the command line), parts (the --substitute table).
"""

from __future__ import annotations

import argparse
import importlib
import json
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from pcbdc.board import DesignError
from pcbdc.circuit import bringup
from pcbdc.circuit.report import collect, markdown, write
from pcbdc.project import Project

if TYPE_CHECKING:
    from pcbdc.functions import Part


def main(argv: Sequence[str] | None = None, prog: str = 'python -m pcbdc.circuit') -> int:
    """Run the command line; returns the exit status: 1 when a hard row does not pass. prog: the program name
    in the help (`pcbdc circuit` through the pcbdc command)."""
    parser = argparse.ArgumentParser(prog=prog, description='The circuit report of a board, or of a system module.')
    parser.add_argument('board', nargs='?')
    parser.add_argument('--system', metavar='MODULE[:FUNCTION]')
    parser.add_argument('--variant')
    parser.add_argument('--design', metavar='PATH')
    parser.add_argument('--selections', action='store_true', help="fitted parts from the project's selection database")
    parser.add_argument('--parts', metavar='MODULE[:TABLE]', help='where --substitute finds its part names')
    parser.add_argument(
        '--substitute', metavar='REF=NAME', action='append', default=[], help='what if NAME were fitted at REF'
    )
    parser.add_argument('-n', '--name')
    parser.add_argument(
        '-o', '--output', metavar='DIRECTORY', help='write NAME-circuit.md and .json there (relative to the project)'
    )
    parser.add_argument(
        '--bringup', metavar='DIRECTORY', help='also write the first-power-on sheet there (relative to the project)'
    )
    args = parser.parse_args(argv)
    if (
        bool(args.board) == bool(args.system)
        or (args.system and args.design)
        or bool(args.parts) != bool(args.substitute)
    ):
        parser.error('give BOARD (optionally with --design) or --system MODULE[:FUNCTION]; --substitute with --parts')
    project = Project.open()
    with project.activate():
        module, _, function = (args.system or args.board).partition(':')
        subjects = (
            getattr(project.module(module), function or 'system')() if args.system else project.module(module).build()
        )
        options = dict(
            name=args.name or (module if args.system else None),
            variant=args.variant,
            selections=json.loads(project.selections.read_text()) if args.selections else None,
            designs={subjects.name: args.design} if args.design else None,
            project=project,
            substitute=parts(project, args.parts, args.substitute) if args.substitute else None,
        )
        if args.output:
            result = write(subjects, project.root / args.output, **options)
        else:
            result = collect(subjects, **options)
        if args.bringup:
            bringup.write(subjects, project.root / args.bringup, data=result, **options)
    if args.output:
        print(json.dumps(result['summary']))
    else:
        print(markdown(result), end='')
    return 1 if result['summary']['blocking'] else 0


def parts(project: Project, where: str, pairs: Iterable[str]) -> dict[str, Part | None]:
    """{REF: part} of --substitute REF=NAME pairs, the names looked up as --parts MODULE[:TABLE] says."""
    module, _, table = where.partition(':')
    try:
        found = project.module(module)
    except (ModuleNotFoundError, ValueError):
        found = importlib.import_module(module)
    source = getattr(found, table) if table else found
    look = (
        source
        if callable(source)
        else source.get
        if isinstance(source, dict)
        else lambda name: getattr(source, name, None)
    )
    chosen = {}
    for pair in pairs:
        ref, _, name = pair.partition('=')
        chosen[ref] = look(name) if name else None
        if chosen[ref] is None:
            raise DesignError(f'--substitute {pair}: give REF=NAME with a NAME that {where} has')
    return chosen


if __name__ == '__main__':
    raise SystemExit(main())
