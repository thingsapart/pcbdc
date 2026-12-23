# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Export fabrication and assembly files from a saved board and its stored KiCad check.

    from pcbdc.export import export
    manifest = export('runs/r1/main/seed-2', 'out/main-r1s2')

The check must match the board's SHA-256, report complete routing and have no blocking requirements.
quote_only=True bypasses this gate and records the reasons. Assembly uses selections.json; missing or stale
assignments and footprint mismatches stop export. add_source_assignments adds missing source-declared assignments only,
without confirming catalogue identity or qualification. Neither export state is a manufacturing release.

See docs/manufacturing.md for CLI usage, output files and selection policies.

Parts
  1. States and board houses: STATES, House, HOUSES
  2. Exporting: export, and the command line main
  3. Finding the board, its check and its design; the gate
  4. Assembly records from the selection database
  5. Files from kicad-cli: fabrication and placements
  6. Writing the assembly files and the manifest
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc import orient
from pcbdc.project import ENGINE_ROOT, Project, assignment, file_digest, machine_profile, pcbdc_version, set_assignment

if TYPE_CHECKING:
    from pcbdc.board import Report

# ---- Part 1: states and board houses ----

# What a package's state claims. Neither is a manufacturing release.
STATES = {
    'checked': 'the pcbdc and KiCad checks of this exact board file passed; nothing more is claimed',
    'quote-only': 'for a price quote only: the checks did not pass or were not asked for (see reasons)',
}


@dataclass(frozen=True)
class House:
    """A board house's conventions: which layers and kicad-cli options it wants (options as one string of words),
    and the columns of its BOM and CPL as (house column, field of a line; see bom_lines, cpl_rows)."""

    name: str
    technical_layers: str
    gerber_options: str
    drill_options: str
    bom_columns: tuple[tuple[str, str], ...]
    cpl_columns: tuple[tuple[str, str], ...]
    sides: tuple[str, str]  # how the CPL names the top and bottom side


HOUSES = {
    'jlcpcb': House(
        name='JLCPCB',
        technical_layers='F.Mask B.Mask F.Silkscreen B.Silkscreen F.Paste B.Paste Edge.Cuts',
        gerber_options='--no-protel-ext --subtract-soldermask',
        drill_options='--format excellon --drill-origin absolute --excellon-units mm --excellon-zeros-format decimal '
        '--excellon-oval-format route --excellon-separate-th',
        # The BOM tool reads the part number from a column named "JLCPCB Part #"; other names are ignored.
        bom_columns=(('Comment', 'comment'), ('Designator', 'designators'), ('Footprint', 'footprint'))
        + (('JLCPCB Part #', 'code'), ('Quantity', 'quantity'), ('Manufacturer', 'manufacturer'), ('MPN', 'mpn')),
        cpl_columns=(('Designator', 'ref'), ('Mid X', 'x'), ('Mid Y', 'y'), ('Layer', 'side'))
        + (('Rotation', 'rotation'),),
        sides=('Top', 'Bottom'),
    ),
}

# The columns of selected-parts.csv: the catalogue part, the component, its category and the three classes apart.
INVENTORY = ('Part', 'Designator', 'Comment', 'Footprint', 'Manufacturer', 'MPN', 'LCSC', 'Category', 'Reason')
INVENTORY += ('Selection', 'Matching', 'Qualification', 'Note')


class ExportError(ValueError):
    """The export cannot be written as asked; the message names the references or reasons."""


# ---- Part 2: exporting ----


