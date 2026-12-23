# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The hand-off of a routed board: one directory a reviewer or the next person can work from, and the check that
says whether it is complete.

    pcbdc handoff RUN/BOARD/seed-N [-o DIRECTORY] [--no-renders]
    pcbdc handoff --verify DIRECTORY
    from pcbdc.handoff import pack, verify
    manifest = pack('runs/r1/main/seed-2', 'handoff/main-r1s2')     # {status, items, files, runtime, ...}
    report = verify('examples/main')                                # {status, items, ...}

A pack holds the saved board with its KiCad project file and its stored check, the pin map firmware needs, a page of every requirement verdict worst first, the critical-net measurements,
renders made by kicad-cli (each copper layer, the silkscreens and the board in 3D, top, bottom and at an angle), the
part-card receipt and the selection database as they stand, and a manifest with the hash of every file and the
identities of the tools. It holds no 3D models and no footprint libraries: the board carries its footprints, the
renders show the parts, and STEP files are larger than everything else together. It is always written: the README and the manifest say what is missing. The hand-off is
complete when the board, its project file and every render are there, the stored check is of exactly this board and
lets it through (export.gate), the part cards have a current receipt with nothing failing and a clean copy of the
pack verifies. Complete is not a manufacturing release: it says a reviewer has everything.

verify() asks what the next person would find: it copies a directory to an empty place, away from the run, its
caches and links, and there looks for each board's project file and stored check, runs KiCad's DRC again,
compares every file with the manifest and follows the links of the pages. It takes any directory with a saved
board, so an example or a release put together by hand is judged like a pack.

Parts
  1. What a pack holds and when it is complete: hand-off items
  2. Building a pack
  3. Verifying a package from a clean copy
  4. Renders from kicad-cli
  5. The pages: README.md, requirements.md, critical-nets.md
  6. The command line
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc.export import ExportError, copper_layers, gate, load_design, locate
from pcbdc.project import Project, file_digest, machine_profile, pcbdc_version

if TYPE_CHECKING:
    from pcbdc.board import Report

SCHEMA = 'pcbdc-handoff/1'
PIN_MAP = ('pin-map.csv', 'pin-map.json')  # written with the bundle of a board that assigns processor pins
SIBLINGS = ('.kicad_pro', '.kicad_dru')  # the KiCad project files a board needs (.kicad_prl is window state)
RANK = {'fail': 0, 'unverified': 1, 'pass': 2}

# ---- Part 1: what a pack holds and when it is complete ----


def item(name: str, ok: bool, said: str, *, blocks: bool = True) -> Report:
    """One line of the hand-off check: blocks=False marks a note that does not make the pack incomplete."""
    return dict(item=name, ok=ok, said=said, blocks=blocks and not ok)


def card_item(state: Report | None, said: str = '') -> Report:
    """The part cards' line, from specs.receipt_state (None: the board could not be built to read it)."""
    if state is None:
        return item('part cards', False, f'not read: {said}')
    rows, kind = state['rows'], state['state']
    if kind == 'none':
        return item('part cards', False, 'no part cards declared (Board.part_spec)', blocks=False)
    if kind in ('missing', 'stale'):
        return item('part cards', False, f'receipt {kind}: run pcbdc parts verify')
    failed = [r['ref'] for r in rows if r['status'] == 'fail']
    if failed:
        return item('part cards', False, 'failing cards: ' + ', '.join(failed))
    open_lines = sum(line['status'] == 'unverified' for r in rows for line in r['lines'])
    said = f'{len(rows)} cards, none failing'
    if open_lines:
        return item('part cards', False, f'{said}; {open_lines} lines unverified: settle them in the datasheets',
                    blocks=False)  # fmt: skip
    return item('part cards', True, said)


def fault_item(requirements: Sequence[Mapping[str, Any]]) -> Report | None:
    """The line of the declared faults (Board.risk): it blocks while a critical or major one is open."""
    faults = [r for r in requirements if (r.get('evidence') or {}).get('severity')]
    if not faults:
        return None
    is_open = [r for r in faults if r['status'] == 'fail']
    said = ', '.join(f'{r["id"]} ({r["evidence"]["severity"]}'
                     f'{", accepted by " + r["evidence"]["accepted_by"] if r["evidence"].get("accepted_by") else ""})'
                     for r in (is_open or faults))  # fmt: skip
    return item('known faults', False, ('open: ' if is_open else 'recorded: ') + said, blocks=bool(is_open))


