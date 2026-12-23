# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a running bridge job uses: nested progress reports and child jobs for coordinators.

A job started by the bridge worker can report its current step so that `status`, `watch` and `wait` show
where it is, and a job submitted with `--coordinator` can queue child jobs, wait for them and cancel them.
Outside the bridge, `report()` does nothing; `Children()` raises.

    from pcbdc.bridge import Children, report

    report('route', step=2, total=4, fraction=0.5)
    children = Children()
    ids = [children.spawn('tools/evaluate.py', ['--seed', str(seed)], label=f'Seed {seed}') for seed in (1, 4)]
    result = children.wait(ids)          # raises ChildFailed unless every child finished with exit code 0

The names a reader needs: `report`, `child_env`, `Children`, `ChildFailed`, `run_bridge_bounded`.

Parts:
1. progress reports: one JSON file per nesting depth in the job directory
2. child jobs: spawn, state, wait, cancel through the bridge command line
3. a search executor that runs one child job per evaluation
"""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

# Every state in which a job may still change. The bridge worker uses the same list.
ACTIVE = {'queued', 'claimed', 'waiting-build', 'building', 'running', 'waiting-children', 'detached'}


# ---- Part 1: progress reports ---------------------------------------------------------------------------------
# The worker sets BRIDGE_PROGRESS=<job directory>/progress and BRIDGE_PROGRESS_DEPTH=0. A job that launches a
# reporting child process passes child_env() so the child writes one level deeper. Each depth has its own file,
# <prefix>-<depth>.json = {name, step, total, fraction, expected_s, later_s, started, updated}; times are epoch
# seconds. Estimates are for display only and never steer the work.


def report(
    name: str,
    step: int | None = None,
    total: int | None = None,
    fraction: float | None = None,
    expected_s: float | None = None,
    later_s: float | None = None,
) -> None:
    """Current step `name` (step/total), completed fraction, expected step duration and expected duration of the
    steps after it, in seconds."""
    prefix = _prefix()
    if not prefix:
        return
    depth = _depth()
    path = '%s-%d.json' % (prefix, depth)
    now = time.time()
    state = _read(path)
    if state.get('name') != name or state.get('step') != step:
        state = dict(started=now)
        # A new step makes deeper (child) reports stale.
        for stale in glob.glob(prefix + '-*.json'):
            try:
                if int(stale.rsplit('-', 1)[1][:-5]) > depth:
                    os.unlink(stale)
            except (ValueError, OSError):
                pass
    state.update(
        name=name, step=step, total=total, fraction=fraction, expected_s=expected_s, later_s=later_s, updated=now
    )
    temporary = '%s.tmp%d' % (path, os.getpid())
    with open(temporary, 'w') as stream:
        json.dump(state, stream)
    os.replace(temporary, path)


def child_env(env: Mapping[str, str] | None = None) -> dict:
    """The environment for a child process whose reports belong one level below this job's."""
    env = dict(os.environ if env is None else env)
    if env.get('BRIDGE_PROGRESS'):
        env['BRIDGE_PROGRESS_DEPTH'] = str(_depth() + 1)
    return env


def levels(prefix: str) -> list:
    """All live reports under a job prefix, outermost first."""
    rows = []
    for path in glob.glob(prefix + '-*.json'):
        try:
            depth = int(path.rsplit('-', 1)[1][:-5])
        except ValueError:
            continue
        state = _read(path)
        if state:
            rows.append((depth, state))
    return [state for _, state in sorted(rows, key=lambda row: row[0])]


def remaining(state: Mapping[str, Any], now: float | None = None) -> tuple[float | None, float | None]:
    """(fraction, seconds left including later steps), or (None, None)."""
    now = now or time.time()
    elapsed = max(0.0, now - state.get('started', now))
    fraction = state.get('fraction')
    expected = state.get('expected_s')
    if fraction is None and expected:
        fraction = min(0.99, elapsed / expected)
    if fraction is None:
        return None, None
    fraction = max(0.0, min(1.0, fraction))
    if fraction > 0.02:
        left = elapsed / fraction - elapsed
    else:
        left = max(0.0, expected - elapsed) if expected else None
    if left is not None:
        left += state.get('later_s') or 0
    return fraction, left


def _prefix():
    return os.environ.get('BRIDGE_PROGRESS')


