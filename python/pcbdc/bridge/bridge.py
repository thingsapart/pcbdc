# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The bridge job queue: job records, the worker that runs them, and the `pcbdc bridge` command line.

A queue is a directory. `submit` writes one JSON record into `<dir>/queue/`; the worker (`serve`) moves it to
`<dir>/jobs/<id>/`, runs it there and writes `status.json` and `output.log` beside it; every other command
only reads those files (or touches a `cancel` / `restart` marker). Client and worker may see the queue and the
project under different absolute paths: path maps translate between the two views. With `--remote` the
client reaches a worker over SSH instead and mirrors the project there first.

    pcbdc bridge serve --slots 2                                    # on the machine that runs the jobs
    pcbdc bridge submit --wait tools/route_all.py --output runs/r1  # a script inside the project
    pcbdc bridge submit -- pcbdc compile core --output out/core     # any pcbdc command line
    pcbdc bridge status

The names a reader needs: `COMMANDS` (what each command does), `Settings` (queue directory, path maps,
remote), `command()` (what a job target runs), `Worker`, `Remote`, `main`.

Queue layout: queue/<id>.json (pending), jobs/<id>/ (job.json, status.json, output.log, progress-<depth>.json,
result.txt, children/, cancel), worker.json (heartbeat and identity), built.json (last native build),
estimates.json (duration samples), restart (reload request). Finished jobs are pruned: `prune`, and the worker
hourly (`serve --prune-days`, `--keep-jobs`); the accepted-ID record that prevents replay lives outside the queue.

Parts:
1. settings: queue directory, path maps, remote, read from options, environment and pcbdc.toml
2. queue files and job states
3. job targets and submit
4. following jobs: status, watch, wait, show, log, cancel, restart
5. the worker
6. result summaries written when a job finishes
7. the SSH transport
8. command line
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pcbdc
from pcbdc.artifacts import source_inventory
from pcbdc.bridge import estimates, policy
from pcbdc.bridge.display import Monitor, job_title
from pcbdc.bridge.jobs import levels as progress_levels
from pcbdc.bridge.jobs import remaining as progress_remaining
from pcbdc.project import ENGINE_ROOT, Project, build_root, digest, file_digest

if TYPE_CHECKING:
    from pcbdc.board import Report

COMMANDS = {
    'keygen': 'generate a private signing key and its public .pub file',
    'key-id': 'display an Ed25519 public key fingerprint',
    'serve': 'run queued jobs on this machine',
    'submit': 'queue a job: a project script, pcbdc ARGS, unittest ARGS, build or search-worker',
    'status': 'the worker, queued jobs and recent jobs with their results',
    'watch': 'live monitor of all active jobs (Ctrl-C stops watching, not the jobs)',
    'wait': 'follow one job and its children until it ends; exit code 0 only if it succeeded',
    'show': "job record and status as JSON, with paths in this machine's view",
    'log': "print a job's output (--follow streams it)",
    'cancel': 'cancel a job and its child jobs',
    'restart': 'reload the worker once it is idle',
    'fetch': "copy a finished job's output directory (or named paths) back from the remote",
    'prune': 'remove finished jobs older than --days, keeping the newest --keep (the worker does this hourly)',
}

HEARTBEAT_S = 2
PRUNE_EVERY_S = 3600
PROGRESS_EVERY_S = 60
ACTIVE = ('queued', 'claimed', 'waiting-build', 'building', 'running', 'waiting-children')
FAILED = ('failed', 'build-failed', 'cancelled', 'abandoned', 'rejected', 'skipped')
# Run output and caches are never mirrored to a remote; `[bridge] exclude` adds to this list.
EXCLUDE = (
    'runs/',
    'output/',
    '.git/',
    '__pycache__/',
    '.cache/',
    '.env',
    '.env.*',
    '.ssh/',
    '.aws/',
    '.gnupg/',
    '.bridge/',
    '.venv/',
    '*.pem',
    '*.key',
    '*.p12',
    'id_rsa*',
    'id_ed25519*',
    '.netrc',
    '.git',
    '.pcbdc-keys/',
)
# A source checkout (with native/) can rebuild the native library before a job; an installed package cannot.
SOURCE_CHECKOUT = (ENGINE_ROOT / 'native').is_dir() and (ENGINE_ROOT / 'python/pcbdc').is_dir()
PCBDC_HOME = ENGINE_ROOT if SOURCE_CHECKOUT else Path(pcbdc.__file__).resolve().parent
LIBRARIES = (build_root() / ('libpcbdc_native.dylib' if sys.platform == 'darwin' else 'libpcbdc_native.so'),)
TARGETS_HELP = (
    'Targets: a .py script inside the project (relative to it, e.g. tools/route_all.py), '
    'pcbdc ARGS..., unittest ARGS..., build or search-worker'
)


# ---- Part 1: settings -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PathMap:
    """One directory as the client sees it and as the worker sees it."""

    client: str
    worker: str
    source: str = ''

    def text(self) -> str:
        return self.client + '=' + self.worker


@dataclass
class Settings:
    """Where the queue is, how paths translate, and whether the worker is reached over SSH."""

    dir: Path
    project: Path | None = None  # the client's view of the project, if one was selected or found
    maps: list = field(default_factory=list)
    remote: str | None = None
    remote_dir: str = '~/pcbdc-jobs'
    remote_command: str = 'pcbdc'
    exclude: list = field(default_factory=list)


def default_dir() -> Path:
    """The per-user queue directory: $XDG_STATE_HOME/pcbdc/bridge, else ~/.local/state/pcbdc/bridge."""
    return absolute(Path(os.environ.get('XDG_STATE_HOME') or '~/.local/state') / 'pcbdc' / 'bridge')


def absolute(path: Path | str) -> Path:
    """An absolute path without resolving symbolic links: a client and a worker may see one directory through
    different links, and that difference is what the path maps describe."""
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def settings(options: argparse.Namespace) -> Settings:
    """Only the client or worker selects the queue and SSH transport. Projects can add maps and exclusions."""
    project = find_project(getattr(options, 'project', None))
    config = project_config(project)
    if getattr(options, 'dir', None):
        directory = absolute(options.dir)
    elif os.environ.get('PCBDC_BRIDGE_DIR'):
        directory = absolute(os.environ['PCBDC_BRIDGE_DIR'])
    else:
        directory = default_dir()
    maps = [parse_map(text, '--map') for text in getattr(options, 'map', None) or []]
    maps += parse_maps(os.environ.get('PCBDC_BRIDGE_PATH_MAP', ''), 'PCBDC_BRIDGE_PATH_MAP')
    for entry in config.get('path_map', []):
        if not isinstance(entry, dict) or not entry.get('client') or not entry.get('worker'):
            raise SystemExit('[bridge] path_map entries look like {client = "/home/me/proj", worker = "/srv/proj"}')
        maps.append(PathMap(normal(entry['client']), normal(entry['worker']), 'pcbdc.toml'))
    remote = getattr(options, 'remote', None)
    # Inside a running job every path is already the worker's view and the queue is the local one.
    if getattr(options, 'local', False) or os.environ.get('BRIDGE_JOB'):
        remote = None
    return Settings(
        dir=directory,
        project=project,
        maps=maps,
        remote=remote or None,
        remote_dir=os.environ.get('PCBDC_BRIDGE_REMOTE_DIR', '~/pcbdc-jobs'),
        remote_command=os.environ.get('PCBDC_BRIDGE_REMOTE_COMMAND', 'pcbdc'),
        exclude=[*config.get('exclude', []), *getattr(options, 'exclude', [])],
    )


def find_project(path: Path | str | None = None) -> Path | None:
    """The client's view of the project directory: `path`, else $PCBDC_PROJECT, else the nearest pcbdc.toml at
    or above the working directory; None when there is none (a project is optional for some targets)."""
    if path is None and os.environ.get('PCBDC_PROJECT'):
        path = os.environ['PCBDC_PROJECT']
    if path is not None:
        root = absolute(path)
        root = root.parent if root.name == 'pcbdc.toml' else root
        if not (root / 'pcbdc.toml').is_file():
            raise SystemExit('Not a pcbdc project (no pcbdc.toml): ' + str(root))
        return root
    here, pwd = Path.cwd(), os.environ.get('PWD')
    if pwd and Path(pwd).is_absolute() and Path(pwd).resolve() == here:
        here = Path(pwd)  # the shell's spelling keeps a symbolic link in the path
    return next((p for p in (here, *here.parents) if (p / 'pcbdc.toml').is_file()), None)


def project_config(project: Path | None) -> dict:
    """The `[bridge]` table of the project's pcbdc.toml, or {}."""
    if project is None:
        return {}
    try:
        return tomllib.loads((project / 'pcbdc.toml').read_text()).get('bridge', {})
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise SystemExit('Cannot read %s: %s' % (project / 'pcbdc.toml', error))


def normal(path: Path | str) -> str:
    text = os.path.expanduser(str(path))
    return text.rstrip('/') or '/'


def parse_map(text: str, source: str) -> PathMap:
    client, separator, worker = text.partition('=')
    if not separator or not client or not worker:
        raise SystemExit('A path map is CLIENT=WORKER, e.g. /home/me/proj=/Users/me/proj; got: ' + text)
    return PathMap(normal(client), normal(worker), source)


def parse_maps(text: str, source: str) -> list:
    """`/home/me=/Users/me:/mnt/x=/Volumes/x` -> two maps."""
    return [parse_map(part, source) for part in text.split(':') if part.strip()]


def translate(path: str, pairs: Iterable[tuple[str, str]]) -> str | None:
    """`path` with its longest matching prefix replaced, or None when no prefix matches. pairs: [(from, to)];
    on equal length the earlier pair wins."""
    best = None
    for before, after in pairs:
        if path == before or path.startswith(before.rstrip('/') + '/'):
            if best is None or len(before) > len(best[0]):
                best = (before, after)
    return None if best is None else best[1] + path[len(best[0]) :]


def to_client(value: Any, maps: Iterable[PathMap]) -> Any:
    """`value` (text, or JSON data) with every worker path rewritten to the client's view."""
    pairs = sorted({(m.worker, m.client) for m in maps if m.worker != m.client}, key=lambda p: -len(p[0]))
    if not pairs:
        return value
    pattern = re.compile(
        r'(?<![\w.~/-])(' + '|'.join(re.escape(before) for before, _ in pairs) + r')(?=[/\s\'",;:)\]]|$)'
    )
    lookup = dict(pairs)

    def rewrite(item):
        if isinstance(item, str):
            return pattern.sub(lambda match: lookup[match[1]], item)
        if isinstance(item, list):
            return [rewrite(x) for x in item]
        if isinstance(item, dict):
            return {key: rewrite(x) for key, x in item.items()}
        return item

    return rewrite(value)


