# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Worker processes that stay alive between trials, so several evaluations run at once without restarting.

Starting a fresh Python process for every trial reloads the board database each time. An `EvaluatorPool`
instead keeps `workers` processes running. Each one imports the project's evaluator script once and then
calls its `evaluate(request)` function for one trial after another. Pass the pool to `Search` as
`batch_executor`, or to `SeedSearch` as `pool`:

    pool = EvaluatorPool('runs/demo', project=project_root, script=project_root / 'tools/evaluate.py', workers=4)
    search = Search('runs/demo', limits, workers=4, batch_executor=pool)
    search.run(propose, lambda request: [sys.executable, str(pool.script), '--evaluate', str(request)])

The pool and a worker talk through files in the worker's own directory `.workers/<slot>-<n>/`:
`config.json` (written once by the pool), `ready.json` (the worker has imported the evaluator),
`ticket.json` (the pool hands over one trial), `stop` (the pool asks the worker to exit). The worker
writes `execution.json` and `worker.log` into the trial directory when a trial ends.

The pool stops a batch early when the trials' total memory, the disk use of the search output or the
deadline is exceeded. All three are sampled thresholds, not hard operating-system limits. With
`bridge=True` the workers are started as jobs of the bridge job queue (`pcbdc.bridge`) instead of as
local child processes; everything else is the same.

Parts
  1. EvaluatorPool: the controller side
  2. worker_main: the loop inside each worker process, and the `python -m pcbdc.search.workers` entry
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import resource
import signal
import subprocess
import sys
import time
import traceback
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc.project import file_digest
from pcbdc.compiler import atomic_write
from pcbdc.project import ENGINE_ROOT
from pcbdc.search.search import signal_group, tree_bytes

if TYPE_CHECKING:
    from pcbdc.board import Report

# ---- Part 1: EvaluatorPool ----


