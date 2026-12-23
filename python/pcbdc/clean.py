# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`pcbdc clean`: delete generated directories that nothing current uses.

    pcbdc clean                        # list what is kept and why, and what would go; deletes nothing
    pcbdc clean --delete               # delete the superseded directories
    pcbdc clean runs/old-trial --delete    # these directories only, whatever kind they are

It looks at the directories directly inside the project's output roots and gives each one a state:

    kept          something current uses it; the reason is printed
    superseded    a run, panel or export that pcbdc wrote and nothing current uses
    unrecognised  not written by pcbdc (renders, downloads, scripts): only deleted when named on the command line

Kept, also when named: what a definition in panels/ or panels/boards.json names; the newest build and export of each of those panels, and
the runs they were built from; what a queued or running bridge job names; anything changed in the last --min-age
hours; a directory holding files tracked by git; and the patterns of pcbdc.toml:

    [clean]
    roots = ["runs", "../output"]      # default ["runs"]; relative to the project
    current = "panels"                 # "boards" (default): also keep the newest finished run of every board
    keep = ["runs/main-r7"]            # always kept (shell patterns on these paths)
    newest = ["../runs/*-stack"]       # of each pattern, keep the newest match
    log = "../docs/cleaned.md"         # default cleaned.md in the first root

Every deletion adds a line to the log: the date, directory, size, and for a run its boards, seeds and opens.

Parts
  1. Items: the directories of the roots, and what pcbdc recorded in them
  2. What is kept, and why
  3. Deleting and the log
  4. The command line
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pcbdc.project import Project

TRASH = '.pcbdc-deleting-'  # a directory is renamed to this before it is removed, so a partial removal is recognised


# ---- Part 1: items ----


@dataclass
class Item:
    path: Path
    label: str  # the path as pcbdc.toml writes it: root/name
    kind: str  # 'run', 'panel', 'export' or '' (not written by pcbdc)
    changed: float
    record: dict[str, Any] = field(default_factory=dict)
    kept: list[str] = field(default_factory=list)

    @property
    def panel(self) -> str | None:
        """The panel definition a panel or a panel's export was made from."""
        if self.kind == 'panel':
            return self.record.get('name')
        return (self.record.get('panel') or {}).get('name') if self.kind == 'export' else None

    @property
    def state(self) -> str:
        return 'kept' if self.kept else 'superseded' if self.kind else 'unrecognised'


def settings(project: Project) -> dict[str, Any]:
    """The [clean] table of pcbdc.toml with its defaults, checked."""
    table = tomllib.loads((project.root / 'pcbdc.toml').read_text()).get('clean', {})
    values = dict(roots=['runs'], current='boards', keep=[], newest=[], log=None) | table
    if unknown := set(values) - {'roots', 'current', 'keep', 'newest', 'log'}:
        raise ValueError(f'pcbdc.toml [clean]: unknown keys {", ".join(sorted(unknown))}')
    if values['current'] not in ('boards', 'panels'):
        raise ValueError('pcbdc.toml [clean]: current is "boards" or "panels"')
    for root in values['roots']:
        folder = (project.root / root).resolve()
        for source in (project.root, project.designs, project.assets, project.root / 'panels'):
            if (
                source.resolve().is_relative_to(folder)
                or folder.is_relative_to(source.resolve())
                and source != project.root
            ):
                raise ValueError(f'pcbdc.toml [clean]: {root} holds or lies in project sources ({source})')
    return values


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def identify(path: Path) -> tuple[str, dict[str, Any]]:
    """(kind, its record) of a directory, from the report pcbdc writes into it."""
    report = _read(path / 'report.json')
    if 'cases' in report and 'boards' in report:
        return 'run', report
    for name, kind in (('panel.json', 'panel'), ('manifest.json', 'export')):
        record = _read(path / name)
        if str(record.get('schema', '')).startswith(f'pcbdc-{kind}/'):
            return kind, record
    return '', {}


def items(project: Project, roots: Sequence[str]) -> list[Item]:
    """The directories directly inside the roots (no links, no hidden ones, no loose files)."""
    found = []
    for root in roots:
        folder = (project.root / root).resolve()
        for path in sorted(folder.iterdir()) if folder.is_dir() else ():
            if path.is_symlink() or not path.is_dir() or path.name.startswith('.'):
                continue
            # The entries' own times too: a run writes its report long after it made its directory.
            changed = max(p.lstat().st_mtime for p in (path, *(q for q in path.iterdir() if q.name != '.DS_Store')))
            kind, record = identify(path)
            found.append(Item(path, f'{root.rstrip("/")}/{path.name}', kind, changed, record))
    return found