def unmapped(path: Path | str, maps: Iterable[PathMap]) -> SystemExit:
    known = ', '.join(m.text() + ' (' + m.source + ')' for m in maps) or 'none'
    return SystemExit(
        "Path %s is not mapped to the worker's view (maps: %s). Add a map, in pcbdc.toml:\n"
        '    [bridge]\n'
        '    path_map = [{client = "%s", worker = "/the/same/directory/on/the/worker"}]\n'
        'or in the environment: PCBDC_BRIDGE_PATH_MAP="%s=/the/same/directory/on/the/worker"\n'
        'or on the worker: pcbdc bridge serve --map %s=/the/same/directory/on/the/worker\n'
        'If the worker sees the same path, map it to itself.' % (path, known, path, path, path)
    )


# ---- Part 2: queue files and job states -----------------------------------------------------------------------
# The queue in use; main() points these at the selected directory before running a command.
BRIDGE = QUEUE = JOBS = WORKER = BUILT = RESTART = None
SETTINGS = None  # the Settings of this command
SERVING = False  # True in the worker, which shows its own view of every path


def use_queue(directory: Path | str) -> None:
    global BRIDGE, QUEUE, JOBS, WORKER, BUILT, RESTART
    BRIDGE = Path(directory)
    QUEUE, JOBS = BRIDGE / 'queue', BRIDGE / 'jobs'
    WORKER, BUILT, RESTART = BRIDGE / 'worker.json', BRIDGE / 'built.json', BRIDGE / 'restart'


def write_json(path: Path, data: Any) -> None:
    temporary = path.with_name(path.name + '.tmp-' + secrets.token_hex(3))
    with temporary.open('x') as stream:
        stream.write(json.dumps(data, indent=2) + '\n')
    os.replace(temporary, path)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def stamp(epoch: float | None = None) -> str:
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(epoch))