# ---- Part 2: building a pack ----


def pack(source: Path | str, output: Path | str, *, renders: bool = True, project: Path | str | None = None) -> Report:
    """Write the hand-off of the saved board at `source` (a seed directory, its final/ or a .kicad_pcb) to `output`
    and return its manifest. Raises ExportError when there is no saved board with a stored check."""
    board, check_path = locate(source)
    out = Path(output)
    if out.exists() and any(out.iterdir()):
        raise ExportError(f'{out} is not empty: give a new directory')
    (out / 'board').mkdir(parents=True, exist_ok=True)
    check = json.loads(check_path.read_text())
    copied = _copy_board(board, check_path, out / 'board')
    pins = _copy_pin_map(board, out / 'firmware')
    has_project = '.kicad_pro' in copied
    items = [item('board', has_project, 'board and project file' if has_project else 'no .kicad_pro beside the board')]
    reasons = gate(check, file_digest(board))
    items.append(item('check', not reasons, '; '.join(reasons) or 'the stored check is of this board and passes'))
    requirements = sorted(check.get('requirements') or [], key=lambda r: (RANK.get(r['status'], 0), r['id']))
    (out / 'requirements.md').write_text(requirements_page(requirements))
    items += [found for found in (fault_item(requirements), pins) if found]
    nets = [r for r in requirements if 'used_layers' in (r.get('evidence') or {})]
    (out / 'critical-nets.md').write_text(critical_nets_page(nets))
    if any(r['status'] != 'pass' for r in nets):
        open_nets = ', '.join(r['evidence']['net'] for r in nets if r['status'] != 'pass')
        items.append(item('critical nets', False, f'not passing: {open_nets}', blocks=False))
    name, state, said = _cards(board, project)
    items.append(card_item(state, said))
    items += _parts(out / 'parts', name, project)
    made, cli = render(board, out / 'renders') if renders else ([], None)
    failed = [m for m in made if 'error' in m]
    items.append(item('renders', renders and bool(made) and not failed,
                      'not made (--no-renders)' if not renders else
                      '; '.join(f'{m["file"]}: {m["error"]}' for m in failed) or f'{len(made)} renders'))  # fmt: skip
    manifest = _write_pages(out, name or board.stem, _manifest(board, check, items, out, cli))
    clean = verify(out)
    blocking = [f'{i["item"]}: {i["said"]}' for i in clean['items'] if i['blocks']]
    items.append(item('clean copy', not blocking, '; '.join(blocking) or 'opens and passes KiCad away from the run'))
    return _write_pages(out, name or board.stem, dict(manifest, status=_status(items), items=items))


def _status(items: Sequence[Mapping[str, Any]]) -> str:
    return 'incomplete' if any(i['blocks'] for i in items) else 'complete'


def _write_pages(out: Path, name: str, manifest: Report) -> Report:
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=1) + '\n')
    (out / 'README.md').write_text(readme(name, manifest))
    return manifest


def _copy_board(board: Path, check: Path, folder: Path) -> list[str]:
    """Copy the board, its KiCad project files and its stored check; the suffixes copied. The library table and the
    3D models stay behind: KiCad opens and checks the board without them."""
    copied = []
    for path in (board, *(board.with_suffix(s) for s in SIBLINGS), check):
        if path.is_file():
            shutil.copy2(path, folder / path.name)
            copied.append(path.suffix if path != check else '.check.json')
    return copied