def opens(report: Mapping[str, Any]) -> dict[str, list]:
    """{board: opens per seed} of a run report; None for a seed that did not finish."""
    found: dict[str, list] = {str(b): [] for b in report.get('boards') or []}
    for case in report.get('cases') or []:
        found.setdefault(str(case.get('board')), []).append(case.get('opens'))
    return found


# ---- Part 2: what is kept, and why ----


def names(text: str, item: Item) -> bool:
    """Whether the text names the item as ROOT/NAME (runs/r1 is not named by runs/r10 or runs/r1-b)."""
    return (
        re.search(rf'(?<![\w.-]){re.escape(item.path.parent.name)}/{re.escape(item.path.name)}(?![\w-]|\.\w)', text)
        is not None
    )


def active_jobs(project: Project) -> list[str]:
    """The records (JSON text) of the bridge jobs that are queued, running, or of unknown state."""
    table = tomllib.loads((project.root / 'pcbdc.toml').read_text()).get('bridge', {})
    # Both queues: the variable may name another one than the project's own.
    bridges = {
        Path(d).resolve() for d in (project.root / table.get('dir', '.bridge'), os.environ.get('PCBDC_BRIDGE_DIR')) if d
    }
    texts = [p.read_text() for bridge in bridges for p in (bridge / 'queue').glob('*.json')]
    for job in (p for bridge in bridges for p in (bridge / 'jobs').glob('*/job.json')):
        # Every end state (finished, cancelled, rejected, ...) carries its time.
        if not _read(job.with_name('status.json')).get('finished') and not job.with_name('result.txt').exists():
            texts.append(job.read_text())
    return texts


def tracked(folder: Path) -> set[str]:
    """The names directly inside the folder that hold files tracked by git; an error when git cannot tell."""
    if not any((p / '.git').exists() for p in (folder, *folder.parents)):
        return set()
    try:
        done = subprocess.run(['git', 'ls-files', '-z'], cwd=folder, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f'{folder}: git cannot list its tracked files ({error})') from error
    return {name.split('/')[0] for name in done.stdout.split('\0') if name}


def mark_kept(project: Project, found: Sequence[Item], table: Mapping[str, Any], min_age_h: float) -> None:
    """Fill in `kept` of every item that something current uses."""
    by_root = {folder: tracked(folder) for folder in {i.path.parent for i in found}}
    definitions = {
        p.stem: p.read_text() for p in sorted((project.root / 'panels').glob('*.py')) if p.stem != '__init__'
    }
    table_file = project.root / 'panels' / 'boards.json'  # sources of the boards that definitions take by name
    sources = {f'panels/{name}.py': text for name, text in definitions.items()}
    if table_file.is_file():
        sources['panels/boards.json'] = table_file.read_text()
    jobs = active_jobs(project)
    for i in found:
        i.kept += [name for name, text in sources.items() if names(text, i)]
        i.kept += [f'keep = "{g}"' for g in table['keep'] if fnmatch.fnmatch(i.label, g)]
        if any(names(text, i) for text in jobs):
            i.kept.append('a bridge job uses it')
        if i.path.name in by_root[i.path.parent]:
            i.kept.append('holds files tracked by git')
        if time.time() - i.changed < min_age_h * 3600:
            i.kept.append(f'changed in the last {min_age_h:g} h')
    for pattern in table['newest']:
        if match := [i for i in found if fnmatch.fnmatch(i.label, pattern)]:
            max(match, key=lambda i: i.changed).kept.append(f'newest of "{pattern}"')
    for kind in ('panel', 'export'):
        for name in definitions:
            if match := [i for i in found if i.kind == kind and i.panel == name]:
                max(match, key=lambda i: i.changed).kept.append(f'newest {kind} of {name}')
    if table['current'] == 'boards':
        _keep_newest_runs(found)
    # A kept panel or export is checked and exported again from the runs it was built from.
    for user in [i for i in found if i.kept and i.kind in ('panel', 'export')]:
        text = json.dumps(user.record)
        for i in found:
            if i is not user and not i.kept and names(text, i):
                i.kept.append(f'used by {user.label}')


def _keep_newest_runs(found):
    """Of every board the newest run with the fewest opens, so a later failed run does not supersede a good one."""
    best: dict[str, tuple] = {}
    for i in found:
        for board, seeds in opens(i.record).items() if i.kind == 'run' else ():
            rank = (-min((n for n in seeds if n is not None), default=1 << 30), i.changed)
            if board not in best or rank > best[board][0]:
                best[board] = (rank, i)
    for board, (_, i) in best.items():
        i.kept.append(f'best recent run of {board}')


def survey(project: Project, min_age_h: float = 24.0) -> tuple[list[Item], dict[str, Any]]:
    """(every item with its state, the settings)."""
    table = settings(project)
    found = items(project, table['roots'])
    mark_kept(project, found, table, min_age_h)
    return found, table


# ---- Part 3: deleting and the log ----