class EvaluatorPool:
    """A fixed number of persistent evaluator processes; call it with a batch of tasks to get their outcomes.

    `root` is the search output directory (it need not exist yet), `project` the hardware project root and
    `script` the evaluator script whose `handler` function receives each request. `workers` is the number
    of trials run at once and `checkers` how many of them may run the board check at the same moment.
    `databases` bounds the board databases each worker keeps open. `memory_bytes` is the total resident
    memory of all workers and their children at which the batch is stopped.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        project: Path | str,
        script: Path | str,
        workers: int = 2,
        checkers: int = 1,
        databases: int = 4,
        bridge: bool = False,
        handler: str = 'evaluate',
        memory_bytes: int = 4 * 1024**3,
    ) -> None:
        if type(workers) is not int or not 1 <= workers <= 32:
            raise ValueError('Expected 1..32 native workers')
        if type(checkers) is not int or not 1 <= checkers <= 32:
            raise ValueError('Expected 1..32 checker slots')
        self.root = Path(root).resolve()
        self.directory = self.root / '.workers'
        self.started = False
        self.project = Path(project).resolve()
        self.script = Path(script).resolve()
        if type(memory_bytes) is not int or memory_bytes < 1024:
            raise ValueError('Memory budget must be positive')
        import psutil

        self.psutil = psutil
        self.memory_bytes = memory_bytes
        self.peak_rss = 0
        self.width = workers
        self.checkers = checkers
        self.databases = databases
        self.handler = handler
        self.workers = {}
        self.bridge = bridge
        self.children = None
        self.generation = 0
        if bridge:
            from pcbdc.bridge.jobs import Children

            self.children = Children()

    def __call__(
        self,
        tasks: Sequence[Mapping[str, Any]],
        *,
        deadline: float,
        disk_bytes: int,
        env: Mapping[str, str] | None = None,
    ) -> list:
        """Evaluate a batch and return one outcome per task, in task order.

        A task is `dict(directory, command, seconds)`; its directory already holds `request.json`. An outcome
        holds `reason` (None, or 'time-budget', 'disk-budget', 'memory-budget', 'worker-start-failed'),
        `returncode`, timings and peak sizes. A reason that stopped the whole batch is kept in
        `last_stop_reason`.

        Trials are handed only to workers that are ready. Under the bridge fewer workers may be running than
        were asked for; the ready ones then work through the batch one trial after another.
        """
        self.check_batch(tasks)
        self.start_missing(len(tasks))
        items = self.batch_items(tasks, deadline)
        results = [None] * len(tasks)
        peak = tree_bytes(self.root)
        global_reason = None
        last_memory = 0.0
        try:
            with self.waiting(list(self.workers.values())):
                while any(r is None for r in results):
                    peak = max(peak, tree_bytes(self.root))
                    if time.monotonic() - last_memory >= 0.25:
                        self.peak_rss = max(self.peak_rss, self.rss())
                        last_memory = time.monotonic()
                    global_reason = self.batch_stop(global_reason, peak, disk_bytes, deadline)
                    for item in items:
                        if results[item['index']] is None:
                            results[item['index']] = self.collect(item, global_reason, peak)
                    if all(r is not None for r in results):
                        break
                    if global_reason is None:
                        self.hand_out(items, results)
                    time.sleep(0.05)
        except BaseException:
            self.close(force=True)
            raise
        self.last_stop_reason = global_reason
        return results

    def close(self, force: bool = False) -> None:
        """Ask every worker to exit and wait for it; with `force`, or when one does not exit, terminate it."""
        workers = list(self.workers.values())
        for worker in workers:
            (worker['directory'] / 'stop').touch()
        if self.bridge and (self.children.directory / 'waiting.json').exists():
            (self.children.directory / 'waiting.json').unlink()
        try:
            if self.bridge and workers:
                if force:
                    self.children.cancel([w['job'] for w in workers])
                self.children.wait([w['job'] for w in workers], timeout=30, check=False)
            elif not self.bridge:
                for worker in workers:
                    try:
                        if force:
                            self.stop_worker(worker)
                        else:
                            worker['process'].wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.stop_worker(worker)
                    # A normally exited evaluator may leave its persistent pcbnew child.
                    if not force:
                        self.stop_worker(worker)
        finally:
            self.workers.clear()

    # -- steps of one batch --

    def check_batch(self, tasks: Sequence[Mapping[str, Any]]) -> None:
        """Refuse a batch that is wider than the pool or names another evaluator script than the pool's."""
        if len(tasks) > self.width:
            raise ValueError('Batch exceeds worker count')
        for task in tasks:
            command = task['command']
            if len(command) < 2 or Path(command[1]).resolve() != self.script:
                raise ValueError('Batch command differs from configured evaluator')

    def start_missing(self, count: int) -> None:
        """Make sure worker slots 0..count-1 each have a live process, replacing any that died."""
        if not self.started:
            self.directory.mkdir(exist_ok=False)
            self.started = True
        for index in range(count):
            worker = self.workers.get(index)
            if worker is None or not self.alive(worker):
                if worker is not None:
                    self.stop_worker(worker)
                self.start(index)

    def batch_items(self, tasks: Sequence[Mapping[str, Any]], deadline: float) -> list:
        """One bookkeeping record per task: a fresh token, the request hash, its own deadline, no worker yet."""
        now = time.monotonic()
        items = []
        for index, task in enumerate(tasks):
            directory = Path(task['directory'])
            directory.mkdir(parents=True, exist_ok=True)
            items.append(
                dict(
                    index=index,
                    directory=directory,
                    token=uuid.uuid4().hex,
                    started=now,
                    request_sha256=file_digest(directory / 'request.json'),
                    deadline=min(deadline, now + task['seconds']),
                    worker=None,
                    slot=None,
                )
            )
        return items

    def batch_stop(self, current: str | None, peak: int, disk_bytes: int, deadline: float) -> str | None:
        """The reason to stop the whole batch, if any: memory, disk, time, or a worker that failed to start."""
        if self.peak_rss > self.memory_bytes:
            return 'memory-budget'
        if peak > disk_bytes:
            return 'disk-budget'
        if time.monotonic() >= deadline:
            return 'time-budget'
        if current is None and any(
            not (w['directory'] / 'ready.json').exists() and not self.alive(w) for w in self.workers.values()
        ):
            return 'worker-start-failed'
        return current

    def collect(self, item: Report, global_reason: str | None, peak: int) -> Report | None:
        """The outcome of one task if it has finished or must be given up now, else None.

        A task is given up when the batch is being stopped, when its own time is over or when its worker
        died. Its worker is then terminated, because it may be in the middle of the trial.
        """
        path = item['directory'] / 'execution.json'
        worker = item['worker']
        reason = global_reason
        if path.exists():
            result = json.loads(path.read_text())
            if result['token'] != item['token']:
                raise ValueError('Stale evaluator result')
            outcome = dict(
                result,
                reason=None,
                wall_s=time.monotonic() - item['started'],
                peak_bytes=peak,
                peak_rss_bytes=self.peak_rss,
                bridge_job=worker['job'],
            )
            worker['busy'] = False
            return outcome
        if reason is None and time.monotonic() >= item['deadline']:
            reason = 'time-budget'
        if not reason and (worker is None or self.alive(worker)):
            return None
        if worker is not None:
            self.retire(item['slot'], worker)
        log = item['directory'] / 'worker.log'
        if reason == 'worker-start-failed':
            # The trial never ran, so its log shows why the workers could not start.
            tails = []
            for failed in self.workers.values():
                source = (
                    (self.children.root / 'jobs' / failed['job'] / 'output.log')
                    if self.bridge
                    else failed['directory'] / 'service.log'
                )
                if source.exists():
                    tails.append(source.read_text()[-4096:])
            log.write_text('\n'.join(tails)[-4096:])
        else:
            log.touch(exist_ok=True)
        return dict(
            reason=reason,
            returncode=1,
            wall_s=time.monotonic() - item['started'],
            peak_bytes=peak,
            peak_rss_bytes=self.peak_rss,
            bridge_job=worker['job'] if worker else None,
        )

    def hand_out(self, items: Sequence[Report], results: Sequence[Report | None]) -> None:
        """Give each idle, ready worker the next task that has no worker yet, by writing its ticket."""
        for slot, worker in list(self.workers.items()):
            if worker.get('busy') or not self.alive(worker) or not (worker['directory'] / 'ready.json').exists():
                continue
            item = next((a for a in items if results[a['index']] is None and a['worker'] is None), None)
            if item is None:
                break
            item.update(worker=worker, slot=slot)
            worker['busy'] = True
            request = item['directory'] / 'request.json'
            if file_digest(request) != item['request_sha256']:
                raise ValueError('Pending evaluation request changed')
            save(
                worker['directory'] / 'ticket.json',
                dict(
                    request=str(request),
                    directory=str(item['directory']),
                    request_sha256=item['request_sha256'],
                    token=item['token'],
                ),
            )

    # -- worker processes --

    def start(self, index: int) -> dict:
        """Start the worker process of one slot: a local child process, or a bridge job."""
        self.generation += 1
        directory = self.directory / f'{index}-{self.generation}'
        directory.mkdir()
        config = directory / 'config.json'
        save(
            config,
            dict(
                directory=str(directory),
                project=str(self.project),
                script=str(self.script),
                handler=self.handler,
                asset_store=str(self.root / 'assets'),
                cache=str(self.root / 'cache'),
                checker_directory=str(self.directory / 'checkers'),
                checkers=self.checkers,
                databases=self.databases,
            ),
        )
        worker = dict(directory=directory, process=None, job=None)
        args = ['--config', str(config)]
        if self.bridge:
            worker['job'] = self.children.spawn(
                BRIDGE_TARGET,
                args,
                project=self.project,
                label=f'Native evaluator {index + 1}/{self.width}',
                no_build=True,
            )
        else:
            env = dict(
                os.environ,
                PYTHONPATH=os.pathsep.join([str(ENGINE_ROOT / 'python'), str(self.project), str(ENGINE_ROOT)]),
            )
            # Local child progress must not overwrite its coordinator's state.
            for key in list(env):
                if key.startswith('BRIDGE_'):
                    env.pop(key)
            log = (directory / 'service.log').open('w')
            try:
                worker['process'] = subprocess.Popen(
                    [sys.executable, '-m', WORKER_MODULE, *args],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    cwd=self.project,
                )
            finally:
                log.close()
        self.workers[index] = worker
        return worker

    def alive(self, worker: Mapping[str, Any]) -> bool:
        """Whether a worker's process (or bridge job) is still running."""
        if self.bridge:
            from pcbdc.bridge.jobs import ACTIVE

            return self.children.state(worker['job'])['state'] in ACTIVE
        return worker['process'].poll() is None

    def rss(self) -> int:
        """Resident memory of all workers and their child processes in bytes; shared pages count more than once."""
        pids = set()
        for worker in self.workers.values():
            pid = self.children.state(worker['job']).get('pid') if self.bridge else worker['process'].pid
            if pid:
                pids.add(pid)
        total = 0
        seen = set()
        for pid in pids:
            try:
                parent = self.psutil.Process(pid)
                for process in [parent, *parent.children(recursive=True)]:
                    if process.pid not in seen:
                        seen.add(process.pid)
                        total += process.memory_info().rss
            except self.psutil.NoSuchProcess:
                continue
        return total

    def stop_worker(self, worker: Mapping[str, Any]) -> None:
        """Terminate one worker together with every process it started."""
        if self.bridge:
            self.children.cancel([worker['job']])
            self.children.wait([worker['job']], timeout=30, check=False)
        else:
            process = worker['process']
            process.poll()
            signal_group(process, signal.SIGTERM)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            signal_group(process, signal.SIGKILL)
            process.wait(timeout=5)

    def retire(self, slot: int, worker: Mapping[str, Any]) -> None:
        """Terminate a worker in the middle of a batch and forget its slot; the next batch starts a new one."""
        if self.bridge:
            (self.children.directory / 'waiting.json').unlink(missing_ok=True)
        self.stop_worker(worker)
        self.workers.pop(slot, None)
        if self.bridge:
            save(
                self.children.directory / 'waiting.json',
                dict(children=[w['job'] for w in self.workers.values()], started=time.time()),
            )

    @contextlib.contextmanager
    def waiting(self, workers: Iterable[Mapping[str, Any]]) -> Iterator[None]:
        """Under the bridge, mark this job as waiting for its worker jobs for the duration of a batch."""
        marker = self.children.directory / 'waiting.json' if self.bridge else None
        if marker:
            if marker.exists():
                raise RuntimeError('Another child wait is active')
            save(marker, dict(children=[w['job'] for w in workers], started=time.time()))
        try:
            yield
        finally:
            if marker:
                marker.unlink(missing_ok=True)