def _copy_pin_map(board: Path, folder: Path) -> Report | None:
    """Copy the pin map of the bundle the board was exported from; None for a board without one to give."""
    try:
        design, request = load_design(board)
    except ExportError as error:
        return item('pin map', False, f'not read: {error}')
    guidance = json.loads(design.get('intent_json') or '{}').get('placement_guidance') or {}
    found = [p for p in (Path(request['bundle']) / name for name in PIN_MAP) if p.is_file()]
    if not found and not guidance.get('mcu_pin_functions'):
        return None
    folder.mkdir(exist_ok=True)
    for path in found:
        shutil.copy2(path, folder / path.name)
    return item('pin map', bool(found), 'firmware/' + PIN_MAP[0] if found else
                'the board assigns processor pins and its bundle holds no pin map: firmware cannot know them')  # fmt: skip


def _cards(board: Path, project: Path | str | None) -> tuple[str | None, Report | None, str]:
    """(board name, its part-card receipt state, why it could not be read): the board is built from its source."""
    from pcbdc.specs import receipt_state

    try:
        name = load_design(board)[0]['name']
        opened = Project.open(project)
        selections = json.loads(opened.selections.read_text()) if opened.selections.exists() else None
        with opened.activate():
            built = opened.module(name).build()
        return name, receipt_state(built, name, selections, opened.root), ''
    except Exception as error:  # a pack is still written; the line says why the cards were not read
        return None, None, f'{type(error).__name__}: {error}'


def _parts(folder: Path, name: str | None, project: Path | str | None) -> list[Report]:
    """Copy the selection database and the part-card receipt as they stand; a note when there is none."""
    from pcbdc.specs import receipt_path

    folder.mkdir(exist_ok=True)
    try:
        opened = Project.open(project)
    except Exception as error:
        return [item('selections', False, f'no project: {error}', blocks=False)]
    found = []
    if opened.selections.exists():
        shutil.copy2(opened.selections, folder / opened.selections.name)
        found.append(item('selections', True, opened.selections.name))
    else:
        found.append(item('selections', False, 'no selection database: identities are the source declarations',
                          blocks=False))  # fmt: skip
    receipt = receipt_path(opened.root, name) if name else None
    if receipt and receipt.exists():
        shutil.copy2(receipt, folder / f'{name}.part-specs.json')
    return found


def _manifest(board: Path, check: Mapping[str, Any], items: list[Report], out: Path, cli: str | None) -> Report:
    files = {str(p.relative_to(out)): file_digest(p) for p in sorted(out.rglob('*')) if p.is_file()}
    return dict(
        schema=SCHEMA,
        status=_status(items),
        claims='a reviewer has everything listed; not a manufacturing release',
        board=str(board),
        board_sha256=file_digest(board),
        check_status=check.get('status'),
        items=items,
        files=files,
        runtime=dict(pcbdc=pcbdc_version(), machine=machine_profile(), kicad=_kicad_version(cli)),
    )


# ---- Part 3: verifying a package from a clean copy ----

LEFT_OUT = ('.*', '__pycache__', 'runs')  # never part of a package: hidden files, caches, run directories
MODEL = re.compile(r'\(model\s+(?:"([^"]+)"|([^\s()]+))')
KICAD_MODELS = re.compile(r'\$\{KICAD\d*_3DMODEL_DIR\}/')  # the library installed with KiCad
PAGE_LINK = re.compile(r'\]\(<?([^)\s>]+)>?[^)]*\)')


def verify(directory: Path | str) -> Report:
    """What the next person finds in a directory with saved boards: {directory, status, items}, from a copy in an
    empty place. Nothing in the directory is changed. Raises ExportError when it is no directory."""
    source = Path(directory).resolve()
    if not source.is_dir():
        raise ExportError(f'{directory} is not a directory')
    with tempfile.TemporaryDirectory(prefix='pcbdc-verify-') as scratch:
        root = Path(scratch).resolve() / 'package'
        shutil.copytree(source, root, symlinks=True, ignore=shutil.ignore_patterns(*LEFT_OUT))
        items = [*_verify_links(root), *_verify_manifest(root)]
        boards = sorted(root.rglob('*.kicad_pcb'))
        if not boards:
            items.append(item('board', False, 'no .kicad_pcb in the package'))
        for board in boards:
            label = f' {board.relative_to(root)}' if len(boards) > 1 else ''
            items += [dict(i, item=i['item'] + label) for i in _verify_board(board)]
        items += _verify_pages(root)
    return dict(directory=str(source), status=_status(items), items=items)