def _depth():
    try:
        return int(os.environ.get('BRIDGE_PROGRESS_DEPTH', '0'))
    except ValueError:
        return 0


def _read(path):
    try:
        with open(path) as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return {}


# ---- Part 2: child jobs ---------------------------------------------------------------------------------------
# A coordinator takes no compute slot. It may spawn any number of children and join them; one wait per
# coordinator may be active at a time. Children are submitted through the bridge command line, so the queue
# rules (slots, exclusive jobs, cancellation through the job tree) apply to them unchanged.


class ChildFailed(RuntimeError):
    """Raised by Children.wait when a child did not finish with exit code 0; `result` holds every state."""

    def __init__(self, result: Mapping[str, Any]) -> None:
        self.result = result
        super().__init__(
            'Child jobs failed: '
            + ', '.join(
                s['id'] + ':' + s['state']
                for s in result['jobs']
                if s['state'] != 'finished' or s.get('returncode') != 0
            )
        )


class Children:
    """The child jobs of the running coordinator job (submitted with `bridge submit --coordinator`)."""

    def __init__(self) -> None:
        self.parent = os.environ.get('BRIDGE_JOB')
        if not self.parent or os.environ.get('BRIDGE_COORDINATOR') != '1':
            raise RuntimeError('Child jobs require bridge submit --coordinator')
        if os.environ.get('PCBDC_BRIDGE_DIR'):
            self.root = Path(os.environ['PCBDC_BRIDGE_DIR'])
        else:
            from pcbdc.bridge.bridge import default_dir

            self.root = default_dir()
        self.directory = self.root / 'jobs' / self.parent

    def command(self, *args: str) -> str:
        """Run one bridge command against this queue; its standard output."""
        result = subprocess.run([sys.executable, '-m', 'pcbdc.bridge', *args], capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return result.stdout.strip()

    def spawn(
        self,
        target: str,
        args: Iterable[object] = (),
        *,
        label: str | None = None,
        project: Path | str | None = None,
        exclusive: bool = False,
        coordinator: bool = False,
        no_build: bool = False,
        result: Path | str | None = None,
    ) -> str:
        """Queue a child job of this coordinator; its job id. `target` is any bridge target."""
        command = ['submit', '--parent', self.parent]
        for flag, value in (('--label', label), ('--project', project), ('--result', result)):
            if value is not None:
                command += [flag, str(value)]
        if exclusive:
            command.append('--exclusive')
        if coordinator:
            command.append('--coordinator')
        if no_build:
            command.append('--no-build')
        command += [target, *map(str, args)]
        return self.command(*command).splitlines()[0]

    def state(self, job_id: str) -> dict:
        path = self.root / 'jobs' / job_id / 'status.json'
        if path.exists():
            return json.loads(path.read_text())
        if (self.root / 'queue' / (job_id + '.json')).exists():
            return dict(id=job_id, state='queued')
        if (self.root / 'jobs' / job_id).exists():
            return dict(id=job_id, state='claimed')
        raise RuntimeError('Unknown child job: ' + job_id)

    def cancel(self, job_ids: Iterable[str]) -> None:
        for job_id in job_ids:
            if self.state(job_id)['state'] in ACTIVE:
                self.command('cancel', job_id)

    def wait(
        self,
        job_ids: Sequence[str],
        *,
        timeout: float | None = None,
        check: bool = True,
        on_poll: Callable[[], str | None] | None = None,
        return_when: str = 'all',
    ) -> dict:
        """Join direct children; meanwhile the parent shows as Awaiting Children.

        on_poll may return a stop reason (e.g. a shared disk budget). On timeout or interruption the children
        are cancelled and their termination confirmed before returning. Cancelling the parent leaves the
        termination to the bridge worker. If supervision fails, artifacts are kept for diagnosis.
        """
        if return_when not in ('all', 'first'):
            raise ValueError('return_when must be all or first')
        ids = list(dict.fromkeys(job_ids))
        for child in ids:
            if not (self.directory / 'children' / child).is_file():
                raise ValueError("Can only wait for this coordinator's direct children")
        marker = self.directory / 'waiting.json'
        if marker.exists():
            raise RuntimeError('A coordinator may have only one active wait')
        started = time.monotonic()
        _atomic_write(marker, json.dumps(dict(children=ids, started=time.time())) + '\n')
        reason = None
        interrupted = None
        states = []
        try:
            try:
                while True:
                    states = [self.state(child) for child in ids]
                    if (self.directory / 'cancel').exists():
                        raise KeyboardInterrupt('Parent cancelled')
                    reason = on_poll() if on_poll else None
                    if timeout is not None and time.monotonic() - started >= timeout:
                        reason = reason or 'time-budget'
                    terminal = [s['state'] not in ACTIVE for s in states]
                    if reason or (all(terminal) if return_when == 'all' else any(terminal)):
                        break
                    time.sleep(0.25)
            except BaseException as error:
                interrupted = error
                reason = 'interrupted'
            if reason:
                self.cancel(ids)
                drain_until = time.monotonic() + 30
                # The worker terminates a cancelled parent before it advances the sibling children, so the
                # parent must not wait here for the worker's next scheduling pass: that would deadlock.
                while not (self.directory / 'cancel').exists():
                    states = [self.state(child) for child in ids]
                    if all(s['state'] not in ACTIVE for s in states):
                        break
                    if time.monotonic() >= drain_until:
                        raise RuntimeError('Child cancellation unconfirmed; retain active artifacts')
                    time.sleep(0.25)
        finally:
            marker.unlink(missing_ok=True)
        if interrupted:
            raise interrupted
        result = dict(jobs=states, reason=reason, wall_s=time.monotonic() - started)
        checked_states = states if return_when == 'all' else [s for s in states if s['state'] not in ACTIVE]
        if check and (reason or any(s['state'] != 'finished' or s.get('returncode') != 0 for s in checked_states)):
            raise ChildFailed(result)
        return result


def _atomic_write(path, text):
    temporary = path.with_name(path.name + '.tmp%d' % os.getpid())
    temporary.write_text(text)
    os.replace(temporary, path)


# ---- Part 3: one child job per search evaluation --------------------------------------------------------------


def run_bridge_bounded(
    command: Sequence[str],
    *,
    directory: Path | str,
    root: Path | str,
    deadline: float,
    disk_bytes: int,
    env: Mapping[str, str] | None = None,
    echo: bool = False,
) -> dict:
    """Search evaluator backend (`Search(executor=run_bridge_bounded)`): one ordinary child job per action.

    `command` is `[python, script, args...]` with the script inside the project (or inside pcbdc). The
    parent checks the total size of the run directory while waiting; time spent queued counts against the
    search's time budget.
    """
    from pcbdc.search import tree_bytes

    started = time.monotonic()
    project = Path((env or os.environ).get('PCBDC_PROJECT', '')).resolve()
    if len(command) < 2 or Path(command[0]).resolve() != Path(sys.executable).resolve():
        raise ValueError('Bridge evaluators must be Python scripts')
    script = Path(command[1]).resolve()
    # A script inside the project is named relative to it; the bridge accepts any other only inside pcbdc.
    target = str(script.relative_to(project)) if script.is_relative_to(project) else str(script)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    request = directory / 'request.json'
    label = (
        ('Trial ' + directory.name + ': ' + json.loads(request.read_text())['action']['kind'])
        if request.exists()
        else 'Prepare search'
    )
    children = Children()
    job = children.spawn(
        target,
        command[2:],
        label=label,
        project=project,
        result=directory / 'result.json' if request.exists() else None,
    )
    # The job id is also kept in the compact search ledger after the job directory is deleted.
    peak = tree_bytes(root)

    def monitor():
        nonlocal peak
        peak = max(peak, tree_bytes(root))
        if peak > disk_bytes:
            return 'disk-budget'
        if time.monotonic() >= deadline:
            return 'time-budget'
        return None

    result = children.wait([job], check=False, on_poll=monitor)
    state = result['jobs'][0]
    source = children.root / 'jobs' / job / 'output.log'
    # The ledger keeps a bounded tail; the full child log stays in the bridge history.
    with (directory / 'worker.log').open('wb') as log:
        if source.exists():
            with source.open('rb') as reader:
                reader.seek(max(0, source.stat().st_size - 4096))
                log.write(reader.read())
    return dict(
        reason=result['reason'],
        returncode=state.get('returncode', 1),
        wall_s=time.monotonic() - started,
        peak_bytes=max(peak, tree_bytes(root)),
        evaluation_s=state.get('elapsed_s', time.monotonic() - started),
        bridge_job=job,
        bridge_state=state['state'],
    )