def size_bytes(path: Path) -> int:
    """Disk use, a file with several hard links inside the directory counted once."""
    seen, total = set(), 0
    for folder, _, files in os.walk(path):
        for name in files:
            try:
                s = os.lstat(os.path.join(folder, name))
            except OSError:  # a shared file system short of handles: the size is for information only
                continue
            if (s.st_dev, s.st_ino) not in seen:
                seen.add((s.st_dev, s.st_ino))
                total += getattr(s, 'st_blocks', s.st_size // 512) * 512
    return total


def log_line(item: Item, size: int) -> str:
    """'- 2026-01-31 runs/r1 (120 MB): main opens 0 2 1' for the log."""
    note = '; '.join(
        f'{board} opens ' + (' '.join('-' if n is None else str(n) for n in seeds) or 'not recorded')
        for board, seeds in opens(item.record).items()
    ) if item.kind == 'run' else ' '.join(filter(None, (item.kind, item.panel)))  # fmt: skip
    return f'- {time.strftime("%Y-%m-%d")} `{item.label}` ({size / 1e6:.0f} MB)' + (f': {note}' if note else '')


def remove(path: Path) -> None:
    """Rename, then remove; tries again when a shared file system runs out of handles half way."""
    trash = path if path.name.startswith(TRASH) else path.rename(path.with_name(TRASH + path.name))
    for attempt in range(4):
        try:
            return shutil.rmtree(trash)
        except OSError:
            if attempt == 3:
                raise
            time.sleep(attempt + 1)


def delete(project: Project, chosen: Iterable[Item], table: Mapping[str, Any]) -> list[str]:
    """Delete the items, each logged before it goes. Returns the failures."""
    roots = [(project.root / r).resolve() for r in table['roots']]
    log = (project.root / table['log']).resolve() if table['log'] else roots[0] / 'cleaned.md'
    failures = []
    for leftover in (p for r in roots if r.is_dir() for p in r.glob(TRASH + '*')):
        remove(leftover)
    for i in chosen:
        if i.kept or i.path.parent not in roots or i.path.is_symlink():
            raise ValueError(f'{i.label} is not deletable')
        line = log_line(i, size_bytes(i.path))
        new = not log.exists()
        with log.open('a') as out:
            out.write(('# Deleted by `pcbdc clean`\n\n' if new else '') + line + '\n')
        try:
            remove(i.path)
            print('deleted ' + line[2:], flush=True)
        except OSError as error:
            failures.append(f'{i.label}: {error}')
    return failures


# ---- Part 4: the command line ----


def choose(found: Sequence[Item], paths: Sequence[str]) -> list[Item]:
    """The superseded items, or exactly the named ones; a named item that is kept is an error."""
    if not paths:
        return [i for i in found if i.state == 'superseded']
    by_path = {i.path: i for i in found}
    chosen = []
    for text in paths:
        item = by_path.get(Path(text).resolve())
        if item is None:
            raise ValueError(f'{text}: not a directory directly inside a [clean] root')
        if item.kept:
            raise ValueError(f'{item.label} is kept: {"; ".join(item.kept)}')
        if item not in chosen:
            chosen.append(item)
    return chosen


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog='pcbdc clean', description='List, or with --delete delete, generated directories nothing current uses.'
    )
    p.add_argument('paths', nargs='*', help='only these directories, recognised or not (default: every superseded one)')
    p.add_argument('--delete', action='store_true', help='delete them; without it nothing changes')
    p.add_argument(
        '--min-age', type=float, default=24.0, metavar='HOURS', help='keep what changed more recently (default 24)'
    )
    a = p.parse_args(argv)
    project = Project.open()
    try:
        found, table = survey(project, a.min_age)
        chosen = choose(found, a.paths)
    except ValueError as error:
        print(f'pcbdc clean: {error}', file=sys.stderr)
        return 2
    if a.delete:
        failures = delete(project, chosen, table)
        print(f'{len(chosen) - len(failures)} directories deleted')
        for line in failures:
            print('not deleted completely: ' + line, file=sys.stderr)
        return 1 if failures else 0
    sizes = {id(i): size_bytes(i.path) for i in found}
    groups = [('would delete', chosen)]
    if not a.paths:
        groups = [(s, [i for i in found if i.state == s]) for s in ('kept', 'unrecognised', 'superseded')]
    for title, group in groups:
        print(f'\n{title}: {len(group)} directories, {sum(sizes[id(i)] for i in group) / 1e6:.0f} MB')
        for i in sorted(group, key=lambda i: -sizes[id(i)]):
            print(f'  {sizes[id(i)] / 1e6:6.0f} MB  {i.label:48}  {i.kept[0] if i.kept else i.kind}')
    print('\nNothing deleted; add --delete.' if chosen else '\nNothing to delete.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