def _verify_links(root):
    """A link out of the package works only on the machine that made it."""
    out = [p for p in sorted(root.rglob('*')) if p.is_symlink()
           and (os.path.isabs(os.readlink(p)) or not p.resolve().is_relative_to(root) or not p.exists())]  # fmt: skip
    said = 'links that leave the package: ' + _few(p.relative_to(root) for p in out)
    return [item('links', False, said)] if out else []


def _verify_manifest(root):
    path = root / 'manifest.json'
    manifest = json.loads(path.read_text()) if path.is_file() else {}
    if not isinstance(manifest, dict) or manifest.get('schema') != SCHEMA:
        return []
    wrong = [name for name, digest in manifest['files'].items()
             if not (root / name).is_file() or file_digest(root / name) != digest]  # fmt: skip
    return [item('manifest', not wrong, 'missing or changed: ' + _few(wrong) if wrong else
                 f'{len(manifest["files"])} files as recorded')]  # fmt: skip


def _verify_board(board):
    has_project = board.with_suffix('.kicad_pro').is_file()
    check_path = board.with_suffix('.check.json')
    check = json.loads(check_path.read_text()) if check_path.is_file() else None
    current = check is not None and check.get('board_sha256') == file_digest(board)
    return [
        item('project file', has_project, 'beside the board' if has_project else
             'no .kicad_pro: KiCad opens the board without its design rules and net classes'),
        item('stored check', current, 'of exactly this board' if current else
             'no .check.json beside the board' if check is None else 'the stored check is of another file',
             blocks=check is not None),
        _verify_models(board),
        _rerun_drc(board, check if current else None),
    ]  # fmt: skip


def _verify_models(board):
    """3D models never block: they serve KiCad's 3D view alone. A path of one machine is noted."""
    names = sorted({a or b for a, b in MODEL.findall(board.read_text())})
    own = [n for n in names if n.startswith('${KIPRJMOD}/')]
    lost = sum(not (board.parent / n.partition('/')[2]).is_file() for n in own)
    outside = [n for n in names if n not in own and not KICAD_MODELS.match(n)]
    if outside:
        return item('3D models', False, f'paths of one machine: {_few(outside)}', blocks=False)
    said = (
        f'{lost} of {len(own)} project models left out: only the 3D view of KiCad misses them'
        if lost
        else 'none missing'
    )
    return item('3D models', True, said)


def _rerun_drc(board, check):
    """KiCad's DRC on the copy: no opens, and no more errors than the stored check of this board accounts for."""
    from pcbdc.check import KICAD_TIMEOUT_SCALE, find_kicad_cli, kicad_command

    cli, report = find_kicad_cli(), board.with_suffix('.verify.json')
    if cli is None:
        return item('DRC again', False, 'not run: kicad-cli not found (PCBDC_KICAD_CLI, PATH)')
    options = ['--format', 'json', '--all-track-errors', '--refill-zones', '-o', str(report)]
    command, seconds = kicad_command([cli, 'pcb', 'drc', *options, str(board)]), 120 * KICAD_TIMEOUT_SCALE
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=seconds)
        found = json.loads(report.read_text())
        errors = sum(v.get('severity') == 'error' for v in found.get('violations', []))
        warnings, opens = len(found.get('violations', [])) - errors, len(found.get('unconnected_items', []))
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired) as error:
        return item('DRC again', False, f'KiCad gave no report: {type(error).__name__}: {str(error)[:200]}')
    finally:
        report.unlink(missing_ok=True)
    if result.returncode:
        tail = (result.stderr or result.stdout).strip()[-200:]
        return item('DRC again', False, f'kicad-cli exit {result.returncode}: {tail}')
    declared = (check or {}).get('declared_overlaps') or 0
    allowed = f' ({declared} overlaps declared)' if declared else ''
    return item('DRC again', errors <= declared and not opens,
                f'{errors} errors, {opens} opens, {warnings} warnings{allowed}')  # fmt: skip