def export(
    source: Path | str,
    output: Path | str,
    *,
    house: str = 'jlcpcb',
    quote_only: bool = False,
    selections: Path | str | None = None,
    add_source_assignments: bool = False,
    assembly: str | None = None,
    fabrication_only: bool = False,
    orientations: Path | str | None = None,
) -> Report:
    """Write the package of one checked board into `output` (absent or empty) and return its manifest.

    source: a seed directory of a run, its final/ directory, or a .kicad_pcb with its .check.json beside it; or a
    panel directory built by `pcbdc panel` (panel.json; pcbdc.panel.export_panel).
    selections: the selection database (default: the project's). assembly: the assembly variant to export on a
    board with population variants. fabrication_only: Gerber and drill files only, no selections needed.
    orientations: the house orientation records (pcbdc.orient; default: orientations.json beside the selection
    database); an assembled part without a decided record refuses the export unless quote_only.
    Raises ExportError when the gate refuses (without quote_only) or the selections do not fit the board."""
    if Path(source).is_dir() and (Path(source) / 'panel.json').is_file():  # a built panel (pcbdc.panel)
        from pcbdc.panel import export_panel

        return export_panel(
            Path(source), Path(output), house=house, quote_only=quote_only, selections=selections,
            add_source_assignments=add_source_assignments, assembly=assembly, orientations=orientations,
        )  # fmt: skip
    board, check_path = locate(source)
    output = Path(output).resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ExportError(f'Output exists and is not empty: {output}')
    rules = HOUSES[house]
    board_sha256 = file_digest(board)
    check = json.loads(check_path.read_text())
    design, request = load_design(board)
    reasons = gate(check, board_sha256)
    if reasons and not quote_only:
        raise ExportError('Export refused: ' + '; '.join(reasons) + '. Use --quote-only for a quote package.')
    if quote_only:
        reasons = reasons or ['asked for a quote-only export']
    plan = None
    if not fabrication_only:
        selections = Path(selections) if selections else Project.open().selections
        if not selections.is_file():
            raise ExportError(
                f'No selection database at {selections}. Create it as {{"schema_version": 2, "parts": {{}}, '
                '"assignments": {}} and add the choices, or use --add-source-assignments to import the source'
            )
        plan = assembly_records(design, json.loads(selections.read_text()), add_source_assignments, assembly)
        plan['path'], plan['sha256'] = selections, file_digest(selections)
        plan['text'] = json.dumps(plan['data'], indent=2) + '\n' if plan['imported'] else None
        plan['sha256_after'] = hashlib.sha256(plan['text'].encode()).hexdigest() if plan['text'] else plan['sha256']
        plan['orientations_path'] = Path(orientations) if orientations else selections.parent / 'orientations.json'
        plan['orientations'] = orient.load(plan['orientations_path'])
    work = output.with_name(f'.{output.name}.partial-{os.getpid()}')
    shutil.rmtree(work, ignore_errors=True)
    try:
        cli = _kicad_cli()
        commands = fabrication(cli, board, work / 'fabrication', rules)
        if plan is not None:
            places = placements(cli, board, work, design, request)
            commands.append(places.pop('command'))
            plan['cpl'] = cpl_rows(
                [r for r in plan['records'] if r['category'] == 'assembly'], places['rows'], rules, plan['orientations']
            )
            unverified = plan['cpl'].pop()
            if unverified and not quote_only:
                raise ExportError(
                    f'{len(unverified)} assembled parts have no decided house orientation: '
                    + ', '.join(f'{ref} ({why})' for ref, why in unverified[:12])
                    + '. Run `pcbdc parts orient BOARD` (or confirm by hand), or use --quote-only'
                )
            if unverified:
                reasons = [*reasons, f'{len(unverified)} assembled parts placed at KiCad angles without a decided '
                           'house orientation: ' + ', '.join(ref for ref, _ in unverified)]  # fmt: skip
            plan['unverified_orientation'] = unverified
            write_assembly(work / 'assembly', plan, places['rows'], rules)
        if file_digest(board) != board_sha256 or (plan and file_digest(plan['path']) != plan['sha256']):
            raise ExportError('The board or the selection database changed during the export')
        if plan is not None and plan['imported']:
            from pcbdc.compiler import atomic_write

            atomic_write(plan['path'], plan['text'].encode())
        if quote_only:
            (work / 'QUOTE-ONLY.txt').write_text(
                'FOR A PRICE QUOTE ONLY. NOT A MANUFACTURING RELEASE.\n\n' + ''.join(f'- {r}\n' for r in reasons)
            )
        orders = order_instructions(design)
        write_orders(work, orders)
        files = {str(p.relative_to(work)): file_digest(p) for p in sorted(work.rglob('*')) if p.is_file()}
        result = manifest(board, board_sha256, check, design, plan, reasons, rules, commands, files, cli)
        (work / 'manifest.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
        if output.exists():
            output.rmdir()
        work.rename(output)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return result


def main(argv: Sequence[str] | None = None, prog: str = 'python -m pcbdc.export') -> int:
    """The command line of `pcbdc export`. Exit status 0 only when the package was written in the state asked
    for: `checked` normally, `quote-only` with --quote-only."""
    parser = argparse.ArgumentParser(prog=prog, description='The manufacturing package of a saved, checked board.')
    parser.add_argument(
        'source', type=Path, help='a seed directory of a run, its final/, a checked .kicad_pcb, or a built panel'
    )
    parser.add_argument('-o', '--output', type=Path, required=True, help='directory to write (absent or empty)')
    parser.add_argument('--quote-only', action='store_true', help='export even if the gate refuses; mark as quote')
    parser.add_argument('--house', choices=sorted(HOUSES), default='jlcpcb', help='board house conventions')
    parser.add_argument('--selections', type=Path, help="selection database (default: the project's)")
    parser.add_argument(
        '--add-source-assignments',
        action='store_true',
        help='explicit one-time import: add missing assignments from the board source as source-declared parts',
    )
    parser.add_argument('--assembly', help='assembly variant to export on a board with population variants')
    parser.add_argument('--fabrication-only', action='store_true', help='Gerber and drill files only')
    parser.add_argument('--orientations', type=Path, help='house orientation records (default: beside the selections)')
    parser.add_argument('--json', action='store_true', help='print the whole manifest as JSON')
    args = parser.parse_args(argv)
    options = {k: v for k, v in vars(args).items() if k not in ('source', 'output', 'json')}
    try:
        result = export(args.source, args.output, **options)
    except (ValueError, OSError) as error:  # ExportError, a missing project or file
        print(f'export: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else '\n'.join(summary(result, args.output)))
    return 0


def summary(result: Mapping[str, Any], output: Path) -> list[str]:
    """Summarize export state, reasons, assembly counts and selection issues."""
    lines = [f'{result["state"]}: {output} ({result["meaning"]})']
    lines += [f'reason: {r}' for r in result['reasons']]
    parts = result.get('assembly')
    if parts:
        lines.append(
            f'{parts["bom_lines"]} BOM lines, {parts["placements"]} placements, '
            f'{len(parts["manual"])} manual, {len(parts["excluded"])} excluded'
        )
        if parts.get('without_code'):
            lines.append('no supplier part number: ' + ', '.join(parts['without_code']))
        if parts.get('imported'):
            lines.append(f'imported {len(parts["imported"])} source-declared assignments into the selection database')
    return lines


# ---- Part 3: finding the board, its check and its design; the gate ----


def locate(source: Path | str) -> tuple[Path, Path]:
    """(board, its stored check) from a seed directory, its final/ directory or a .kicad_pcb."""
    path = Path(source).resolve()
    if path.is_dir():
        folder = path / 'final' if (path / 'final').is_dir() else path
        boards = sorted(folder.glob('*.kicad_pcb'))
        if len(boards) != 1:
            raise ExportError(f'{folder}: expected one .kicad_pcb, found {len(boards)}')
        path = boards[0]
    if path.suffix != '.kicad_pcb' or not path.is_file():
        raise ExportError(f'Not a saved board: {path}')
    check = path.with_suffix('.check.json')
    if not check.is_file():
        raise ExportError(f'No stored check beside the board ({check.name}); check it with KiCad first')
    return path, check


def load_design(board: Path) -> tuple[Report, Report]:
    """(design.json of the bundle the board was exported from, the export request), verified by hash."""
    request_path = board.with_suffix('.request.json')
    if not request_path.is_file():
        raise ExportError(f'No export request beside the board ({request_path.name})')
    request = json.loads(request_path.read_text())
    path = Path(request['bundle']) / 'design.json'
    if not path.is_file():
        raise ExportError(f'The bundle the board was exported from is missing: {path}')
    if file_digest(path) != request.get('json_sha256'):
        raise ExportError(f'{path} is not the design the board was exported from')
    return json.loads(path.read_text()), request


def gate(check: Mapping[str, Any], board_sha256: str) -> list[str]:
    """Why the stored check does not let this board through; [] when it does."""
    reasons = []
    recorded = check.get('board_sha256') or ''
    if recorded != board_sha256:
        reasons.append(
            f'the stored check is of another file (sha256 {recorded[:12] or "none"}, board {board_sha256[:12]})'
        )
    if check.get('status') != 'checked-routing-complete':
        reasons.append(
            f'the check found the board incomplete ({check.get("status")}: '
            f'{check.get("missing_connection_records")} missing connections, '
            f'{check.get("physical_errors")} DRC errors)'
        )
    blocking = check.get('blocking_requirements')
    if blocking is None:
        reasons.append('the check holds no requirement verdicts')
    elif blocking:
        rows = ', '.join(f'{r.get("id")} ({r.get("status")})' for r in blocking)
        reasons.append(f'{len(blocking)} blocking requirement{"s" * (len(blocking) > 1)}: {rows}')
    return reasons


# ---- Part 4: assembly records from the selection database ----


def assembly_records(design: Report, data: Report, import_source: bool, population: str | None) -> Report:
    """Every component with its assignment, catalogue part and category ('assembly', 'manual', 'excluded',
    'other-assembly'). Raises ExportError naming every reference with a missing or stale assignment, a footprint
    mismatch or an unresolved variant. import_source adds missing assignments as source-declared (a copy)."""
    name, data = design['name'], copy.deepcopy(data)
    problems, records, imported = defaultdict(list), [], []
    for component in design['components']:
        ref = component['reference']
        meta = json.loads(component['metadata_json'])
        procurement = meta.get('procurement') or {}
        row = assignment(data, name, ref, None)
        if row is None and import_source:
            try:
                row = import_assignment(data, name, component, procurement)
                imported.append(ref)
            except ExportError as error:
                problems[str(error)].append(ref)
                continue
        if row is None:
            problems['missing assignment (add it, or import with --add-source-assignments)'].append(ref)
            continue
        if (row.get('source_value'), row.get('source_footprint'), row.get('source_procurement')) != (
            component['value'],
            component['footprint'],
            procurement,
        ):
            problems['stale assignment: the source changed since the choice was made'].append(ref)
            continue
        part = data['parts'].get(row.get('part'))
        if part is None:
            problems['assignment names a part missing from the catalogue'].append(ref)
            continue
        if part.get('footprint') != component['footprint']:
            problems['footprint mismatch between the chosen part and the board'].append(ref)
            continue
        category, reason = categorise(meta, procurement, population)
        if category is None:
            problems[reason].append(ref)
            continue
        records.append(dict(ref=ref, value=component['value'], footprint=component['footprint'], key=row['part']))
        records[-1].update(part=part, category=category, reason=reason)
    if problems:
        raise ExportError(
            '; '.join(f'{text}: {", ".join(sorted(refs, key=_natural))}' for text, refs in problems.items())
        )
    if imported:
        data.setdefault('initialized_from', {}).setdefault(
            name, dict(design_semantic_hash=design['semantic_hash'], note='source-declared parts imported by export')
        )
    return dict(board=name, data=data, records=sorted(records, key=lambda r: _natural(r['ref'])), imported=imported)


def categorise(meta: Mapping[str, Any], procurement: Mapping[str, Any], population: str | None) -> tuple:
    """(category, reason) of a component from its declared kind, assembly flags and population; (None, problem)
    when the population cannot be decided."""
    if meta.get('population') is not None:
        if population is None:
            return None, 'part of an assembly variant: choose one with --assembly'
        if meta['population'] != population:
            return 'other-assembly', f'fitted in assembly {meta["population"]}'
    if procurement.get('kind') == 'hand_assembly':
        return 'manual', 'declared hand_assembly'
    if procurement.get('kind') == 'board_feature':
        return 'excluded', 'declared board_feature: nothing to buy'
    if meta.get('exclude_from_bom') or meta.get('exclude_from_position_files'):
        return 'excluded', 'excluded from BOM or position files'
    return 'assembly', ''


def import_assignment(data: Report, board: str, component: Report, procurement: Mapping[str, Any]) -> Report:
    """Add the assignment the board source declares: a catalogue part marked source-declared, unmatched and
    unqualified (an existing part of the same identity is kept as it is). Returns the new assignment."""
    codes = source_codes(procurement)
    if len(codes) > 1:
        raise ExportError('the source names several LCSC codes; choose one with supplier(lcsc=...)')
    code = codes[0] if codes else ''
    identity = [procurement.get('manufacturer') or '', procurement.get('mpn') or '']
    identity += [component['value'], component['footprint'], code]
    key = 'part-' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:12]
    data.setdefault('parts', {}).setdefault(
        key,
        dict(
            manufacturer=identity[0],
            mpn=identity[1],
            footprint=component['footprint'],
            lcsc=code,
            source_lcsc_codes=codes,
            selection_status='source_declared',
            jlc_match_status='source_code_unverified' if code else 'needs_jlc_match',
            qualification_status='unqualified',
            jlc_class=None,
            class_checked_at=None,
            rotation_offset_deg=None,
            selection_note='Imported from the board source; no supplier match or qualification implied.',
        ),
    )
    row = dict(board=board, part=key, source_value=component['value'], source_footprint=component['footprint'])
    row['source_procurement'] = procurement
    set_assignment(data, board, component['reference'], row)
    return row


def source_codes(procurement: Mapping[str, Any]) -> list[str]:
    """LCSC codes the source states: supplier(lcsc=...) when given, else every C-number in datasheet and note."""
    if procurement.get('lcsc'):
        return [str(procurement['lcsc']).upper()]
    text = ' '.join(str(procurement.get(k) or '') for k in ('datasheet', 'note'))
    return sorted(set(re.findall(r'(?<![A-Za-z0-9])C\d{3,9}(?![A-Za-z0-9])', text)))


def _natural(ref: str) -> list:
    """Sort key: R2 before R10."""
    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', ref)]


# ---- Part 5: files from kicad-cli ----


def _kicad_cli() -> str:
    from pcbdc.check import kicad_cli

    return kicad_cli()


def copper_layers(board: Path) -> list[str]:
    """Copper layers the saved board declares, front to back."""
    names = set(re.findall(r'\(\d+\s+"((?:F|B|In\d+)\.Cu)"\s+\w+', board.read_text()))
    inner = sorted((n for n in names if n.startswith('In')), key=lambda n: int(n[2:-3]))
    return ['F.Cu', *inner, 'B.Cu']


def fabrication_commands(cli: str, board: Path, plots: Path, rules: House) -> list[list[str]]:
    """The kicad-cli command lines for the Gerber and drill files of a board."""
    layers = ','.join([*copper_layers(board), *rules.technical_layers.split()])
    gerbers = [cli, 'pcb', 'export', 'gerbers', '--layers', layers, *rules.gerber_options.split()]
    drill = [cli, 'pcb', 'export', 'drill', *rules.drill_options.split(), '--generate-report']
    drill += ['--report-path', str(plots.parent / 'drill-report.txt')]
    return [[*gerbers, '--output', f'{plots}/', str(board)], [*drill, '--output', f'{plots}/', str(board)]]


def fabrication(cli: str, board: Path, folder: Path, rules: House) -> list[list[str]]:
    """Gerber and drill files into folder/gerbers.zip; returns the commands run. Every expected layer must come
    out complete."""
    plots = folder / 'plots'
    plots.mkdir(parents=True)
    commands = fabrication_commands(cli, board, plots, rules)
    for command in commands:
        _run(command)
    gerbers, drills = sorted(plots.glob('*.gbr')), sorted(plots.glob('*.drl'))
    expected = len(copper_layers(board)) + len(rules.technical_layers.split())
    if len(gerbers) != expected or not drills:
        raise ExportError(f'kicad-cli wrote {len(gerbers)} of {expected} Gerber files and {len(drills)} drill files')
    for path in gerbers + drills:
        text = path.read_text()
        complete = 'M30' in text if path.suffix == '.drl' else '%FS' in text and 'M02*' in text
        if not complete:
            raise ExportError(f'Incomplete file from kicad-cli: {path.name}')
    with zipfile.ZipFile(folder / 'gerbers.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in gerbers + drills:
            archive.writestr(zipfile.ZipInfo(path.name, (1980, 1, 1, 0, 0, 0)), path.read_bytes(), zipfile.ZIP_DEFLATED)
    shutil.rmtree(plots)
    return commands


def placements(cli: str, board: Path, work: Path, design: Report, request: Report) -> Report:
    """{ref: KiCad's position row} from `kicad-cli pcb export pos`, each compared with the pose the board was
    exported with; returns {'rows', 'command'}."""
    target = work / 'positions.csv'
    command = [
        cli,
        *['pcb', 'export', 'pos', '--format', 'csv', '--units', 'mm', '--side', 'both', '--output'],
        str(target),
        str(board),
    ]
    _run(command)
    rows = list(csv.DictReader(io.StringIO(target.read_text())))
    target.unlink()
    found = {r['Ref']: r for r in rows}
    poses = {c['reference']: p for c, p in zip(design['components'], request['poses'])}
    duplicates = [ref for ref, n in Counter(r['Ref'] for r in rows).items() if n > 1]
    wrong = [ref for ref, row in found.items() if ref not in poses or not _same_place(row, poses[ref])]
    if duplicates or wrong:
        raise ExportError('KiCad positions differ from the exported poses: ' + ', '.join(sorted({*duplicates, *wrong})))
    return dict(rows=found, command=command)


def _same_place(row: Mapping[str, str], pose: Mapping[str, Any]) -> bool:
    """Whether KiCad's position row (mm, y up) is the exported pose (nm, y down) within a micrometre."""
    return (
        abs(float(row['PosX']) - pose['x'] / 1e6) <= 1e-3
        and abs(float(row['PosY']) + pose['y'] / 1e6) <= 1e-3
        and row['Side'] == ('bottom' if pose['bottom'] else 'top')
    )


def _run(command: Sequence[str]) -> None:
    """Run kicad-cli; a failure becomes an ExportError with the end of its output."""
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or '').strip().splitlines()[-5:]
        raise ExportError(f'{" ".join(command[1:4])} failed ({done.returncode}): ' + ' / '.join(tail))


# ---- Part 6: writing the assembly files and the manifest ----


def bom_lines(records: Sequence[Report]) -> list[Report]:
    """One line per distinct part of the assembled records."""
    grouped = defaultdict(list)
    for r in records:
        p = r['part']
        grouped[
            (r['value'], r['footprint'], p.get('lcsc') or '', p.get('manufacturer') or '', p.get('mpn') or '')
        ].append(r['ref'])
    fields = ('comment', 'footprint', 'code', 'manufacturer', 'mpn')
    return [
        dict(zip(fields, k), designators=','.join(sorted(refs, key=_natural)), quantity=len(refs))
        for k, refs in sorted(grouped.items())
    ]


def cpl_rows(
    records: Sequence[Report], positions: Mapping[str, Mapping[str, str]], rules: House, orientations: Report
) -> list:
    """One row per assembled part at the house's pose of it (pcbdc.orient.pose: KiCad's position and angle turned
    and moved by the part's orientation record). A rotation_offset_deg saved on the catalogue part is an operator's
    choice and replaces the record. The last item is the list of (ref, reason) placed at KiCad's pose because no
    decided record applies."""
    rows, unverified = [], []
    for r in records:
        if r['ref'] not in positions:
            raise ExportError(f'{r["ref"]}: assembled but missing from KiCad position file')
        p = positions[r['ref']]
        x, y, angle, bottom = float(p['PosX']), float(p['PosY']), float(p['Rot']), p['Side'] == 'bottom'
        saved = r['part'].get('rotation_offset_deg')
        record = orientations['records'].get(orient.key(r['part'].get('lcsc') or '', r['footprint']))
        placed = None if saved is not None else orient.pose(record, x, y, angle, bottom)
        if saved is not None:
            angle = (angle + saved) % 360
        elif placed is not None:
            x, y, angle = placed
        else:
            why = 'no record' if record is None else record.get('reason') or record.get('status')
            unverified.append((r['ref'], 'bottom side' if record and record.get('status') in orient.SOLVED else why))
        side = rules.sides[bottom]
        rows.append(dict(ref=r['ref'], x=f'{x:.4f}', y=f'{y:.4f}', side=side, rotation=f'{angle:.4f}'))
    return [*rows, unverified]


def write_assembly(folder: Path, plan: Report, positions: Mapping[str, Mapping[str, str]], rules: House) -> None:
    """bom.csv and cpl.csv of the assembled parts; selected-parts.csv of every part; selected-parts.json, the
    exact selection rows of this board."""
    folder.mkdir(parents=True)
    fitted = [r for r in plan['records'] if r['category'] == 'assembly']
    _csv(folder / 'bom.csv', rules.bom_columns, bom_lines(fitted))
    _csv(folder / 'cpl.csv', rules.cpl_columns, plan['cpl'])
    inventory = [dict(zip(INVENTORY, inventory_row(r))) for r in plan['records']]
    _csv(folder / 'selected-parts.csv', [(c, c) for c in INVENTORY], inventory)
    snapshot = dict(
        board=plan['board'],
        selections_sha256=plan['sha256_after'],
        assignments={r['ref']: assignment(plan['data'], plan['board'], r['ref']) for r in plan['records']},
        parts={k: plan['data']['parts'][k] for k in sorted({r['key'] for r in plan['records']})},
    )
    (folder / 'selected-parts.json').write_text(json.dumps(snapshot, indent=2, sort_keys=True) + '\n')


def inventory_row(record: Mapping[str, Any]) -> tuple:
    """The INVENTORY columns of one component. The three classes are copied as the database states them:
    how the part was chosen, whether it was matched with the house's catalogue, whether it was qualified."""
    r, p = record, record['part']
    return (
        *(r['key'], r['ref'], r['value'], r['footprint'], p.get('manufacturer'), p.get('mpn'), p.get('lcsc')),
        *(r['category'], r['reason'], p.get('selection_status'), p.get('jlc_match_status')),
        *(p.get('qualification_status'), p.get('selection_note')),
    )


def _csv(path: Path, columns: Sequence[tuple[str, str]], rows: Sequence[Mapping[str, Any]]) -> None:
    with path.open('w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow([name for name, _ in columns])
        writer.writerows([['' if row.get(f) is None else row.get(f) for _, f in columns] for row in rows])


def order_instructions(design: Mapping[str, Any]) -> list[str]:
    """What the order must ask for because the board relies on it, and no fabrication file says: vias in pads that
    Board.allow_via_in_pad declares filled and capped."""
    treated = json.loads(design.get('intent_json') or '{}').get('via_treatment', {})
    pads = ', '.join(f'{ref} pad {pin}' for ref, pins in sorted(treated.items()) for pin in sorted(pins))
    return [f'Vias in pads must be resin filled and capped (via-in-pad process, IPC-4761 type VII): {pads}. Without it they '
            'drain the solder paste.'] if pads else []  # fmt: skip


def write_orders(folder: Path, orders: Sequence[str]) -> None:
    """ORDER-INSTRUCTIONS.txt of a package, when there are any."""
    if orders:
        (folder / 'ORDER-INSTRUCTIONS.txt').write_text(''.join(f'- {line}\n' for line in orders))


def manifest(board, board_sha256, check, design, plan, reasons, rules, commands, files, cli) -> Report:
    """What was exported, from what, in which state; paths are names, so the content repeats for the same inputs
    apart from `runtime`."""
    state = 'quote-only' if reasons else 'checked'
    result = dict(
        schema='pcbdc-export/1',
        state=state,
        meaning=STATES[state],
        manufacturing_release=False,
        reasons=reasons,
        house=rules.name,
        board=dict(file=board.name, sha256=board_sha256),
        check=dict(
            file=board.with_suffix('.check.json').name,
            board_sha256=check.get('board_sha256'),
            status=check.get('status'),
            missing_connection_records=check.get('missing_connection_records'),
            physical_errors=check.get('physical_errors'),
            blocking_requirements=[r.get('id') for r in check.get('blocking_requirements') or []],
        ),
        design=dict(name=design['name'], semantic_hash=design.get('semantic_hash')),
        commands=[[_placeholder(a, board, cli) for a in command] for command in commands],
        files=files,
        runtime=runtime(cli),
    )
    if order_instructions(design):
        result['order_instructions'] = order_instructions(design)
    if plan is not None:
        records = plan['records']
        fitted = [r for r in records if r['category'] == 'assembly']
        result['selections'] = dict(file=plan['path'].name, sha256=plan['sha256'], sha256_after=plan['sha256_after'])
        result['assembly'] = dict(
            bom_lines=len(bom_lines(fitted)),
            placements=len(fitted),
            manual=[r['ref'] for r in records if r['category'] == 'manual'],
            excluded=[r['ref'] for r in records if r['category'] == 'excluded'],
            other_assembly=[r['ref'] for r in records if r['category'] == 'other-assembly'],
            without_code=[r['ref'] for r in fitted if not r['part'].get('lcsc')],
            imported=plan['imported'],
            selection=dict(Counter(r['part'].get('selection_status') for r in records)),
            matching=dict(Counter(r['part'].get('jlc_match_status') for r in records)),
            qualification=dict(Counter(r['part'].get('qualification_status') for r in records)),
            rotation='house orientation records (pcbdc parts orient) applied to KiCad poses; check the house preview',
            orientations=dict(
                file=plan['orientations_path'].name, unverified=[ref for ref, _ in plan['unverified_orientation']]
            ),
        )
    return result


def _placeholder(argument: str, board: Path, cli: str) -> str:
    """An argument of a recorded command without local paths: kicad-cli, BOARD and OUT/... stand for them."""
    if argument == cli:
        return 'kicad-cli'
    if argument == str(board):
        return 'BOARD'
    match = re.search(r'/\.[^/]*\.partial-\d+/(.*)$', argument)
    return 'OUT/' + match.group(1) if match else argument


def runtime(cli: str) -> Report:
    """pcbdc's version and revision, Python, platform and kicad-cli's version."""
    git = lambda *a: subprocess.run(['git', '-C', str(ENGINE_ROOT), *a], capture_output=True, text=True, check=False)
    revision, status = git('rev-parse', 'HEAD'), git('status', '--porcelain', '--untracked-files=no')
    kicad = subprocess.run([cli, 'version'], capture_output=True, text=True, check=False)
    profile = machine_profile()
    return dict(
        pcbdc_version=pcbdc_version(),
        revision=revision.stdout.strip() if revision.returncode == 0 else None,
        dirty=bool(status.stdout.strip()) if status.returncode == 0 and revision.returncode == 0 else None,
        python=profile['python'],
        platform=profile['platform'],
        kicad_cli=kicad.stdout.strip() if kicad.returncode == 0 else None,
    )


if __name__ == '__main__':
    sys.exit(main())