# ---- Part 2: the worker process ----

# How a worker is started: locally as `python -m pcbdc.search.workers`, under the bridge as this job target.
WORKER_MODULE = 'pcbdc.search.workers'
BRIDGE_TARGET = 'search-worker'


def worker_main(config_path: Path | str) -> None:
    """Body of a worker process: load the project's evaluator once, then run tickets until told to stop."""
    config = json.loads(Path(config_path).read_text())
    root = Path(config['directory'])
    handler = load_handler(config)
    save(root / 'ready.json', dict(pid=os.getpid()))
    while not (root / 'stop').exists():
        ticket = root / 'ticket.json'
        if not ticket.exists():
            time.sleep(0.025)
            continue
        task = json.loads(ticket.read_text())
        ticket.unlink()
        run_ticket(handler, task)


def load_handler(config: Mapping[str, Any]) -> Callable[[Report], Any]:
    """Set up the worker's environment and database cache, import the evaluator script and return its handler."""
    sys.path[:0] = [str(config['project'])]
    os.environ.update(
        PCBDC_PROJECT=config['project'],
        PCBDC_ASSET_STORE=config['asset_store'],
        PCBDC_CACHE_DIR=config['cache'],
        PCBDC_CHECKER_DIRECTORY=config['checker_directory'],
        PCBDC_CHECKER_SLOTS=str(config['checkers']),
    )
    from pcbdc.engine import init_native_worker

    init_native_worker(config['databases'])
    spec = importlib.util.spec_from_file_location('pcbdc_project_evaluator', config['script'])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return getattr(module, config['handler'])