def _verify_pages(root):
    """The files the pages link to and, where a page or a board source tells firmware to use it, the pin map."""
    lost, named = [], False
    for page in sorted(p for p in root.rglob('*') if p.suffix in ('.md', '.py') and p.is_file()):
        text = page.read_text(errors='replace')
        named = named or PIN_MAP[0] in text
        for link in PAGE_LINK.findall(text) if page.suffix == '.md' else ():
            target = link.partition('#')[0]
            if target and not re.match(r'[a-z][a-z0-9+.-]*:|/', target, re.I) and not (page.parent / target).exists():
                lost.append(f'{page.relative_to(root)} -> {target}')
    items = [item('page links', False, 'files that are not there: ' + _few(lost))] if lost else []
    if named and not any(root.rglob(PIN_MAP[0])):
        said = f'{PIN_MAP[0]} is named and not in the package: firmware needs the pins as routed'
        items.append(item('pin map', False, said))
    return items


def _few(names, limit=4):
    names = [str(n) for n in names]
    return ', '.join(names[:limit]) + (f' and {len(names) - limit} more' if len(names) > limit else '')


# ---- Part 4: renders from kicad-cli ----


def render_commands(cli: str, board: Path, folder: Path) -> list[tuple[str, list[str]]]:
    """[(file, command)]: an SVG of each copper layer and of each silkscreen with the outline (back layers
    mirrored), and 3D views from the top, the bottom and at an angle."""
    layers = [*copper_layers(board), 'F.Silkscreen', 'B.Silkscreen']
    commands = []
    for layer in layers:
        file = layer.replace('.', '-') + '.svg'
        commands.append((file, [cli, 'pcb', 'export', 'svg', '--mode-single', '-o', str(folder / file), '--layers',
                                f'{layer},Edge.Cuts', '--exclude-drawing-sheet', '--page-size-mode', '2',
                                *(['--mirror'] if layer.startswith('B.') else []), str(board)]))  # fmt: skip
    for file, view in (('3d-top.png', ['--side', 'top']), ('3d-bottom.png', ['--side', 'bottom']),
                       ('3d-angle.png', ['--rotate', '-45,0,45', '--zoom', '0.7'])):  # fmt: skip
        commands.append((file, [cli, 'pcb', 'render', '-o', str(folder / file), *view, str(board)]))
    return commands


def render(board: Path, folder: Path) -> tuple[list[Report], str | None]:
    """Run the render commands: ([{file, command} or {file, error}], kicad-cli path); no kicad-cli: one error."""
    from pcbdc.check import find_kicad_cli

    folder.mkdir(parents=True, exist_ok=True)
    cli = find_kicad_cli()
    if cli is None:
        return [dict(file='renders', error='kicad-cli not found (PCBDC_KICAD_CLI, PATH)')], None
    made = []
    for file, command in render_commands(cli, board, folder):
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode or not (folder / file).is_file():
            tail = (result.stderr or result.stdout).strip().splitlines()[-1:] or [f'exit {result.returncode}']
            made.append(dict(file=file, error=tail[0][:200]))
        else:
            made.append(dict(file=file, command=command[1:]))
    return made, cli


def _kicad_version(cli: str | None) -> str | None:
    if cli is None:
        return None
    result = subprocess.run([cli, 'version'], capture_output=True, text=True)
    return result.stdout.strip() or None


# ---- Part 5: the pages ----


def requirements_page(rows: Sequence[Mapping[str, Any]]) -> str:
    """Every requirement verdict of the stored check, failing first, then unverified, then passing."""
    lines = ['# Requirements', '', 'Every verdict of the stored KiCad check, worst first.', '',
             '| Requirement | Class | Status | Says |', '|---|---|---|---|']  # fmt: skip
    for r in rows:
        said = ' '.join(str(r.get(k) or '') for k in ('text', 'scope', 'reason') if r.get(k)).replace('|', '\\|')
        lines.append(f'| `{r["id"]}` | {r.get("cls", "")} | {r["status"]} | {said} |')
    return '\n'.join(lines) + '\n'


