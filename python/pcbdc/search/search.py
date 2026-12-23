# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The search controller: run many board attempts within fixed budgets and keep the best checked results.

A project supplies two callbacks. `propose(beam, best, attempted, rng, index)` returns the next `Action` to
try, or None when it has no more ideas. `command(request_path)` returns the argv of the project's evaluator:
a script that reads the request, places, routes and checks one board, and writes `result.json`. `Search`
calls them in a loop and owns everything around the attempts: the budgets (`Limits`), which results are
kept, which directories are deleted, and the record of what was tried.

    search = Search('runs/demo', Limits(seconds=1800, evaluations=8))
    report = search.run(propose, command)
    print(report['status'], report['best']['opens'] if report['best'] else None)

Words used throughout the subpackage:

- action: one proposed attempt. A "fresh" action starts from the board sources and has no parent; other kinds
  continue from a parent state that an earlier attempt produced.
- trial: one evaluated action. It owns the directory `trials/NNNN` under the search output.
- checked state: a trial result that an independent review (the KiCad check, not the router's own count)
  confirmed. Only checked states are ever kept or compared.
- score: `[unmet hard requirements, partition gap, opens]`, compared left to right, lower is better. The
  partition gap is the number of extra pieces that nets are still split into; opens are the missing
  connections the check reports.
- beam: the few best checked states kept on disk as possible parents. best (the incumbent): the single best
  state seen so far, which is never deleted.
- ledger: one compact row per trial, kept in `report.json` after the trial directory is gone.

The search never copies copper from one trial into another and keeps no result cache between runs.

Parts
  1. Limits and Action: what a caller configures and proposes
  2. Search: the controller, one trial at a time or in batches
  3. Scoring and selection: checked_metrics, choose_beam
  4. Running one evaluator command within bounds: run_bounded, signal_group, tree_bytes
"""

from __future__ import annotations

import itertools
import json
import math
import os
import random
import shutil
import signal
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

from pcbdc.project import digest
from pcbdc.stages import save

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.search.workers import EvaluatorPool

# propose(beam, best, attempted, rng, index): the next Action to try, or None when there are no more.
Propose: TypeAlias = Callable[[list['Report'], 'Report | None', set[str], random.Random, int], 'Action | None']
Command: TypeAlias = Callable[[Path], Sequence[str]]  # command(request_path): the argv of the evaluator

# ---- Part 1: Limits and Action ----


@dataclass(frozen=True)
class Limits:
    """Budgets of one search. `seconds` and `evaluations` may be None for no total cap; the others always apply.

    seconds: total wall time. evaluations: number of trials. beam: checked states kept as possible parents.
    disk_bytes: size of the search output at which it stops. action_seconds: wall time of a single trial.
    """

    seconds: float | None = 5400
    evaluations: int | None = 24
    beam: int = 4
    disk_bytes: int = 512 * 1024**2
    action_seconds: float = 900

    def __post_init__(self) -> None:
        if (
            not math.isfinite(self.action_seconds)
            or self.action_seconds <= 0
            or (self.seconds is not None and (not math.isfinite(self.seconds) or self.seconds <= 0))
        ):
            raise ValueError('Time limits must be finite and positive')
        if (
            self.evaluations is not None and (type(self.evaluations) is not int or not 1 <= self.evaluations <= 10000)
        ) or not 1 <= self.beam <= 32:
            raise ValueError('Expected 1..10000 evaluations and 1..32 beam slots')
        if self.disk_bytes < 1024:
            raise ValueError('Disk budget must be at least 1024 bytes')


@dataclass(frozen=True)
class Action:
    """One proposed attempt: a kind (such as 'fresh'), its parameters, and the parent state it continues from."""

    kind: str
    parameters: dict
    parent: dict | None = None

    @property
    def key(self) -> str:
        """Identity used to refuse a repeated proposal."""
        # Paths are not state identities. The parent identity includes the
        # physical state, design, evaluator and explicit continuation context.
        return digest(
            dict(kind=self.kind, parameters=self.parameters, parent=self.parent['identity'] if self.parent else None)
        )


# ---- Part 2: Search ----


class Search:
    """Runs proposals through an evaluator inside one output directory that it creates and owns.

    The evaluator writes `result.json` holding an optional checked `state` plus `diagnostics` and `metrics`.
    A state names its own `directory`, the files `catalog`, `checkpoint` and `board` inside it, an exact
    `identity`, a `diversity` signature (states with the same signature are near-duplicates), and the fields
    of `checked_metrics`. Every state must be complete within its trial directory and the shared inputs; it
    must never depend on another trial directory, because those are deleted. `validate_state` enforces this.

    With `workers=1` trials run one at a time through `executor` (default `run_bounded`). With a
    `batch_executor` (see `pcbdc.search.workers.EvaluatorPool`) up to `workers` trials run at once and their
    results are consumed in proposal order, so worker timing never changes what is kept.

    `stop_on_complete` ends the search at the first fully routed checked state. `on_result(entry, state)` is
    called after every trial; optimizers use it to learn. `preserve_incumbent_requirements` rejects a state
    that fails a hard requirement the incumbent passes.
    """

    def __init__(
        self,
        output: Path | str,
        limits: Limits = Limits(),
        *,
        seed: int = 0,
        context: Report | None = None,
        executor: Callable[..., Report] | None = None,
        stop_on_complete: bool = True,
        on_result: Callable[[Report, Report | None], None] | None = None,
        preserve_incumbent_requirements: bool = True,
        workers: int = 1,
        batch_executor: EvaluatorPool | None = None,
    ) -> None:
        if type(workers) is not int or not 1 <= workers <= 32:
            raise ValueError('Expected 1..32 evaluator workers')
        if workers > 1 and batch_executor is None:
            raise ValueError('Parallel search requires a batch executor')
        self.workers = workers
        self.batch_executor = batch_executor
        self.inflight = {}
        self.stop_on_complete = stop_on_complete
        self.on_result = on_result
        self.preserve_incumbent_requirements = preserve_incumbent_requirements
        self.executor = executor or run_bounded
        self.output = Path(output).resolve()
        self.output.mkdir(parents=True, exist_ok=False)
        self.trials = self.output / 'trials'
        self.trials.mkdir()
        self.limits = limits
        self.rng = random.Random(seed)
        self.started = time.monotonic()
        self.deadline = self.started + limits.seconds if limits.seconds is not None else math.inf
        self.beam = []
        self.best = None
        self.attempted = set()
        self.ledger = []
        self.peak = 0
        self.context = context or {}
        self.seed = seed
        self.reason = 'running'
        self.active = None

    def run(self, propose: Propose, command: Command, *, env: Mapping[str, str] | None = None) -> dict:
        """Run trials until a budget, the routing goal or the end of proposals stops the search; return the report."""
        if self.batch_executor is not None:
            return self.run_batches(propose, command, env=env)
        self.snapshot()
        try:
            for index in itertools.count():
                if self.limits.evaluations is not None and index >= self.limits.evaluations:
                    self.reason = 'evaluation-budget'
                    break
                if time.monotonic() >= self.deadline:
                    self.reason = 'time-budget'
                    break
                if tree_bytes(self.output) >= self.limits.disk_bytes:
                    self.reason = 'disk-budget'
                    break
                action = self.next_action(propose, index)
                if action is None:
                    self.reason = 'actions-exhausted'
                    break
                directory, request = self.start_action(action, index)
                print(
                    f'Search {index + 1}/{self.limits.evaluations or "unlimited"}: {action.kind}; '
                    f'best opens={self.best["opens"] if self.best else "none"}',
                    flush=True,
                )
                outcome = self.execute(command(request), directory, env=env)
                entry, state = self.consume(action, index, directory, outcome)
                print(
                    f'Search result: {entry.get("rejection", "checked")}; '
                    f'best opens={self.best["opens"] if self.best else "none"}; '
                    f'live states={len(self.beam)}',
                    flush=True,
                )
                if self.stop_on_complete and self.best and self.best['complete']:
                    self.reason = 'routing-goal'
                    break
                if outcome['reason'] == 'disk-budget':
                    self.reason = 'disk-budget'
                    break
        except BaseException:
            self.reason = 'interrupted-or-error'
            raise
        finally:
            self.prune()
            self.snapshot()
        return self.snapshot()

    def run_batches(self, propose: Propose, command: Command, *, env: Mapping[str, str] | None = None) -> dict:
        """Like `run`, but propose up to `workers` trials, evaluate them together, then consume them in order."""
        dispatched = 0
        self.snapshot()
        try:
            while True:
                if time.monotonic() >= self.deadline:
                    self.reason = 'time-budget'
                    break
                if tree_bytes(self.output) >= self.limits.disk_bytes:
                    self.reason = 'disk-budget'
                    break
                batch = self.propose_batch(propose, command, dispatched)
                dispatched += len(batch)
                if not batch:
                    self.reason = (
                        'evaluation-budget'
                        if self.limits.evaluations is not None and dispatched >= self.limits.evaluations
                        else 'actions-exhausted'
                    )
                    break
                self.snapshot()
                print(f'Search batch: {len(batch)} evaluations, total dispatched {dispatched}', flush=True)
                outcomes = self.batch_executor(
                    [item[3] for item in batch], deadline=self.deadline, disk_bytes=self.limits.disk_bytes, env=env
                )
                if len(outcomes) != len(batch):
                    raise ValueError('Batch executor returned the wrong number of outcomes')
                # One controller updates the model in proposal order. Completion
                # timing cannot race selection or eviction of unconsumed results.
                for (number, action, directory, _), outcome in zip(batch, outcomes):
                    self.peak = max(self.peak, outcome['peak_bytes'])
                    self.consume(action, number, directory, outcome)
                    self.inflight.pop(number)
                self.prune()
                self.snapshot()
                stop = self.batch_stop(outcomes)
                if stop:
                    self.reason = stop
                    break
        except BaseException:
            self.reason = 'interrupted-or-error'
            raise
        finally:
            self.batch_executor.close()
            self.prune()
            self.snapshot()
        return self.snapshot()

    def snapshot(self) -> dict:
        """Write the current state of the search to `report.json` and return it."""
        report = dict(
            kind='bounded-checked-board-search',
            version=1,
            status='checked-routing-complete'
            if self.best and self.best['complete']
            else 'checked-partial'
            if self.best
            else 'no-checked-candidate',
            stop_reason=self.reason,
            stop_on_complete=self.stop_on_complete,
            limits=asdict(self.limits),
            controller_seed=self.seed,
            context=self.context,
            workers=self.workers,
            active_trials=list(self.inflight.values()),
            wall_s=time.monotonic() - self.started,
            peak_bytes=self.peak,
            retained_bytes=tree_bytes(self.output),
            evaluations=len(self.ledger),
            successes=sum(bool(x.get('success')) for x in self.ledger),
            search_state='running' if self.reason == 'running' else 'stopped',
            best=self.best,
            beam=self.beam,
            active=self.active,
            ledger=self.ledger,
            scope='Routing search only; unsupported requirements remain explicit. '
            'No manufacturing acceptance or universal completion guarantee.',
        )
        save(self.output / 'report.json', report)
        return report

    # -- the steps of a trial: propose, start, execute, consume, prune --

    def next_action(self, propose: Propose, index: int) -> Action | None:
        """Ask for the next proposal and refuse one that was already evaluated; None when there are no more."""
        action = propose(self.beam, self.best, self.attempted, self.rng, index)
        if action is None:
            return None
        if action.key in self.attempted:
            raise ValueError('Proposal provider repeated an evaluated action')
        self.attempted.add(action.key)
        return action

    def write_request(
        self, action: Action, index: int, *, shared_output: Path | str | None = None
    ) -> tuple[Path, Path]:
        """Create trial directory number `index + 1` holding the `request.json` that its evaluator reads."""
        directory = self.trials / f'{index + 1:04d}'
        directory.mkdir()
        request = dict(
            action=asdict(action),
            context=self.context,
            directory=str(directory),
            output=str(shared_output or self.output),
        )
        save(directory / 'request.json', request)
        return directory, directory / 'request.json'

    def start_action(self, action: Action, index: int, *, shared_output: Path | str | None = None) -> tuple[Path, Path]:
        """Create the trial directory and request, and record the trial as active in the report."""
        directory, request = self.write_request(action, index, shared_output=shared_output)
        self.active = dict(directory=str(directory), action_key=action.key, kind=action.kind)
        self.snapshot()
        return directory, request

    def propose_batch(self, propose: Propose, command: Command, first: int) -> list[tuple[int, Action, Path, Report]]:
        """Collect up to `workers` new trials as `(index, action, directory, task)` and protect their directories."""
        batch = []
        for _ in range(self.workers):
            index = first + len(batch)
            if self.limits.evaluations is not None and index >= self.limits.evaluations:
                break
            action = self.next_action(propose, index)
            if action is None:
                break
            directory, request = self.write_request(action, index)
            self.inflight[index] = dict(
                directory=str(directory),
                action_key=action.key,
                kind=action.kind,
                parent_directory=action.parent['directory'] if action.parent else None,
            )
            task = dict(directory=str(directory), command=command(request), seconds=self.limits.action_seconds)
            batch.append((index, action, directory, task))
        return batch

    def batch_stop(self, outcomes: Sequence[Mapping[str, Any]]) -> str | None:
        """Reason to stop after a consumed batch, or None to continue."""
        stopped = getattr(self.batch_executor, 'last_stop_reason', None)
        if stopped in ('memory-budget', 'disk-budget', 'time-budget', 'worker-start-failed'):
            return stopped
        if self.stop_on_complete and self.best and self.best['complete']:
            return 'routing-goal'
        return next((o['reason'] for o in outcomes if o['reason'] in ('disk-budget', 'memory-budget')), None)

    def execute(self, command: Sequence[str], directory: Path, *, env: Mapping[str, str] | None = None) -> dict:
        """Run one evaluator command under the trial time limit and the remaining total time."""
        result = self.executor(
            command,
            directory=directory,
            root=self.output,
            deadline=min(self.deadline, time.monotonic() + self.limits.action_seconds),
            disk_bytes=self.limits.disk_bytes,
            env=env,
            echo=True,
        )
        self.peak = max(self.peak, result['peak_bytes'])
        return result

    def consume(
        self, action: Action, index: int, directory: Path, outcome: Mapping[str, Any]
    ) -> tuple[Report, Report | None]:
        """Read one finished trial, keep or reject its state, add its ledger row and delete what is no longer needed.

        `outcome` is what the executor returned: `reason` (None, or why the trial was stopped), `returncode`,
        `wall_s`, `peak_bytes`. Returns `(ledger entry, state or None)`.
        """
        self.active = None
        entry = dict(
            index=index + 1,
            key=action.key,
            kind=action.kind,
            parameters=action.parameters,
            parent=action.parent['identity'] if action.parent else None,
            **outcome,
        )
        if outcome['reason'] == 'time-budget' and time.monotonic() >= self.deadline:
            entry['global_time_exhausted'] = True
        state = None
        if outcome['reason'] is None and outcome['returncode'] == 0:
            state = self.read_state(directory, entry)
        if state:
            entry.update(
                identity=state['identity'],
                opens=state['opens'],
                partition_gap=state['partition_gap'],
                score=state['score'],
            )
            passed = set(self.best['hard_passes']) if self.best else set()
            if self.preserve_incumbent_requirements and not passed.issubset(state['hard_passes']):
                entry['rejection'] = 'incumbent-hard-requirement-regression'
            else:
                if self.best is None or state['score'] < self.best['score']:
                    self.best = state
                self.beam = choose_beam([*self.beam, state], self.limits.beam)
                entry['kept'] = state in self.beam or state is self.best
        else:
            entry['rejection'] = outcome['reason'] or 'no-eligible-checked-state'
        # Store a bounded diagnostic tail, never an unbounded worker log.
        with (directory / 'worker.log').open('rb') as stream:
            stream.seek(max(0, stream.seek(0, 2) - 4096))
            entry['log_tail'] = stream.read().decode(errors='replace')
        (directory / 'worker.log').unlink()
        self.ledger.append(entry)
        if self.on_result:
            self.on_result(entry, state)
        self.prune()
        self.snapshot()
        return entry, state

    def read_state(self, directory: Path, entry: Report) -> Report | None:
        """Copy `result.json` into the ledger entry; return its state if valid, else None with the error noted."""
        try:
            data = json.loads((directory / 'result.json').read_text())
            state = data.get('state')
            entry['diagnostics'] = data.get('diagnostics', [])
            entry['metrics'] = data.get('metrics', {})
            if state:
                self.validate_state(state, directory)
            return state
        except (ValueError, KeyError, TypeError, OSError) as error:
            entry['error'] = str(error)
            return None

    @staticmethod
    def validate_state(state: Mapping[str, Any], directory: Path) -> None:
        """Raise ValueError unless the state is eligible, consistent and stored entirely inside its own trial."""
        if state['directory'] != str(directory) or not state['eligible']:
            raise ValueError('Invalid or ineligible evaluator state')
        if not state['identity'] or not state['diversity']:
            raise ValueError('Missing exact/diversity state identity')
        if (
            not isinstance(state['score'], list)
            or len(state['score']) != 3
            or any(type(v) is not int or v < 0 for v in state['score'])
        ):
            raise ValueError('Invalid checked score')
        if state['score'][1:] != [state['partition_gap'], state['opens']]:
            raise ValueError('Checked score does not match connectivity metrics')
        if type(state['complete']) is not bool or (state['complete'] and any(state['score'])):
            raise ValueError('Incomplete state claimed routing completion')
        for key in ('catalog', 'checkpoint', 'board'):
            path = Path(state[key]).resolve()
            if not path.is_relative_to(directory) or not path.is_file():
                raise ValueError('State depends on a missing file or another trial: ' + key)
        if not isinstance(state['hard_passes'], list):
            raise ValueError('Missing hard requirement evidence')

    def prune(self) -> None:
        """Delete every trial directory that is not in the beam, the incumbent, active or awaiting consumption."""
        live = {s['directory'] for s in self.beam}
        if self.best:
            live.add(self.best['directory'])
        if self.active:
            # If supervision itself fails, do not delete potentially active
            # work. Its request and log remain available for diagnosis.
            live.add(self.active['directory'])
        for item in self.inflight.values():
            live.add(item['directory'])
            if item.get('parent_directory'):
                live.add(item['parent_directory'])
        for path in self.trials.iterdir():
            if str(path) not in live:
                # Only children created by this controller; never follow links.
                if path.is_symlink():
                    path.unlink()
                elif path.is_dir():
                    shutil.rmtree(path)


# ---- Part 3: scoring and selection ----


def checked_metrics(row: Mapping[str, Any], *, parent_passes: Collection[str] = ()) -> dict:
    """Eligibility and score of one reviewed board, for the evaluator to put into its state.

    `row` is a review result with its independent `check`. A hard requirement is one the board must meet;
    each has a status of pass, fail or unsupported (the tool cannot verify it). Routing completion may still
    fail while searching. Any other failed hard requirement makes the state ineligible, as does losing a
    requirement that the parent state passed. An unsupported one keeps the state eligible but counts in the
    score, so such a state can never be reported complete.
    """
    check = row.get('check', {})
    hard = {r['id']: r['status'] for r in check.get('requirements', []) if r['cls'] == 'hard'}
    bad = [k for k, v in hard.items() if k != 'routing-complete' and v == 'fail']
    passes = sorted(k for k, v in hard.items() if v == 'pass')
    eligible = bool(
        row.get('accepted')
        and row.get('physical', {}).get('ok')
        and row.get('agreement', {}).get('agree')
        and row.get('dangling_copper') == 0
        and check.get('rules_verified')
        and check.get('planes_verified')
        and 'connectivity' in check
        and not bad
        and set(parent_passes).issubset(passes)
    )
    counts = Counter(g['net'] for g in check.get('connectivity', {}).get('groups', []))
    gap = sum(n - 1 for n in counts.values())
    opens = check.get('missing_connection_records')
    if type(opens) is not int or opens < 0:
        eligible = False
    holds = [k for k, v in hard.items() if k != 'routing-complete' and v != 'pass']
    if gap == 0 and opens == 0 and hard.get('routing-complete', 'pass') != 'pass':
        holds.append('routing-complete')
    score = [len(holds), gap, opens]
    return dict(
        eligible=eligible,
        complete=eligible and not any(score),
        score=score,
        partition_gap=gap,
        opens=opens,
        hard_passes=passes,
        hard_failures=bad,
        hard_status=hard,
    )


def choose_beam(states: Iterable[Report], width: int) -> list:
    """Pick the states to keep: first the best of each diversity signature, then the best of the rest."""
    ordered = sorted(states, key=lambda s: (s['score'], s['identity']))
    unique, identities = [], set()
    for state in ordered:
        if state['identity'] not in identities:
            identities.add(state['identity'])
            unique.append(state)
    selected, signatures = [], set()
    for state in unique:
        if state['diversity'] not in signatures:
            selected.append(state)
            signatures.add(state['diversity'])
            if len(selected) == width:
                return selected
    for state in unique:
        if state not in selected:
            selected.append(state)
            if len(selected) == width:
                break
    return selected


# ---- Part 4: running one evaluator command within bounds ----


def run_bounded(
    command: Sequence[str],
    *,
    directory: Path | str,
    root: Path | str,
    deadline: float,
    disk_bytes: int,
    env: Mapping[str, str] | None = None,
    echo: bool = False,
) -> dict:
    """Run an evaluator command; stop its whole process group at the deadline or when `root` exceeds `disk_bytes`.

    Output goes to `directory/worker.log` (and its first 64 KiB to the terminal with `echo`). Disk use is
    sampled every 250 ms, so it is a stop threshold, not a filesystem quota. Even after an ordinary exit the
    group is signalled, because a checker process started by the evaluator may still be running.
    Returns `reason` (None, 'time-budget' or 'disk-budget'), `returncode`, `wall_s` and `peak_bytes`.
    """
    start = time.monotonic()
    reason = None
    peak = tree_bytes(root)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / 'worker.log'
    echoed = 0
    with log_path.open('wb') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        try:
            while True:
                if echo and echoed < 65536:
                    with log_path.open('rb') as reader:
                        reader.seek(echoed)
                        chunk = reader.read(65536 - echoed)
                    if chunk:
                        print(chunk.decode(errors='replace'), end='', flush=True)
                        echoed += len(chunk)
                peak = max(peak, tree_bytes(root))
                if peak > disk_bytes:
                    reason = 'disk-budget'
                    break
                if time.monotonic() >= deadline:
                    reason = 'time-budget'
                    break
                if process.poll() is not None:
                    break
                time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        finally:
            # Reap an already exited parent before signaling its group. Darwin
            # can report EPERM for an unreaped, otherwise empty process group.
            process.poll()
            signal_group(process, signal.SIGTERM)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            # A persistent KiCad child may outlive its evaluator parent.
            signal_group(process, signal.SIGKILL)
            process.wait()
    return dict(reason=reason, returncode=process.returncode, wall_s=time.monotonic() - start, peak_bytes=peak)


def signal_group(process: subprocess.Popen, sig: int) -> None:
    """Send a signal to the process group of an evaluator; a group that is already gone is not an error.

    An exited, empty group may report a permission error instead of "no such process". That is ignored only
    when the evaluator itself has exited; a permission failure while it still runs is raised.
    """
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        if process.poll() is None:
            raise


def tree_bytes(root: Path | str) -> int:
    """Total size of the files under `root`, counting hard-linked files once and not following links."""
    total = 0
    seen = set()
    for directory, _, files in os.walk(root, followlinks=False):
        for name in files:
            try:
                stat = (Path(directory) / name).lstat()
            except FileNotFoundError:  # evaluator may atomically publish/remove
                continue
            identity = (stat.st_dev, stat.st_ino)
            if identity not in seen:
                seen.add(identity)
                total += stat.st_size
    return total