def duration(seconds: float | None) -> str:
    if seconds is None:
        return '?'
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return '%dh%02dm' % (seconds // 3600, seconds % 3600 // 60)
    return '%dm%02ds' % (seconds // 60, seconds % 60) if seconds >= 60 else '%ds' % seconds


def job_state(job_id: str) -> Report | None:
    status = read_json(JOBS / job_id / 'status.json')
    if status:
        return status
    if (QUEUE / (job_id + '.json')).exists():
        return dict(id=job_id, state='queued')
    if (JOBS / job_id).exists():
        return dict(id=job_id, state='claimed')
    return None


def job_record(job_id: str) -> Report | None:
    return read_json(JOBS / job_id / 'job.json') or read_json(QUEUE / (job_id + '.json'), {})


def job_children(job_id: str, *, recursive: bool = False) -> list[str]:
    found = []
    for path in sorted((JOBS / job_id / 'children').glob('*')):
        if path.name in found:
            continue
        found.append(path.name)
        if recursive:
            found.extend(job_children(path.name, recursive=True))
    return found


def finished(state: str | None) -> bool:
    """A state no worker will change again (a detached job may still be running)."""
    return bool(state) and state not in ACTIVE and state != 'detached'


def finished_at(job_id: str, status: Mapping[str, Any]) -> float | None:
    try:
        return time.mktime(time.strptime(status['finished'], '%Y-%m-%d %H:%M:%S'))
    except (KeyError, TypeError, ValueError):
        try:
            return (JOBS / job_id / 'status.json').stat().st_mtime
        except OSError:
            return None


def prunable(days: float, keep: int, now: float | None = None) -> list[list[str]]:
    """The job trees to remove: a top-level job with its descendants, all finished, every one more than `days`
    ago, and older than the newest `keep` finished trees. A tree with any active, detached or unreadable job stays,
    as does a child whose parent is still there."""
    now = time.time() if now is None else now
    if not JOBS.is_dir():
        return []
    jobs = {p.name: read_json(p / 'job.json', {}) or {} for p in JOBS.iterdir() if p.is_dir()}
    roots = sorted((j for j, record in jobs.items() if record.get('parent') not in jobs), reverse=True)
    trees, kept = [], 0
    for root in roots:  # IDs begin with the submit time: newest first
        tree = [j for j in dict.fromkeys([root, *job_children(root, recursive=True)]) if j in jobs]
        states = [read_json(JOBS / j / 'status.json') for j in tree]
        if not all(isinstance(st, dict) and finished(st.get('state')) for st in states):
            continue
        if kept < keep:
            kept += 1
            continue
        ages = [finished_at(j, st) for j, st in zip(tree, states)]
        if all(age is not None and now - age >= days * 86400 for age in ages):
            trees.append(tree)
    return trees


def remove_jobs(trees: Iterable[Sequence[str]]) -> tuple[int, int]:
    """Delete the job directories of `trees`, children first; returns (jobs, bytes) removed."""
    count = size = 0
    for tree in trees:
        for job_id in reversed(tree):
            directory = JOBS / job_id
            size += sum(p.stat().st_size for p in directory.rglob('*') if p.is_file() and not p.is_symlink())
            shutil.rmtree(directory)
            count += 1
    return count, size


def prune(options: argparse.Namespace) -> None:
    if options.days < 0 or options.keep < 0:
        raise ValueError('--days and --keep cannot be negative')
    trees = prunable(options.days, options.keep)
    if options.dry_run:
        jobs = [j for tree in trees for j in tree]
        print(
            'would remove %d job(s) finished more than %g day(s) ago, beyond the newest %d'
            % (len(jobs), options.days, options.keep)
        )
        for job_id in jobs:
            print('  ' + job_id)
        return
    count, size = remove_jobs(trees)
    print(
        'removed %d job(s) (%.1f MB) finished more than %g day(s) ago, beyond the newest %d'
        % (count, size / 1e6, options.days, options.keep)
    )


def parent_can_spawn(job_id: str) -> bool:
    if not re.fullmatch(r'[A-Za-z0-9_-]+', job_id):
        return False
    job = read_json(JOBS / job_id / 'job.json', {})
    state = job_state(job_id) or {}
    if not job.get('coordinator') or state.get('state') not in ('running', 'waiting-children'):
        return False
    if (JOBS / job_id / 'cancel').exists():
        return False
    return not job.get('parent') or parent_can_spawn(job['parent'])


def worker_maps() -> list[PathMap]:
    """Maps for displaying worker paths here: the configured ones, those the worker advertises, and the
    worker's own view of the queue directory."""
    if SERVING:
        return []
    worker = read_json(WORKER, {}) or {}
    maps = list(SETTINGS.maps)
    if worker.get('host') != socket.gethostname():
        maps += [PathMap(m['client'], m['worker'], 'worker') for m in worker.get('maps', [])]
    if worker.get('dir') and worker['dir'] != str(BRIDGE):
        maps.append(PathMap(str(BRIDGE), worker['dir'], 'queue directory'))
    return maps


def shown(value: Any) -> Any:
    return to_client(value, worker_maps())


# ---- Part 3: job targets and submit ---------------------------------------------------------------------------


def command(job: Mapping[str, Any]) -> list[str]:
    """argv for a job target; raises ValueError for anything but the known target kinds."""
    target, args = job.get('target', ''), list(job.get('args', []))
    if target == 'build':
        if not SOURCE_CHECKOUT:
            raise ValueError('The build target needs a pcbdc source checkout (with native/)')
        return [sys.executable, '-m', 'pcbdc', 'build']
    if target == 'unittest':
        return [sys.executable, '-m', 'unittest', *args]
    if target == 'search-worker':  # a persistent evaluator of pcbdc.search.workers.EvaluatorPool
        return [sys.executable, '-m', 'pcbdc.search.workers', *args]
    if target == 'pcbdc':
        if not args:
            raise ValueError('The pcbdc target needs a command line, e.g. pcbdc compile BOARD --output out')
        return [sys.executable, '-m', 'pcbdc', *args]
    return [sys.executable, str(script_path(job)), *args]


def script_path(job: Mapping[str, Any]) -> Path:
    """The script a target names: relative to the project, or absolute inside the project or pcbdc."""
    target, project = job.get('target', ''), job.get('project')
    if not target.endswith('.py'):
        raise ValueError(TARGETS_HELP + '; got: ' + target)
    path = Path(target).expanduser()
    if not path.is_absolute():
        if not project:
            raise ValueError('A script target is relative to the project; select one with --project PATH')
        path = Path(project) / path
    path = path.resolve()
    roots = [Path(project).resolve()] if project else []
    if not any(path.is_relative_to(root) for root in (*roots, PCBDC_HOME)) or not path.is_file():
        raise ValueError('Scripts must exist inside the project or pcbdc: ' + target)
    return path


def submit(options: argparse.Namespace) -> int:
    project, client_project = submit_project(options)
    if options.coordinator and (options.exclusive or options.target == 'build'):
        raise SystemExit('Coordinators cannot be exclusive or build jobs; put computation in child jobs')
    if options.parent:
        if not parent_can_spawn(options.parent):
            raise SystemExit('Parent must be an active --coordinator job')
        if not project:
            project = client_project = read_json(JOBS / options.parent / 'job.json', {}).get('project')
        ancestors = set()
        ancestor = options.parent
        while ancestor:
            if ancestor in ancestors:
                raise SystemExit('Cyclic parent metadata')
            ancestors.add(ancestor)
            ancestor = read_json(JOBS / ancestor / 'job.json', {}).get('parent')
        if ancestors.intersection(options.after or []):
            raise SystemExit('A child cannot depend on completion of an ancestor')
    worker = read_json(WORKER, {})
    if (
        options.coordinator
        and time.time() - worker.get('heartbeat', 0) < 15
        and 'child-jobs' not in worker.get('capabilities', [])
    ):
        raise SystemExit('Restart the bridge worker to enable coordinator/child jobs')
    args = list(options.args)
    view = submit_translator()
    job = dict(
        parent=options.parent,
        coordinator=options.coordinator,
        result=view(options.result) if options.result else None,
        project=project,
        client_project=client_project,
        target=view(options.target),
        args=[view(arg) for arg in args],
        client_args=args,
        label=options.label,
        exclusive=options.exclusive,
        priority=options.priority,
        after=options.after or [],
        build=not options.no_build,
        not_before=parse_time(options.not_before) if options.not_before else None,
        submitted=stamp(),
        submitted_from=socket.gethostname(),
    )
    try:  # checked in the client's view, which is the one this machine can read
        command(dict(job, project=client_project, target=options.target, args=args))
    except ValueError as error:
        raise SystemExit(str(error))
    for dependency in job['after']:
        if job_state(dependency) is None:
            raise SystemExit('Unknown dependency ' + dependency)
    QUEUE.mkdir(parents=True, exist_ok=True)
    # A millisecond stamp keeps queue (filename) order equal to submission order.
    now = time.time()
    job_id = (
        time.strftime('%Y%m%d-%H%M%S', time.localtime(now))
        + '%03d' % (int(now * 1000) % 1000)
        + '-'
        + secrets.token_hex(3)
    )
    policy.sign(job_id, job, options.sign_key or os.environ.get('PCBDC_BRIDGE_SIGN_KEY'))
    if options.parent:
        children = JOBS / options.parent / 'children'
        children.mkdir(exist_ok=True)
        (children / job_id).touch()
    write_json(QUEUE / (job_id + '.json'), job)
    print(job_id, flush=True)
    print(worker_line(), file=sys.stderr)
    if options.wait:
        return follow(job_id)
    return 0


def submit_maps() -> list[PathMap]:
    """The maps that apply to a submission from here; none inside a running job (already the worker's view)."""
    if os.environ.get('BRIDGE_JOB'):
        return []
    worker = read_json(WORKER, {}) or {}
    maps = list(SETTINGS.maps)
    if worker.get('host') and worker['host'] != socket.gethostname():
        maps += [PathMap(m['client'], m['worker'], 'worker') for m in worker.get('maps', [])]
    return maps


def submit_project(options: argparse.Namespace) -> tuple[str | None, str | None]:
    """(worker view, client view) of the job's project; (None, None) without one."""
    root = SETTINGS.project
    if root is None:
        return None, None
    resolved = str(Project.open(root).root)
    maps = submit_maps()
    if not maps:
        return resolved, resolved
    pairs = [(m.client, m.worker) for m in maps]
    worker = translate(str(root), pairs) or translate(resolved, pairs)
    if worker is None:
        raise unmapped(str(root), maps)
    return worker, str(root)


def submit_translator() -> Callable[[str], str]:
    """A function that rewrites one argument to the worker's view: absolute paths under a mapped prefix, also
    as the value of --name=PATH. Other arguments pass unchanged."""
    pairs = [(m.client, m.worker) for m in submit_maps()]

    def view(arg):
        if not pairs or not isinstance(arg, str):
            return arg
        name, separator, value = arg.partition('=') if arg.startswith('--') else ('', '', arg)
        if not value.startswith(('/', '~')):
            return arg
        mapped = translate(normal(value), pairs)
        return arg if mapped is None else name + separator + mapped

    return view


def parse_time(text: str) -> float:
    for form in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S', '%H:%M'):
        try:
            parsed = time.strptime(text, form)
        except ValueError:
            continue
        if form == '%H:%M':
            now = time.localtime()
            parsed = time.strptime('%04d-%02d-%02d %s' % (now.tm_year, now.tm_mon, now.tm_mday, text), '%Y-%m-%d %H:%M')
        return time.mktime(parsed)
    raise SystemExit('Unrecognized --not-before time: ' + text)


# ---- Part 4: following jobs -----------------------------------------------------------------------------------


def worker_line() -> str:
    """One line: is a worker alive on this queue, which machine is it, what is it running."""
    worker = read_json(WORKER)
    if not worker:
        return 'worker: no worker heartbeat in %s (start one with: pcbdc bridge serve)' % BRIDGE
    age = time.time() - worker.get('heartbeat', 0)
    alive = (
        'alive'
        if age < 5 * HEARTBEAT_S + 5 and not worker.get('stopped')
        else 'NOT RUNNING (last seen %s)' % worker.get('heartbeat_at')
    )
    paused = ', PAUSED %s' % worker['paused'] if worker.get('paused') else ''
    native = {True: 'native built', False: 'native not built', None: 'installed package'}[worker.get('native_built')]
    return 'worker: %s on %s (%s %s, Python %s, KiCad %s, %s)%s, current: %s' % (
        alive,
        worker.get('host'),
        worker.get('platform'),
        worker.get('machine'),
        worker.get('python_version'),
        worker.get('kicad'),
        native,
        paused,
        worker.get('current'),
    )


def worker_details() -> list[str]:
    """Lines about the worker's view of the queue and its path maps, when they differ from this machine's."""
    worker = read_json(WORKER, {}) or {}
    lines = []
    if worker.get('dir') and worker['dir'] != str(BRIDGE):
        lines.append('worker queue directory: %s (here: %s)' % (worker['dir'], BRIDGE))
    if worker.get('maps'):
        lines.append('worker path maps: ' + ', '.join(m['client'] + '=' + m['worker'] for m in worker['maps']))
    if SETTINGS.maps:
        lines.append('path maps here: ' + ', '.join(m.text() + ' (' + m.source + ')' for m in SETTINGS.maps))
    return lines


def runtime_estimate(job: Mapping[str, Any], status: Mapping[str, Any] | None = None) -> Report | None:
    try:
        return estimates.estimate(job, status or {}, JOBS, JOBS.parent / 'estimates.json')
    except (OSError, ValueError, KeyError, TypeError):
        return None  # An unavailable timing cache must not block job supervision.


def history_estimate(job: Mapping[str, Any]) -> float | None:
    estimate = runtime_estimate(job)
    return estimate['seconds'] if estimate else None


def estimate_text(estimate: Mapping[str, Any] | None, elapsed: float) -> tuple[float | None, str | None]:
    if not estimate or elapsed is None:
        return None, None
    total = estimate['seconds']
    detail = 'typical ~%s (%s–%s; %d timings)' % (
        duration(total),
        duration(estimate['lower_s']),
        duration(estimate['upper_s']),
        estimate['samples'],
    )
    if elapsed >= total:
        return None, detail + '; over estimate, remaining uncertain'
    return max(0, total - elapsed), detail


def last_line(path: Path) -> str:
    try:
        with path.open('rb') as stream:
            stream.seek(max(0, path.stat().st_size - 4096))
            lines = [line for line in stream.read().decode(errors='replace').splitlines() if line.strip()]
        return lines[-1].strip()[:140] if lines else ''
    except OSError:
        return ''


def describe(job_id: str, levels: Sequence[Mapping[str, Any]] | None = None) -> str:
    """One-line progress of an active job: nested steps, step percent, rough ETA."""
    directory = JOBS / job_id
    status = job_state(job_id) or {}
    job = job_record(job_id)
    if status.get('state') == 'queued':
        notes = []
        if job.get('after'):
            notes.append('after ' + ', '.join(job['after']))
        if job.get('exclusive'):
            notes.append('requires an exclusive slot')
        if job.get('not_before'):
            notes.append('not before ' + stamp(job['not_before']))
        if job.get('priority'):
            notes.append('priority ' + str(job['priority']))
        return 'queued | ' + (' | '.join(notes) or 'waiting for a worker slot')
    if job.get('parent'):
        parent_note = 'parent ' + job['parent']
    else:
        parent_note = 'coordinator; no compute slot' if job.get('coordinator') else ''
    now = time.time()
    if status.get('state') == 'waiting-children':
        elapsed = now - status.get('run_started_epoch', status.get('started_epoch', now))
        eta, detail = estimate_text(runtime_estimate(job, status), elapsed)
        return 'waiting-children | elapsed %s%s | %d children | no compute slot%s' % (
            duration(elapsed),
            '' if eta is None else ' | ETA ~%s' % duration(eta),
            len(status.get('waiting_for', [])),
            ' | ' + detail if detail else '',
        )
    elapsed = now - status['started_epoch'] if status.get('started_epoch') else None
    parts, eta = [], None
    if levels is None:
        levels = progress_levels(str(directory / 'progress'))
    for index, level in enumerate(levels):
        fraction, left = progress_remaining(level, now)
        label = level.get('name', '?')
        if level.get('step') is not None and level.get('total'):
            label = '%s/%s %s' % (level['step'], level['total'], label)
        if fraction is not None:
            label += ' %s%d%%' % ('~' if level.get('fraction') is None else '', round(100 * fraction))
        parts.append(label)
        # The deepest estimate wins; outer levels add only the steps after theirs.
        if left is not None:
            eta = left + sum(outer.get('later_s') or 0 for outer in levels[:index])
    if not parts:
        eta, detail = estimate_text(runtime_estimate(job, status), elapsed)
        if detail:
            parts.append(detail)
        tail = last_line(directory / 'output.log')
        if tail:
            parts.append('log: ' + tail)
    text = ' > '.join(parts) or status.get('state', '?')
    if parent_note:
        text = parent_note + ' | ' + text
    return '%s | elapsed %s%s | %s' % (
        status.get('state', '?'),
        duration(elapsed),
        '' if eta is None else ' | ETA ~%s' % duration(eta),
        text,
    )


def follow(job_id: str, stream_log: bool = True) -> int:
    offset = 0
    log_path = JOBS / job_id / 'output.log'
    while True:
        state = job_state(job_id)
        if state is None:
            raise SystemExit('Unknown job ' + job_id)
        if stream_log and log_path.exists():
            with log_path.open() as stream:
                stream.seek(offset)
                chunk = stream.read()
                offset = stream.tell()
            if chunk:
                sys.stdout.write(chunk)
                sys.stdout.flush()
        if state['state'] not in ACTIVE and state['state'] != 'detached':
            for line in shown(state.get('result_summary', [])):
                print(line)
            print(
                '\n== %s: %s rc=%s elapsed=%s'
                % (job_id, state['state'], state.get('returncode'), duration(state.get('elapsed_s'))),
                file=sys.stderr,
            )
            return 0 if state['state'] == 'finished' and state.get('returncode') == 0 else 1
        time.sleep(2)


def status(options: argparse.Namespace) -> None:
    print(worker_line())
    for line in worker_details():
        print(line)
    queued = sorted(QUEUE.glob('*.json')) if QUEUE.exists() else []
    for path in queued:
        job = read_json(path, {})
        notes = []
        if job.get('parent'):
            notes.append('parent ' + job['parent'])
        if job.get('coordinator'):
            notes.append('coordinator; no compute slot')
        if job.get('priority'):
            notes.append('priority %s' % job['priority'])
        if job.get('after'):
            notes.append('after %s' % ','.join(job['after']))
        if job.get('not_before'):
            notes.append('not before %s' % stamp(job['not_before']))
        print('%-28s %-13s %s %s' % (path.stem, 'queued', job_title(job), '; '.join(notes)))
    rows = sorted(JOBS.iterdir())[-options.limit :] if JOBS.exists() else []
    for directory in rows:
        state = job_state(directory.name) or {}
        job = read_json(directory / 'job.json', {})
        if job.get('parent'):
            print('    child of ' + job['parent'])
        print(
            '%-28s %-13s rc=%-4s %8s  %s'
            % (
                directory.name,
                state.get('state'),
                state.get('returncode'),
                duration(state.get('elapsed_s')) if state.get('elapsed_s') is not None else '',
                job_title(job),
            )
        )
        if state.get('state') in ('building', 'running', 'waiting-children'):
            print('    %s' % describe(directory.name))
        elif state.get('error'):
            print('    %s' % shown(state['error']))
        elif state.get('result_summary'):
            for line in shown(state['result_summary']):
                print('    ' + line)


def monitor_jobs(job_ids: Iterable[str], monitor: Monitor, seen: dict[str, str]) -> None:
    """Render lifecycle transitions from persisted state for watch/wait clients."""
    monitor.begin()
    try:
        for job_id in job_ids:
            state = job_state(job_id)
            if state is None:
                continue
            directory = JOBS / job_id
            if job_id not in seen:
                monitor.start(job_id, job_record(job_id), directory)
            if state['state'] in ACTIVE or state['state'] == 'detached':
                levels = progress_levels(str(directory / 'progress'))
                monitor.progress(job_id, state['state'], levels, describe(job_id, levels))
            elif seen.get(job_id) != state['state']:
                summary = state.get('result_summary', [])
                if state.get('error'):
                    summary = [*summary, state['error']]
                monitor.finish(
                    job_id, state['state'], duration(state.get('elapsed_s')), state.get('returncode'), shown(summary)
                )
            seen[job_id] = state['state']
    finally:
        monitor.end()


def watch(options: argparse.Namespace) -> None:
    monitor = Monitor(interval=PROGRESS_EVERY_S)
    seen = {}
    worker = None
    try:
        monitor.event('pcbdc bridge monitor | Ctrl-C to stop watching')
        while True:
            current = worker_line()
            if current != worker:
                monitor.event(current)
                worker = current
            # Keep all active jobs visible, even when older than --limit history.
            jobs = sorted(p.name for p in JOBS.iterdir()) if JOBS.exists() else []
            active = [job_id for job_id in jobs if (job_state(job_id) or {}).get('state') in (*ACTIVE, 'detached')]
            history = jobs[-options.limit :] if options.limit > 0 else []
            queued = [p.stem for p in sorted(QUEUE.glob('*.json'))]
            monitor_jobs(sorted(set(active + history + queued + list(seen))), monitor, seen)
            monitor.pause(options.interval)
    except KeyboardInterrupt:
        pass
    finally:
        monitor.close('Monitor closed; jobs continue on the worker.')


def wait(options: argparse.Namespace) -> int:
    monitor = Monitor(interval=PROGRESS_EVERY_S)
    seen = {}
    try:
        while True:
            state = job_state(options.job)
            if state is None:
                raise SystemExit('Unknown job ' + options.job)
            monitor_jobs([options.job, *job_children(options.job, recursive=True)], monitor, seen)
            if seen[options.job] not in (*ACTIVE, 'detached'):
                return (
                    0
                    if seen[options.job] == 'finished' and (job_state(options.job) or {}).get('returncode') == 0
                    else 1
                )
            monitor.pause(1)
    except KeyboardInterrupt:
        return 130
    finally:
        monitor.close('Monitor closed.')


def show(options: argparse.Namespace) -> None:
    state = job_state(options.job)
    if state is None:
        raise SystemExit('Unknown job ' + options.job)
    job = job_record(options.job)
    print(json.dumps(dict(job=job, status=shown(state), paths=job_paths(options.job, job, state)), indent=2))


def job_paths(job_id: str, job: Mapping[str, Any], state: Mapping[str, Any]) -> dict:
    """The files a job reported, in this machine's view: log, project, result, output directory, report."""
    directory = JOBS / job_id
    paths = dict(directory=str(directory), log=str(directory / 'output.log'))
    project = Path(job.get('project') or ENGINE_ROOT)
    if job.get('project'):
        paths['project'] = str(project)
    if job.get('result'):
        paths['result'] = str(project / job['result'])
    output = output_argument(job.get('args', []))
    if output:
        paths['output'] = str(project / output)
    report = next((line[8:] for line in state.get('result_summary', []) if line.startswith('Report: ')), None)
    if report:
        paths['report'] = report
    return shown(paths)


def log(options: argparse.Namespace) -> int | None:
    if options.follow:
        return follow(options.job)
    path = JOBS / options.job / 'output.log'
    print(path.read_text() if path.exists() else '(no output yet: %s)' % (job_state(options.job) or {}).get('state'))


def restart(options: argparse.Namespace) -> None:
    BRIDGE.mkdir(parents=True, exist_ok=True)
    RESTART.touch()
    print('restart requested; the worker reloads once it is idle')


def cancel_one(job_id: str) -> None:
    queued = QUEUE / (job_id + '.json')
    directory = JOBS / job_id
    if queued.exists():
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(queued, directory / 'job.json')
        except FileNotFoundError:
            pass
        else:
            job = read_json(directory / 'job.json', {})
            write_json(
                directory / 'status.json',
                dict(id=job_id, state='cancelled', finished=stamp(), parent=job.get('parent')),
            )
            return
    state = job_state(job_id) or {}
    if directory.exists() and state.get('state') in (*ACTIVE, 'detached'):
        (directory / 'cancel').touch()


def cancel_descendants(job_id: str) -> list[str]:
    pending = []
    for child in reversed(job_children(job_id, recursive=True)):
        if (job_state(child) or {}).get('state') in (*ACTIVE, 'detached'):
            pending.append(child)
            cancel_one(child)
    return pending


def cancel(options: argparse.Namespace) -> None:
    if job_state(options.job) is None:
        raise SystemExit('Unknown job ' + options.job)
    children = cancel_descendants(options.job)
    cancel_one(options.job)
    print('cancel requested%s' % (' for parent and %d child job(s)' % len(children) if children else ''))


def fetch(options: argparse.Namespace) -> None:
    """Without a remote, the files are already reachable here: print where."""
    state = job_state(options.job)
    if state is None:
        raise SystemExit('Unknown job ' + options.job)
    paths = job_paths(options.job, job_record(options.job), state)
    print('Local results are already available. Use --remote USER@HOST to copy remote results.')
    for key in ('output', 'result', 'report', 'log'):
        if key in paths:
            print('%s: %s' % (key, paths[key]))


# ---- Part 5: the worker ---------------------------------------------------------------------------------------


def native_fingerprint() -> str | None:
    if not SOURCE_CHECKOUT:
        return None
    paths = [ENGINE_ROOT / 'CMakeLists.txt']
    for folder in ('native', 'schema'):
        paths += [p for p in (ENGINE_ROOT / folder).rglob('*') if p.is_file() and '__pycache__' not in p.parts]
    return digest({str(p.relative_to(ENGINE_ROOT)): file_digest(p) for p in sorted(paths)})


def library_digest() -> Report | None:
    found = next((p for p in LIBRARIES if p.is_file()), None)
    if not found:
        return None
    name = found.relative_to(ENGINE_ROOT) if found.is_relative_to(ENGINE_ROOT) else found
    return dict(path=str(name), sha256=file_digest(found))


def kicad_version() -> str | None:
    from pcbdc.check import find_kicad_cli

    try:
        output = subprocess.check_output(
            [find_kicad_cli() or 'kicad-cli', 'version'], text=True, timeout=30, stderr=subprocess.DEVNULL
        )
        return output.strip().splitlines()[-1]
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


def notify(text: str) -> None:
    """A desktop notification where one is available; silently nothing elsewhere."""
    if sys.platform == 'darwin':
        script = 'display notification %s with title "pcbdc bridge"' % json.dumps(text)
        subprocess.run(['osascript', '-e', script], check=False, capture_output=True)
    elif shutil.which('notify-send') and os.environ.get('DISPLAY'):
        subprocess.run(['notify-send', 'pcbdc bridge', text], check=False, capture_output=True)


def bridge_hash() -> str:
    """Digest of the bridge's own source; the idle worker reloads itself when it changes."""
    files = sorted(Path(__file__).resolve().parent.glob('*.py'))
    return hashlib.sha256(b''.join(path.read_bytes() for path in files)).hexdigest()


def reexec(reason: str) -> None:
    # Only called between jobs: a running job is never interrupted by a reload.
    print('[%s] restarting worker: %s' % (stamp(), reason), flush=True)
    RESTART.unlink(missing_ok=True)
    package_parent = str(Path(pcbdc.__file__).resolve().parents[1])
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([package_parent, *filter(None, [os.environ.get('PYTHONPATH')])]))
    os.execve(sys.executable, [sys.executable, '-m', 'pcbdc.bridge', *ARGV], env)


class Worker:
    """Runs queued jobs on this machine: scheduling, native rebuilds, job processes, completion records."""

    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.roots, self.mirrors = policy.projects(options, SETTINGS.project)
        self.admission = policy.Admission(options.require_key)
        self.monitor = Monitor(interval=PROGRESS_EVERY_S)
        self.monitor_seen = {}
        self.running = {}
        self.build = None  # the job currently compiling the native library, if any
        self.paused = None
        self.pruned = 0.0  # when finished jobs were last pruned
        self.info = dict(
            host=socket.gethostname(),
            platform=sys.platform,
            machine=platform.machine(),
            python=sys.executable,
            python_version=platform.python_version(),
            pcbdc=getattr(pcbdc, '__version__', None),
            pcbdc_home=str(PCBDC_HOME),
            source_checkout=SOURCE_CHECKOUT,
            native_built=(library_digest() is not None) if SOURCE_CHECKOUT else None,
            kicad=kicad_version(),
            cmake=shutil.which('cmake'),
            dir=str(BRIDGE),
            maps=[dict(client=m.client, worker=m.worker) for m in SETTINGS.maps],
            pid=os.getpid(),
            started=stamp(),
            slots=options.slots,
            cpu_count=os.cpu_count(),
            protocol=4,
            signed_jobs=bool(self.admission.keys),
            capabilities=['coordinators', 'child-jobs', 'path-maps', 'prune'],
            prune=dict(days=options.prune_days, keep=options.keep_jobs) if options.prune_days else None,
        )

    def beat(self) -> None:
        jobs = {job_id: record['status']['state'] for job_id, record in self.running.items()}
        write_json(
            WORKER,
            dict(
                self.info,
                heartbeat=time.time(),
                heartbeat_at=stamp(),
                current=jobs or None,
                paused=self.paused,
                used_slots=sum(
                    not r['job'].get('coordinator') or r['status']['state'] == 'building' for r in self.running.values()
                ),
            ),
        )

    def recover(self) -> None:
        # A job left active by a previous worker on this host survives only if its
        # process is still alive (jobs run in their own sessions); it stays detached.
        for path in JOBS.glob('*/status.json'):
            status = read_json(path, {})
            if status.get('state') in ACTIVE[1:] and status.get('host') == self.info['host']:
                alive = False
                try:
                    os.kill(int(status.get('pid') or 0), 0)
                    alive = bool(status.get('pid'))
                except (OSError, ValueError):
                    pass
                status.update(state='detached' if alive else 'abandoned', finished=None if alive else stamp())
                write_json(path, status)

    def serve(self) -> None:
        QUEUE.mkdir(parents=True, exist_ok=True)
        JOBS.mkdir(parents=True, exist_ok=True)
        if self.options.shared:
            self.monitor.event('Trusted shared queue: jobs run as the host user without a sandbox.')
        if not self.info['kicad']:
            print('warning: kicad-cli not found (set PCBDC_KICAD_CLI); KiCad checks will fail', file=sys.stderr)
        if SOURCE_CHECKOUT and not self.info['cmake']:
            print('warning: cmake is not on PATH; native rebuilds will fail', file=sys.stderr)
        self.recover()
        global SERVING
        SERVING = True
        self.monitor.event(
            'pcbdc bridge | %s | %d slot(s) | KiCad %s' % (self.info['host'], self.options.slots, self.info['kicad']),
            'Queue: %s | pcbdc: %s' % (BRIDGE, PCBDC_HOME),
            *(['Path maps: ' + ', '.join(m.text() for m in SETTINGS.maps)] if SETTINGS.maps else []),
        )
        stop = []
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        loaded = bridge_hash()
        try:
            while not stop:
                if not self.running and RESTART.exists():
                    self.monitor.close('Worker restarting: restart requested')
                    reexec('restart requested')
                if not self.running and bridge_hash() != loaded:
                    self.monitor.close('Worker restarting: bridge changed on disk')
                    reexec('bridge changed on disk')
                self.monitor.begin()
                for job_id in list(self.running):
                    if self.advance(self.running[job_id]):
                        del self.running[job_id]
                self.schedule()
                self.beat()
                self.prune()
                queued = [p.stem for p in sorted(QUEUE.glob('*.json'))]
                monitor_jobs(
                    sorted(set(queued + list(self.running) + list(self.monitor.rows))), self.monitor, self.monitor_seen
                )
                self.monitor.end()
                if self.options.once and not self.running and not any(QUEUE.glob('*.json')):
                    break
                self.monitor.pause(1 if self.running else self.options.poll)
        except KeyboardInterrupt:
            pass
        except Exception as error:  # never leave the queue without a worker
            import traceback

            self.monitor.close('Worker error; restarting after cleanup')
            traceback.print_exc()
            for record in self.running.values():
                terminate(record['process'])
            time.sleep(5)
            reexec('worker error: ' + repr(error)[:200])
        self.monitor.close('Worker stopping')
        for record in self.running.values():
            record['cancelled'] = True
            (record['directory'] / 'cancel').touch()
            cancel_descendants(record['id'])
        for record in sorted(self.running.values(), key=lambda r: bool(r['job'].get('coordinator'))):
            if record.get('process'):
                terminate(record['process'])
                self.finish(record, record['process'].returncode, 'cancelled')
        write_json(WORKER, dict(self.info, heartbeat=time.time(), heartbeat_at=stamp(), current=None, stopped=stamp()))
        print('bridge worker stopped', flush=True)

    def prune(self) -> None:
        if not self.options.prune_days or time.time() - self.pruned < PRUNE_EVERY_S:
            return
        self.pruned = time.time()
        try:
            count, size = remove_jobs(prunable(self.options.prune_days, self.options.keep_jobs))
        except OSError as error:
            self.monitor.event('Prune failed: %s' % error)
            return
        if count:
            self.monitor.event('Pruned %d finished job(s), %.1f MB' % (count, size / 1e6))

    def schedule(self) -> None:
        free_gb = shutil.disk_usage(BRIDGE).free / 1e9
        if free_gb < self.options.min_free_gb:
            if not self.paused:
                self.monitor.event('PAUSED | %.1f GB free < %.1f GB' % (free_gb, self.options.min_free_gb))
            self.paused = 'low disk: %.1f GB free' % free_gb
            return
        self.paused = None
        compute = [r for r in self.running.values() if not r['job'].get('coordinator')]
        coordinators = [r for r in self.running.values() if r['job'].get('coordinator')]
        if self.build or any(r['exclusive'] for r in compute):
            return
        pending = []
        for path in QUEUE.glob('*.json'):
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', path.stem) or path.is_symlink() or not path.is_file():
                if path.is_symlink() or path.is_file():
                    path.rename(path.with_suffix('.invalid'))
                else:
                    raise SystemExit(f'Unsupported queue entry: {path}')
                continue
            try:
                job = read_json(path)
                if not isinstance(job, dict):
                    raise TypeError('Invalid job record')
                self.admission.verify(path.stem, job, self.running)
                if not self.options.shared and job.get('submitted_from') != self.info['host']:
                    raise ValueError('Different submitting host, use --shared on a trusted VM queue')
                policy.check_job(job, self.roots, self.mirrors)
            except (ValueError, TypeError, OSError, RecursionError, RuntimeError) as error:
                self.reject(path, str(error))
                continue
            pending.append((path, job))
        pending.sort(key=lambda item: (-int(item[1].get('priority') or 0), item[0].name))
        stale = None
        for path, job in pending:
            if job.get('coordinator'):
                if len(coordinators) >= self.options.coordinators:
                    continue
            elif len(compute) >= self.options.slots:
                continue
            if job.get('parent') and not parent_can_spawn(job['parent']):
                self.skip(path, job, 'parent is no longer an active coordinator')
                continue
            if job.get('not_before') and time.time() < job['not_before']:
                continue
            states = [(job_state(dep) or {}).get('state') for dep in job.get('after', [])]
            if any(state in FAILED or state is None for state in states):
                self.skip(path, job, 'dependency did not succeed: %s' % dict(zip(job['after'], states)))
                continue
            if any(
                state != 'finished' or (job_state(dep) or {}).get('returncode') != 0
                for dep, state in zip(job.get('after', []), states)
            ):
                continue
            if job.get('exclusive') and compute:
                return  # an exclusive job holds back lower-priority work until the worker is idle
            if stale is None:
                stale = SOURCE_CHECKOUT and native_fingerprint() != (read_json(BUILT, {}) or {}).get('native')
            needs_build = job.get('target') == 'build' or (job.get('build', True) and stale)
            if needs_build and compute:
                return  # rebuilding replaces the library under running jobs; wait for idle
            record = self.claim(path, job, needs_build)
            if record:
                self.running[record['id']] = record
                (coordinators if job.get('coordinator') else compute).append(record)
                if record['status']['state'] == 'building' or record['exclusive']:
                    return

    def reject(self, path, reason):
        directory = JOBS / path.stem
        try:
            directory.mkdir()
        except FileExistsError:
            path.unlink(missing_ok=True)
            return
        try:
            os.replace(path, directory / 'rejected.json')
        except FileNotFoundError:
            directory.rmdir()
            return
        write_json(directory / 'job.json', {'target': 'rejected'})
        write_json(
            directory / 'status.json', {'id': path.stem, 'state': 'rejected', 'error': reason, 'finished': stamp()}
        )
        self.monitor.event(f'Rejected {path.stem}: {reason}')

    def skip(self, path: Path, job: Mapping[str, Any], reason: str) -> None:
        directory = JOBS / path.stem
        directory.mkdir(parents=True, exist_ok=True)
        os.replace(path, directory / 'job.json')
        write_json(
            directory / 'status.json',
            dict(
                id=path.stem,
                state='skipped',
                error=reason,
                finished=stamp(),
                target=job.get('target'),
                label=job.get('label'),
                parent=job.get('parent'),
                coordinator=bool(job.get('coordinator')),
            ),
        )
        self.monitor.start(path.stem, job, directory)
        self.monitor.finish(path.stem, 'skipped', '0s', summary=[reason])

    def claim(self, path: Path, job: Report, needs_build: bool) -> Report | None:
        job_id = path.stem
        directory = JOBS / job_id
        try:
            directory.mkdir()
        except FileExistsError:
            path.unlink(missing_ok=True)
            return None
        try:
            os.replace(path, directory / 'job.json')
        except OSError:
            directory.rmdir()
            return None
        status = dict(
            id=job_id,
            host=self.info['host'],
            machine=self.info['machine'],
            python=self.info['python_version'],
            kicad=self.info['kicad'],
            project=job.get('project'),
            target=job.get('target'),
            args=job.get('args', []),
            label=job.get('label'),
            started=stamp(),
            started_epoch=time.time(),
            parent=job.get('parent'),
            coordinator=bool(job.get('coordinator')),
        )
        try:
            if read_json(directory / 'job.json') != job:
                raise ValueError('Job changed during admission')
            status['argv'] = command(job)
            self.admission.consume(job_id)
        except (ValueError, OSError) as error:
            status.update(state='rejected', error=str(error), finished=stamp())
            write_json(directory / 'status.json', status)
            self.monitor.start(job_id, job, directory)
            self.monitor.finish(job_id, 'rejected', '0s', summary=[str(error)])
            return None
        record = dict(
            id=job_id,
            job=job,
            directory=directory,
            status=status,
            exclusive=bool(job.get('exclusive')),
            log=(directory / 'output.log').open('w'),
            start=time.monotonic(),
            cancelled=False,
            process=None,
        )
        self.monitor.start(job_id, job, directory)
        if needs_build:
            self.start_build(record)
        else:
            self.start_job(record)
        return record

    def start_build(self, record: Report) -> None:
        record['build_native'] = native_fingerprint()
        record['log'].write('== bridge: native sources changed since the last build; rebuilding build/\n')
        record['log'].flush()
        record['process'] = subprocess.Popen(
            policy.limited(command(dict(target='build')), self.options),
            cwd=ENGINE_ROOT,
            env=dict(policy.environment(self.options), PYTHONPATH=str(ENGINE_ROOT / 'python')),
            stdin=subprocess.DEVNULL,
            stdout=record['log'],
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        record['status'].update(state='building', pid=record['process'].pid)
        write_json(record['directory'] / 'status.json', record['status'])
        self.build = record['id']

    def start_job(self, record: Report) -> bool:
        status = record['status']
        project = record['job'].get('project')
        try:
            sources = source_inventory(project or ENGINE_ROOT)
            status.update(source_digest=digest(sources), source_files=len(sources))
        except OSError as error:  # an installed package has no source tree to inventory
            status.update(source_digest=None, source_error=str(error))
        status.update(native_fingerprint=native_fingerprint(), library=library_digest(), run_started_epoch=time.time())
        if record['job'].get('target') == 'build':
            return self.finish(record, 0)
        if record['process'] is not None:
            # The project may have changed while the engine was being rebuilt.
            try:
                policy.check_job(record['job'], self.roots, self.mirrors)
                status['argv'] = command(record['job'])
            except (ValueError, OSError, RuntimeError) as error:
                status['error'] = str(error)
                return self.finish(record, 1, 'rejected')
        env = dict(
            policy.environment(self.options),
            PYTHONUNBUFFERED='1',
            BRIDGE_JOB=record['id'],
            BRIDGE_PROGRESS=str(record['directory'] / 'progress'),
            BRIDGE_PROGRESS_DEPTH='0',
            PCBDC_BRIDGE_DIR=str(BRIDGE),
            BRIDGE_COORDINATOR='1' if record['job'].get('coordinator') else '0',
        )
        self.admission.delegate(record, env)
        if self.options.shared:
            env['PCBDC_BRIDGE_SHARED'] = '1'
        env.pop('PCBDC_PROJECT', None)
        if project:
            env['PCBDC_PROJECT'] = project
        python_path = [str(Path(pcbdc.__file__).resolve().parents[1]), *([project] if project else [])]
        env['PYTHONPATH'] = os.pathsep.join([*python_path, *([str(ENGINE_ROOT)] if SOURCE_CHECKOUT else [])])
        record['log'].write('== bridge: %s\n' % ' '.join(status['argv']))
        record['log'].flush()
        record['process'] = subprocess.Popen(
            policy.limited(status['argv'], self.options),
            stdin=subprocess.DEVNULL,
            cwd=project or (ENGINE_ROOT if SOURCE_CHECKOUT else None),
            stdout=record['log'],
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
        status.update(state='running', pid=record['process'].pid)
        write_json(record['directory'] / 'status.json', status)
        return False

    def advance(self, record: Report) -> bool:
        """Advance one job; True once it has finished and been recorded."""
        process = record['process']
        expired = (
            self.options.timeout
            and time.monotonic() - record['start'] >= self.options.timeout
            and process.poll() is None
        )
        if expired:
            record['status']['error'] = f'Job timed out after {self.options.timeout} seconds'
            record['timed_out'] = True
        if not record['cancelled'] and (expired or (record['directory'] / 'cancel').exists()):
            record['cancelled'] = True
            cancel_descendants(record['id'])
            if process.poll() is None:
                terminate(process)
        if process.poll() is None:
            if record['job'].get('coordinator') and record['status']['state'] != 'building':
                waiting = read_json(record['directory'] / 'waiting.json', {})
                children = waiting.get('children', [])
                state = 'waiting-children' if children else 'running'
                if state != record['status']['state'] or children != record['status'].get('waiting_for', []):
                    record['status'].update(state=state, waiting_for=children)
                    write_json(record['directory'] / 'status.json', record['status'])
            return False
        if record['status']['state'] == 'building':
            self.build = None
            if record['cancelled'] or process.returncode != 0:
                return self.finish(record, process.returncode, 'cancelled' if record['cancelled'] else 'build-failed')
            write_json(
                BUILT, dict(native=record['build_native'], library=library_digest(), built=stamp(), job=record['id'])
            )
            self.info['native_built'] = library_digest() is not None
            return self.start_job(record)
        return self.finish(record, process.returncode)

    def finish(self, record: Report, returncode: int, state: str | None = None) -> bool:
        pending = cancel_descendants(record['id'])
        if pending and not record['cancelled'] and returncode == 0:
            returncode = 1
            record['status']['error'] = 'Coordinator exited with unfinished children: ' + ', '.join(pending)
        # A completed evaluator may leave checker processes in its session.
        # Reap them before publishing completion (the controller may now prune).
        try:
            os.killpg(record['process'].pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            if record['process'].poll() is None:
                raise
        record['log'].close()
        status = record['status']
        if record.get('timed_out'):
            state, returncode = 'failed', 124
        state = state or ('cancelled' if record['cancelled'] else 'finished' if returncode == 0 else 'failed')
        status.update(
            state=state,
            returncode=returncode,
            waiting_for=[],
            elapsed_s=round(time.monotonic() - record['start'], 1),
            finished=stamp(),
        )
        status['finished_epoch'] = time.time()
        status['execution_s'] = (
            status['elapsed_s']
            if record['job'].get('target') == 'build'
            else max(
                0,
                status['finished_epoch']
                - status.get('run_started_epoch', status['finished_epoch'] - status['elapsed_s']),
            )
        )
        try:
            features = estimates.features(record['job'], status)
            if features:
                status['estimate_features'] = features
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            status['result_summary'] = result_summary(record['job'], status, record['directory'])
        except Exception as error:
            status['result_summary'] = ['Could not summarize result: ' + str(error)]
        phases = self.monitor.phase_summary(record['id'])
        if not any(line.startswith('Measured phase work') for line in status['result_summary']):
            status['result_summary'].extend(phases)
        self.monitor_seen[record['id']] = state
        (record['directory'] / 'result.txt').write_text('\n'.join(status['result_summary']) + '\n')
        write_json(record['directory'] / 'status.json', status)
        line = '%s %s rc=%s %s' % (state, record['id'], returncode, duration(status['elapsed_s']))
        self.monitor.finish(record['id'], state, duration(status['elapsed_s']), returncode, status['result_summary'])
        if self.options.notify:
            notify(
                '%s: %s\n%s'
                % (
                    record['job'].get('label') or record['job'].get('target'),
                    line,
                    '; '.join(status['result_summary'][:2]),
                )
            )
        return True


def descendants(pid: int) -> list[int]:
    # Native workers may start their own sessions, so a process group can miss them.
    table = subprocess.check_output(['ps', '-A', '-o', 'pid=,ppid='], text=True)
    children = {}
    for line in table.splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    found, stack = [], [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            found.append(child)
            stack.append(child)
    return found


def terminate(process: subprocess.Popen) -> None:
    try:
        victims = descendants(process.pid) + [process.pid]
    except (OSError, subprocess.SubprocessError) as error:
        print(f'Cannot enumerate descendants ({error}); stopping the job process group only', file=sys.stderr)
        victims = [-process.pid]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in victims:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        try:
            process.wait(15)
            break
        except subprocess.TimeoutExpired:
            pass
    for pid in victims:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ---- Part 6: result summaries ---------------------------------------------------------------------------------


def report_metrics(report: Mapping[str, Any]) -> list[str]:
    """Only summarize checked/retained measurements, never rejected proposals."""
    candidate = report.get('best') or report.get('state')
    if isinstance(candidate, dict) and candidate.get('eligible'):
        report = candidate
    cases = report.get('cases')
    rows = []
    if isinstance(cases, list):
        for case in cases:
            retained = case.get('retained') or {}
            check = retained.get('check') or case.get('check') or {}
            rows.append(
                dict(
                    opens=check.get('missing_connection_records', case.get('opens')),
                    errors=check.get('physical_errors'),
                    warnings=check.get('warnings'),
                    dangling=retained.get('dangling_copper'),
                )
            )
    else:
        check = report.get('check') or report
        if not any(key in check for key in ('missing_connection_records', 'opens', 'physical_errors', 'warnings')):
            return []
        rows = [
            dict(
                opens=check.get('missing_connection_records', check.get('opens')),
                errors=check.get('physical_errors'),
                warnings=check.get('warnings'),
                dangling=report.get('dangling_copper'),
            )
        ]
    if not rows:
        return []
    fields = []
    for key, label in [
        ('opens', 'opens'),
        ('errors', 'DRC errors'),
        ('warnings', 'warnings'),
        ('dangling', 'dangling copper'),
    ]:
        values = [r[key] for r in rows if type(r[key]) is int and r[key] >= 0]
        if key == 'dangling' and not values:
            continue
        if not values:
            fields.append('%s not reported' % label)
        else:
            value = '%d %s' % (sum(values), label)
            if len(values) != len(rows):
                value += ' (%d/%d cases measured)' % (len(values), len(rows))
            fields.append(value)
    return ['Metrics: ' + ' | '.join(fields)]


def report_phase_times(report: Mapping[str, Any]) -> list[str]:
    """Sum explicit measured work; parallel phase work is not job wall time."""
    phases = {}

    def add(name, value):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            phases[name] = phases.get(name, 0) + value

    for case in report.get('cases', []):
        add('place', case.get('placement_s'))
        add('access', case.get('access_s'))
        for row in case.get('iterations', []):
            operation = row.get('operation') or {}
            add('plan', operation.get('global_call_s'))
            add('route', operation.get('native_call_s'))
            add('check', (row.get('check') or {}).get('drc_s'))
            add('export', row.get('export_s'))
    if not report.get('cases'):
        add('check', (report.get('check') or {}).get('drc_s'))
    return (
        [
            'Measured phase work (sum): '
            + ' | '.join(
                '%s %.1fs' % (key, phases[key])
                for key in ('place', 'access', 'plan', 'route', 'check', 'export')
                if key in phases
            )
        ]
        if phases
        else []
    )


def result_summary(job: Mapping[str, Any], status: Mapping[str, Any], directory: Path) -> list[str]:
    """Summarize explicit job output only; never mistake a stale report for a result."""
    output = output_argument(job.get('args', []))
    lines, report = [], None
    base = Path(job.get('project') or ENGINE_ROOT)
    path = report_path(job, output) if output is not None else None
    if job.get('result'):
        path = base / job['result']
    if path and path.is_file() and path.stat().st_mtime >= status.get('run_started_epoch', float('inf')):
        report = read_json(path, {})
        if isinstance(report, dict):
            lines.extend(report_metrics(report))
            lines.extend(report_phase_times(report))
            lines.extend(report_lines(report, status))
            lines.append('Report: ' + str(absolute(path)))  # unresolved: path maps match the job's own view
    if not lines:
        lines.extend(log_lines(job, status, directory))
    if status.get('state') == 'failed' and isinstance(report, dict) and report.get('cases'):
        lines.append(
            'Exit %s: not every seed is finished (opens, a failed seed or blocking requirements); see summary.md'
            % status.get('returncode')
        )
    elif status.get('state') != 'finished':
        lines.append('Job did not succeed; inspect ' + str(directory / 'output.log'))
    return lines


def report_path(job: Mapping[str, Any], output: str) -> Path:
    """A run's report.json: under the job's project, or under the directory a wrapper job selects with --project
    (`JOB --project sub -- pcbdc run ... --output runs/X` writes PROJECT/sub/runs/X)."""
    base = Path(job.get('project') or ENGINE_ROOT)
    args = list(job.get('args', []))
    roots = [base / args[i + 1] for i, arg in enumerate(args) if arg == '--project' and i + 1 < len(args)] + [base]
    found = [root / output / 'report.json' for root in roots if (root / output / 'report.json').is_file()]
    return found[0] if found else base / output / 'report.json'


def run_outcome(report: Mapping[str, Any]) -> str | None:
    """One line on a multi-seed run's seeds: 'Mixed result: ...' when some routed with 0 opens and others did not (the
    job exits 1 but has usable seeds; the monitor then shows it as mixed, not failed), 'All N seeds routed with 0 opens'
    or 'No seed routed with 0 opens: ...'."""
    cases = report.get('cases') or []
    if len(cases) < 2:
        return None

    def ok(case):
        return case.get('opens') == 0 and not case.get('error')

    def what(case):
        failed = case.get('error') or case.get('opens') is None
        return 's%s %s' % (case.get('seed'), 'failed' if failed else '%s opens' % case.get('opens'))

    good = [case for case in cases if ok(case)]
    if len(good) == len(cases):
        return 'All %d seeds routed with 0 opens' % len(cases)
    if not good:
        return 'No seed routed with 0 opens: ' + ', '.join(what(case) for case in cases)
    return 'Mixed result: %d of %d seeds routed with 0 opens (%s); %s' % (
        len(good),
        len(cases),
        ', '.join('s%s' % case.get('seed') for case in good),
        ', '.join(what(case) for case in cases if not ok(case)),
    )


def output_argument(args: Sequence[str]) -> str | None:
    """The value of the last --output (or --output=) argument, or None."""
    output = None
    for i, arg in enumerate(args):
        if arg == '--output' and i + 1 < len(args):
            output = args[i + 1]
        elif arg.startswith('--output='):
            output = arg.split('=', 1)[1]
    return output


def report_lines(report: Mapping[str, Any], status: Mapping[str, Any]) -> list[str]:
    """Summary lines a job's report.json offers: its own summary, per-case results, failures, release flags."""
    outcome = run_outcome(report)
    lines = [outcome] if outcome else []
    if report.get('summary_lines'):
        lines.extend(str(x) for x in report['summary_lines'][:40])
    elif report.get('kind') == 'last-mile-brute-force':
        lines.append(
            '%s seed %s: opens %s → %s'
            % (report.get('board'), report.get('seed'), report.get('start_opens'), report.get('final_opens'))
        )
    if 'cases' in report:
        lines.extend(case_lines(report['cases'], named=bool(report.get('summary_lines'))))
    if report.get('wall_s') is not None and status.get('elapsed_s') is None:
        lines.append('Run wall time: ' + duration(report['wall_s']))
    if report.get('failures'):
        lines.append('Reported failures: %d' % len(report['failures']))
    if report.get('source_unchanged') is False:
        lines.append('Source changed during run; comparison is not frozen.')
    for key in ('manufacturing_ready', 'manufacturing_release', 'production_ready'):
        if report.get(key) is False:
            lines.append(key.replace('_', ' ').capitalize() + ': no')
    return lines


def case_lines(cases: Sequence[Mapping[str, Any]], named: bool = False) -> list[str]:
    """Per-case lines: errors and opens per seed (left out when named: the report's summary lines give them), then
    each case's rejected stages."""
    lines, boards = [], {}
    for case in cases:
        retained = case.get('retained') or {}
        check = retained.get('check') or {}
        opens = check.get('missing_connection_records', case.get('opens'))
        boards.setdefault(case.get('board', '?'), []).append((case.get('seed'), opens))
        if case.get('error') and not named:
            lines.append('%s seed %s FAILED: %s' % (case.get('board'), case.get('seed'), case['error']))
    if len(cases) > 1 and not named:
        for board, rows in sorted(boards.items()):
            values = ', '.join(
                's%s=%s' % (seed, value if value is not None else 'not reported') for seed, value in rows
            )
            lines.append('%s opens: %s' % (board, values))
    for case in cases:
        rejected = [row for row in case.get('iterations', []) if row.get('accepted') is False]
        if rejected:
            last = rejected[-1]
            lines.append(
                '%s s%s: %d rejected stage(s); last %s: %s; retained %s'
                % (
                    case.get('board'),
                    case.get('seed'),
                    len(rejected),
                    last.get('stage'),
                    ', '.join(last.get('selection_reasons', [])) or str(last.get('error', 'unknown reason')),
                    (case.get('retained') or {}).get('stage', 'none'),
                )
            )
    return lines


def log_lines(job: Mapping[str, Any], status: Mapping[str, Any], directory: Path) -> list[str]:
    """Without a fresh report: the last log line, and the test count of a unittest job."""
    if job.get('target') == 'build' and status.get('returncode') == 0:
        return ['Native build succeeded.']
    lines = []
    tail = last_line(directory / 'output.log')
    if tail:
        lines.append('Last output: ' + tail)
    if job.get('target') == 'unittest':
        with (directory / 'output.log').open('rb') as stream:
            stream.seek(max(0, (directory / 'output.log').stat().st_size - 8192))
            ending = stream.read().decode(errors='replace')
        match = re.search(r'Ran (\d+) tests? in ([\d.]+)s', ending)
        if match:
            lines.insert(
                0,
                '%s tests in %ss; %s' % (match[1], match[2], 'passed' if status.get('returncode') == 0 else 'FAILED'),
            )
    return lines


# ---- Part 7: the SSH transport --------------------------------------------------------------------------------
# With `--remote user@host`, submit mirrors the project to
# a fresh directory under the host’s mirror root with rsync, then every command runs on the remote through ssh against the
# remote's own queue. This part only builds ssh/rsync command lines.


class Remote:
    """A worker on another computer, reached with ssh and rsync ($PCBDC_BRIDGE_SSH, $PCBDC_BRIDGE_RSYNC)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.host = settings.remote
        if not re.fullmatch(r'(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*', self.host):
            raise ValueError('Use a trusted SSH host alias or user@host')
        self.snapshot = 'job-' + secrets.token_hex(16)
        self.ssh = shlex.split(os.environ.get('PCBDC_BRIDGE_SSH') or 'ssh')
        self.rsync = shlex.split(os.environ.get('PCBDC_BRIDGE_RSYNC') or 'rsync')
        self.project = settings.project  # absolute, symbolic links kept, as the user named it

    def run(self, options: argparse.Namespace) -> int:
        if options.command == 'submit':
            return self.submit(options)
        if options.command == 'fetch':
            return self.fetch(options)
        return self.call(forward(options), tty=options.command == 'watch')

    def remote_project(self) -> str:
        # ssh and rsync both start in the remote home directory, so `~/x` is written as the relative `x`.
        base = self.settings.remote_dir
        base = base.removeprefix('~/')
        if (
            not re.fullmatch(r'/?[a-zA-Z0-9_.][a-zA-Z0-9_./-]*', base)
            or '..' in Path(base).parts
            or not base.strip('./')
        ):
            raise ValueError('Use a dedicated remote directory without spaces or parent references')
        return base.rstrip('/') + '/' + self.snapshot

    def shell(self, argv: Sequence[str]) -> str:
        """The remote shell command for `bridge ARGV`, run against the remote's own queue."""
        project = ['--project', self.remote_project()] if self.project and argv[0] == 'submit' else []
        words = [argv[0], '--local', *project, *argv[1:]]
        command = shlex.split(self.settings.remote_command)
        if not command:
            raise ValueError('Missing remote executable')
        return shlex.join([*command, 'bridge', *map(str, words)])

    def call(self, argv: Sequence[str], *, tty: bool = False) -> int:
        return subprocess.run([*self.ssh, *(['-t'] if tty else []), self.host, self.shell(argv)]).returncode

    def mirror(self) -> None:
        """Reserve a fresh private snapshot, so simultaneous jobs never replace each other's inputs."""
        target = self.remote_project()
        parent = target.rsplit('/', 1)[0]
        create = f'umask 077 && mkdir -p {shlex.quote(parent)} && mkdir {shlex.quote(target)}'
        check(subprocess.run([*self.ssh, self.host, create]), 'ssh ' + self.host)
        patterns = [*EXCLUDE, *self.settings.exclude]
        if any(not isinstance(pattern, str) or not pattern or pattern == '!' for pattern in patterns):
            raise ValueError('Invalid rsync exclusion')
        excludes = [arg for pattern in patterns for arg in ('--exclude', pattern)]
        source, destination = str(self.project) + '/', '%s:%s/' % (self.host, target)
        check(subprocess.run([*self.rsync, '-a', '--safe-links', *excludes, source, destination]), 'rsync')

    def submit(self, options: argparse.Namespace) -> int:
        if not self.project:
            raise SystemExit('SSH submission needs a project')
        if self.project.resolve() == Path(self.project.anchor):
            raise SystemExit('Refusing to copy a filesystem root')
        self.mirror()
        local = str(self.project)
        # An argument may name the project through its links or through the resolved path; both are inside it.
        roots = [(local, '.'), (str(self.project.resolve()), '.')]

        def view(arg):  # a local absolute path inside the project becomes relative to it (the job's directory)
            if not isinstance(arg, str):
                return arg
            name, separator, value = arg.partition('=') if arg.startswith('--') else ('', '', arg)
            if value.startswith(('/', '~')):
                inside = translate(normal(value), roots)
                if inside is not None:
                    return name + separator + inside[2:] if inside != '.' else name + separator + '.'
            return arg

        options.target = view(options.target)
        options.args = [view(arg) for arg in options.args]
        options.result = view(options.result) if options.result else None
        return self.call(forward(options))

    def fetch(self, options: argparse.Namespace) -> int:
        """Copy a finished job's output directory (or the named paths, relative to the project) back."""
        if not self.project:
            raise SystemExit('fetch needs the local project (--project PATH) to copy into')
        shown_json = subprocess.run(
            [*self.ssh, self.host, self.shell(['show', options.job])], capture_output=True, text=True
        )
        check(shown_json, 'ssh ' + self.host)
        info = json.loads(shown_json.stdout)
        state = info['status'].get('state')
        if state in (*ACTIVE, 'detached'):
            raise SystemExit(
                'Job %s is still %s; wait for it first (pcbdc bridge wait %s)' % (options.job, state, options.job)
            )
        remote_root = info['job'].get('project')
        if (
            not isinstance(remote_root, str)
            or not re.fullmatch(r'/[a-zA-Z0-9_./-]+/job-[0-9a-f]{32}', remote_root)
            or '..' in Path(remote_root).parts
        ):
            raise SystemExit('Expected a bridge snapshot on the remote')
        paths = list(options.paths)
        if not paths:
            output = output_argument(info['job'].get('args', []))
            if not output:
                raise SystemExit('Job %s has no --output argument; name the paths to fetch' % options.job)
            paths = [output]
        relatives = []
        for path in paths:
            relative = translate(normal(path), [(remote_root, '.')]) if path.startswith('/') else './' + path
            if relative is None or '..' in Path(relative).parts or not Path(relative).parts:
                raise SystemExit("Fetch paths must lie inside the job's project: " + path)
            if not re.fullmatch(r'[a-zA-Z0-9_./-]+', relative) or any(
                p in ('.git', '.ssh', '.bridge') for p in Path(relative).parts
            ):
                raise SystemExit('Unsafe fetch path: ' + path)
            dest = self.project / relative
            if not dest.resolve().is_relative_to(self.project.resolve()) or dest.is_symlink():
                raise SystemExit('Fetch destination must stay inside the project')
            relatives.append(relative.rstrip('/'))
        # Each path is copied into its parent directory, without --relative: some rsync versions (macOS) do not
        # honour its /./ marker.
        for relative in relatives:
            destination = (self.project / relative).parent
            destination.mkdir(parents=True, exist_ok=True)
            source = '%s:%s/%s' % (self.host, remote_root, relative.removeprefix('./'))
            check(subprocess.run([*self.rsync, '-a', '--safe-links', source, str(destination) + '/']), 'rsync')
        for relative in relatives:
            print('fetched ' + str(self.project / relative))
        return 0


def check(result: subprocess.CompletedProcess, what: str) -> None:
    if result.returncode:
        raise SystemExit('%s failed with exit code %d' % (what, result.returncode))


def forward(options: argparse.Namespace) -> list:
    """The bridge command line that repeats `options` on the remote (without the transport options)."""
    name = options.command
    if name == 'status':
        return ['status', '--limit', options.limit]
    if name == 'watch':
        return ['watch', '--limit', options.limit, '--interval', options.interval]
    if name == 'log':
        return ['log', options.job, *(['--follow'] if options.follow else [])]
    if name in ('show', 'wait', 'cancel'):
        return [name, options.job]
    if name == 'restart':
        return ['restart']
    if name == 'prune':
        return ['prune', '--days', options.days, '--keep', options.keep, *(['--dry-run'] if options.dry_run else [])]
    words = ['submit']
    for flag in ('wait', 'exclusive', 'coordinator', 'no_build'):
        if getattr(options, flag):
            words.append('--' + flag.replace('_', '-'))
    for flag in ('parent', 'result', 'label', 'not_before'):
        if getattr(options, flag):
            words += ['--' + flag.replace('_', '-'), getattr(options, flag)]
    if options.priority:
        words += ['--priority', options.priority]
    for dependency in options.after or []:
        words += ['--after', dependency]
    return [*words, '--', options.target, *options.args]


# ---- Part 8: command line -------------------------------------------------------------------------------------
ARGV = []  # this command line, for the worker's reload


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog='pcbdc bridge',
        description=__doc__.split('\n\n')[0],
        epilog='\n'.join('  %-8s %s' % item for item in COMMANDS.items()),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--dir', help='queue directory (default: $PCBDC_BRIDGE_DIR or private per-user queue)')
    common.add_argument('--shared', action='store_true', help='allow trusted shared directory permissions with --dir')
    common.add_argument('--project', help='the project (default: $PCBDC_PROJECT or pcbdc.toml above here)')
    common.add_argument('--remote', metavar='USER@HOST', help='explicitly enable SSH for this command')
    common.add_argument('--local', action='store_true', help='use the queue on this machine, ignore any remote')
    sub = top.add_subparsers(dest='command', required=True)

    def add(name, func):
        p = sub.add_parser(name, help=COMMANDS[name], parents=[common])
        p.set_defaults(func=func)
        return p

    for name in ('keygen', 'key-id'):
        key_command = sub.add_parser(name, help=COMMANDS[name])
        key_command.add_argument('path', type=Path)
    p = add('serve', lambda o: Worker(o).serve())
    p.add_argument(
        '--allow-project',
        action='append',
        default=[],
        metavar='DIR',
        help='approved project (repeatable; default: current project)',
    )
    p.add_argument('--allow-mirrors', metavar='DIR', help='dedicated parent of SSH snapshots')
    p.add_argument(
        '--require-key',
        action='append',
        default=[],
        metavar='PUBLIC_KEY',
        help='require job signatures from one of these keys',
    )
    p.add_argument(
        '--pass-env',
        action='append',
        default=[],
        metavar='NAME',
        help='also pass this worker environment variable to jobs',
    )
    p.add_argument('--timeout', type=int, default=0, help='wall seconds per job including rebuild (default: unlimited)')
    p.add_argument('--cpu-seconds', type=int, default=0, help='CPU seconds per process')
    p.add_argument('--memory-mb', type=int, default=0, help='address space per process in MiB (Linux)')
    p.add_argument('--file-mb', type=int, default=0, help='maximum size per file in MiB')
    p.add_argument('--slots', type=int, default=1, help='concurrent jobs; keep 1 for timing measurements')
    p.add_argument('--poll', type=float, default=2)
    p.add_argument('--coordinators', type=int, default=8, help='maximum coordinator processes (take no slot)')
    p.add_argument('--min-free-gb', type=float, default=5, help='pause starting jobs below this free disk space')
    p.add_argument(
        '--prune-days', type=float, default=14, help='hourly, remove jobs finished this long ago (0: never; default 14)'
    )
    p.add_argument('--keep-jobs', type=int, default=50, help='pruning keeps the newest N finished jobs (default 50)')
    p.add_argument('--no-notify', dest='notify', action='store_false', help='no desktop notification per job')
    p.add_argument('--once', action='store_true', help='exit when the queue is empty')
    p.add_argument('--map', action='append', metavar='CLIENT=WORKER', help='a client path and its view here')
    p = add('submit', submit)
    p.add_argument(
        '--exclude', action='append', default=[], metavar='PATTERN', help='extra rsync exclusion (repeatable)'
    )
    p.add_argument('--sign-key', metavar='PRIVATE_KEY', help='sign the job for a --require-key worker')
    p.add_argument('--wait', action='store_true', help='stream the log until the job ends')
    p.add_argument('--exclusive', action='store_true', help='run alone (timing measurements)')
    p.add_argument('--coordinator', action='store_true', help='lightweight parent; its children take the slots')
    p.add_argument('--parent', help='active coordinator job ID; cancellation propagates through this tree')
    p.add_argument('--result', help='explicit JSON result file for this job; relative to its project')
    p.add_argument('--label')
    p.add_argument('--priority', type=int, default=0)
    p.add_argument('--after', action='append', metavar='JOB_ID')
    p.add_argument('--not-before', metavar='TIME')
    p.add_argument('--no-build', action='store_true', help='do not rebuild stale native sources first')
    p.add_argument('target', help=TARGETS_HELP)
    p.add_argument('args', nargs=argparse.REMAINDER)
    p = add('status', status)
    p.add_argument('--limit', type=int, default=15)
    p = add('watch', watch)
    p.add_argument('--limit', type=int, default=10)
    p.add_argument('--interval', type=float, default=1, help='refresh seconds (default: 1)')
    for name, func in (('show', show), ('wait', wait), ('cancel', cancel)):
        add(name, func).add_argument('job')
    p = add('log', log)
    p.add_argument('job')
    p.add_argument('--follow', action='store_true')
    add('restart', restart)
    p = add('prune', prune)
    p.add_argument('--days', type=float, default=14, help='remove jobs finished more than this long ago (default 14)')
    p.add_argument('--keep', type=int, default=50, help='always keep the newest N finished jobs (default 50)')
    p.add_argument('--dry-run', action='store_true', help='list the jobs, remove nothing')
    p = add('fetch', fetch)
    p.add_argument('job')
    p.add_argument('paths', nargs='*', help="paths relative to the project (default: the job's --output)")
    return top


def main(argv: Sequence[str] | None = None) -> int:
    global SETTINGS, ARGV
    ARGV = list(sys.argv[1:] if argv is None else argv)
    top = parser()
    options, rest = top.parse_known_args(ARGV)
    # Before Python 3.12.7 argparse fills `fetch JOB --project P PATH` paths with nothing at JOB and then
    # rejects PATH; take such trailing paths here. Anything else left over is the usual error.
    if rest and options.command == 'fetch' and not any(arg.startswith('-') for arg in rest):
        options.paths += rest
    elif rest:
        top.error('unrecognized arguments: %s' % ' '.join(rest))
    if options.command in ('keygen', 'key-id'):
        try:
            if options.command == 'keygen':
                policy.generate(options.path.expanduser())
            else:
                print(policy.fingerprint(policy.public_key(options.path)))
        except (OSError, ValueError, TypeError) as error:
            top.error(str(error))
        return 0
    if options.remote and (options.local or options.shared or options.dir):
        top.error('--remote cannot be combined with --local, --shared or --dir')
    if options.command == 'serve':
        if options.remote:
            top.error('serve runs locally')
        if min(options.timeout, options.cpu_seconds, options.memory_mb, options.file_mb) < 0:
            top.error('resource limits cannot be negative')
        if options.memory_mb and not sys.platform.startswith('linux'):
            top.error('--memory-mb requires Linux address space limits')
    if options.command == 'serve' and (options.slots < 1 or options.coordinators < 1):
        top.error('slots and coordinator limits must be positive')
    if options.command == 'serve' and (options.prune_days < 0 or options.keep_jobs < 0):
        top.error('--prune-days and --keep-jobs cannot be negative')
    if options.command == 'submit' and options.args[:1] == ['--']:
        options.args = options.args[1:]
    for identifier in (
        getattr(options, 'job', None),
        getattr(options, 'parent', None),
        *(getattr(options, 'after', None) or []),
    ):
        if identifier is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', identifier):
            top.error('Invalid job identifier')
    SETTINGS = settings(options)
    try:
        if SETTINGS.remote:
            if options.command == 'submit' and (options.sign_key or os.environ.get('PCBDC_BRIDGE_SIGN_KEY')):
                top.error('Use local signatures on a shared queue or SSH authentication for remote submits')
            return Remote(SETTINGS).run(options)
        if options.command == 'submit' and not SETTINGS.project and not options.parent:
            top.error('Submit from an approved project or use --project DIR')
        if os.environ.get('BRIDGE_JOB') and os.environ.get('PCBDC_BRIDGE_SHARED') == '1':
            options.shared = True
        if options.shared and not (options.dir or os.environ.get('PCBDC_BRIDGE_DIR')):
            top.error('--shared requires --dir or PCBDC_BRIDGE_DIR')
        use_queue(SETTINGS.dir)
        for path in (BRIDGE, QUEUE, JOBS):
            if path.exists() or options.command in ('submit', 'serve', 'restart'):
                policy.directory(path, options.shared)
        return options.func(options) or 0
    except (OSError, ValueError, TypeError) as error:
        top.error(str(error))


use_queue(absolute(os.environ['PCBDC_BRIDGE_DIR']) if os.environ.get('PCBDC_BRIDGE_DIR') else default_dir())
SETTINGS = Settings(dir=BRIDGE)