def critical_nets_page(rows: Sequence[Mapping[str, Any]]) -> str:
    """The net classes (Board.net_class) measured on the saved copper."""
    lines = ['# Critical nets', '', 'Measured on the saved board by the KiCad check (audits.audit_net_classes).', '']
    if not rows:
        return '\n'.join([*lines, 'No net classes declared (Board.net_class).']) + '\n'
    lines += ['| Net | Kind | Length mm | Area mm2 | Vias | Layers | Verdict | Exceeds |', '|---' * 8 + '|']
    for r in rows:
        e = r['evidence']
        lines.append(f'| {e["net"]} | {e.get("kind", "")} | {e["length_nm"] / 1e6:.2f} | {e["area_mm2"]:.2f} | '
                     f'{e["vias"]} | {",".join(e["used_layers"]) or "-"} | {r["status"]} | '
                     f'{r.get("scope", "") if r["status"] != "pass" else ""} |')  # fmt: skip
    return '\n'.join(lines) + '\n'


def readme(name: str, manifest: Mapping[str, Any]) -> str:
    """The first page of a pack: its status, what is missing and what each file is."""
    complete = manifest['status'] == 'complete'
    lines = [f'# Hand-off: {name}', '',
             f'**{"Complete" if complete else "Incomplete"}**: {manifest["claims"]}.', '',
             '| Item | State | Says |', '|---|---|---|']  # fmt: skip
    for i in manifest['items']:
        state = 'ok' if i['ok'] else 'blocks' if i['blocks'] else 'note'
        lines.append(f'| {i["item"]} | {state} | {i["said"].replace("|", chr(92) + "|")} |')
    lines += ['', 'Files: `board/` (the board, its KiCad project and stored check; no 3D models), `firmware/`',
              '(the pin map, for a board that assigns processor pins), `requirements.md`, `critical-nets.md`,',
              '`renders/`, `parts/` (selection database, part-card receipt), `manifest.json`',
              f'(hashes; pcbdc {manifest["runtime"]["pcbdc"]}, '
              f'KiCad {manifest["runtime"]["kicad"] or "-"}).']  # fmt: skip
    return '\n'.join(lines) + '\n'


# ---- Part 6: the command line ----


def main(argv: Sequence[str] | None = None, prog: str = 'python -m pcbdc.handoff') -> int:
    parser = argparse.ArgumentParser(prog=prog, description='write the hand-off of a routed board')
    parser.add_argument(
        'source', help='a seed directory, its final/ directory or a saved .kicad_pcb; with --verify a finished package'
    )
    parser.add_argument('-o', '--output', help='a new directory (default: handoff/<board>-<check sha>)')
    parser.add_argument('--no-renders', action='store_true', help='skip kicad-cli renders (the pack is incomplete)')
    parser.add_argument('--verify', action='store_true', help='judge the directory SOURCE as the next person finds it: '
                        'project file, links, manifest and KiCad DRC on a clean copy; writes nothing')  # fmt: skip
    args = parser.parse_args(argv)
    if args.verify:
        return _print_verified(args.source, prog)
    try:
        board, _ = locate(args.source)
        output = Path(args.output or f'handoff/{board.stem}-{file_digest(board)[:8]}')
        manifest = pack(args.source, output, renders=not args.no_renders)
    except ExportError as error:
        print(f'{prog}: {error}')
        return 2
    print(f'{"Complete" if manifest["status"] == "complete" else "Incomplete"}: {output}/README.md')
    for i in manifest['items']:
        if not i['ok']:
            print(f'  {"blocks" if i["blocks"] else "note"} {i["item"]}: {i["said"]}')
    return 0 if manifest['status'] == 'complete' else 1


def _print_verified(source: str, prog: str) -> int:
    try:
        report = verify(source)
    except ExportError as error:
        print(f'{prog}: {error}')
        return 2
    print(f'{"Verified" if report["status"] == "complete" else "Incomplete"}: {source}')
    for i in report['items']:
        print(f'  {"ok" if i["ok"] else "blocks" if i["blocks"] else "note"} {i["item"]}: {i["said"]}')
    return 0 if report['status'] == 'complete' else 1


if __name__ == '__main__':
    raise SystemExit(main())