def run_ticket(handler: Callable[[Report], Any], task: Mapping[str, Any]) -> None:
    """Run one trial with its output going to the trial's `worker.log`, then write `execution.json`.

    An exception in the handler is logged and reported as return code 1; the worker itself keeps running.
    """
    from pcbdc.engine import worker_stats

    directory = Path(task['directory'])
    request = Path(task['request'])
    started = time.perf_counter()
    before = cpu()
    code = 0
    with (
        (directory / 'worker.log').open('w') as log,
        contextlib.redirect_stdout(log),
        contextlib.redirect_stderr(log),
    ):
        try:
            if file_digest(request) != task['request_sha256']:
                raise ValueError('Evaluation request changed after dispatch')
            handler(json.loads(request.read_text()))
        except Exception:
            code = 1
            traceback.print_exc()
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
    save(
        directory / 'execution.json',
        dict(
            token=task['token'],
            returncode=code,
            evaluation_s=time.perf_counter() - started,
            cpu_s=cpu() - before,
            worker_peak_rss_bytes=rss,
            worker_pid=os.getpid(),
            worker_cache=worker_stats(),
        ),
    )


def save(path: Path | str, data: Any) -> None:
    """Write JSON atomically, so the other side never reads a half-written file."""
    atomic_write(Path(path), (json.dumps(data, indent=2) + '\n').encode())


def cpu() -> float:
    """Processor seconds used so far by this process and its finished children."""
    return sum(
        r.ru_utime + r.ru_stime
        for r in (resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN))
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Persistent evaluator process; started and stopped by EvaluatorPool.')
    parser.add_argument('--config', type=Path, required=True)
    worker_main(parser.parse_args().config)
