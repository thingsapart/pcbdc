# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Seeds: how many random seeds each configuration gets, and several proposal streams sharing one worker pool.

Placement and routing are randomised. The same settings can route a board completely with one seed and leave
opens with another, so a single trial says little about a configuration. This file decides which
configurations deserve more seeds, and runs the whole search in parallel:

- `SeedRacer` wraps one optimizer (see `pcbdc.search.parameters`). For every proposal it chooses between a new
  configuration, another seed for one of the best configurations so far, and a validation seed.
- `SeedSearch` runs several named optimizers side by side, each wrapped in a SeedRacer, on one
  `EvaluatorPool` (see `pcbdc.search.workers`), sharing compute time according to weights.
- `SeedPolicy` holds the few numbers that bound the seed allocation.

    root = Search('runs/demo', Limits(seconds=4 * 3600, evaluations=None))
    pool = EvaluatorPool(root.output, project=project, script=script, workers=4)
    factories = dict(smac=lambda out: ParameterOptimizer(out, spec, base, cohort, board='demo'))
    report = SeedSearch(root, factories, dict(smac=1), pool, command).run()

Words used here:

- seed: an integer naming one repetition of a configuration; `parameters.seed_pair` turns it into the
  placement and routing seeds. Seeds only tell repetitions apart. The model never treats the number as a setting.
- track: one independent stream of proposals with its own optimizer, model and `Search` under
  `tracks/<name>` (for example a pure model track and a rule-guided track). Tracks never see each other's
  observations; they share only the pool and the budgets.
- weight: the share of compute time a track gets. A track with weight 0 is switched off and never created.
- lane: the three uses of a track's compute time: 'explore' (new configurations), 'seed_race' (more seeds
  for contenders) and 'validation'. They get 60/30/10 percent, or 40/50/10 once the best result is almost
  complete and has stopped improving.
- contender: one of the few configurations judged worth more seeds: the most reliable one, the one with the
  best single result, and the one most different from those.
- panel: a fixed list of seeds derived from the controller seed. Every contender gets its extra seeds from
  the same panel in the same order, so contenders are compared on equal seeds.
- held-out validation: a second panel that the search never learns from. Validation results are left out of
  the model and out of contender selection; they only show whether a contender also works on seeds it was
  not chosen on.

Parts
  1. SeedPolicy: the bounds of seed allocation
  2. SeedSearch: weighted tracks on one shared pool
  3. SeedRacer: which seed a track tries next
  4. Helpers: validate_weights, seed_panel
"""

from __future__ import annotations

import math
import random
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

from pcbdc.project import digest
from pcbdc.search.search import Search, tree_bytes
from pcbdc.stages import save

if TYPE_CHECKING:
    from pathlib import Path

    from pcbdc.board import Report
    from pcbdc.search.parameters import GuidedOptimizer, ParameterOptimizer
    from pcbdc.search.search import Action, Command
    from pcbdc.search.workers import EvaluatorPool

    Optimizer = ParameterOptimizer | GuidedOptimizer  # what proposes a track's trials

# ---- Part 1: SeedPolicy ----


@dataclass(frozen=True)
class SeedPolicy:
    """Bounds of seed allocation.

    interval: new configurations between reassessments of how many seeds contenders may get.
    max_seeds: most search seeds one configuration receives (the size of the race panel).
    contenders: configurations that receive extra seeds at any one time.
    validation_seeds: size of the held-out validation panel.
    """

    interval: int = 8
    max_seeds: int = 8
    contenders: int = 3
    validation_seeds: int = 4

    def __post_init__(self) -> None:
        if any(type(v) is not int for v in asdict(self).values()):
            raise ValueError('Seed policy bounds must be integers')
        if (
            not 1 <= self.interval <= 1000
            or not 2 <= self.max_seeds <= 64
            or not 1 <= self.contenders <= 8
            or not 1 <= self.validation_seeds <= 16
        ):
            raise ValueError('Invalid seed racing bounds')


# ---- Part 2: SeedSearch ----


class SeedSearch:
    """Runs several tracks on one worker pool, giving each a share of compute time in proportion to its weight.

    `root` is a `Search` that is never run itself: it supplies the output directory, limits and deadline
    shared by all tracks and collects the combined ledger and report. `factories` maps a track name to a
    function that creates its optimizer in a given directory; `weights` maps the same names to shares.
    `pool` evaluates a batch of tasks and `command(request_path)` is the evaluator argv, as for `Search`.
    `verify()` is called before each proposal and each consumed result; it may raise to abort the search,
    for example when the board sources changed underneath it.

    Each batch fills the pool's workers. A slot goes to the track that has used the least compute time
    relative to its weight, counting an estimate for trials already in the batch. Results are consumed in
    proposal order. Only fresh actions are accepted, so no trial depends on another one's files.
    """

    def __init__(
        self,
        root: Search,
        factories: Mapping[str, Callable[[Path], Optimizer]],
        weights: Mapping[str, float],
        pool: EvaluatorPool,
        command: Command,
        *,
        verify: Callable[[], None] = lambda: None,
        policy: SeedPolicy = SeedPolicy(),
    ) -> None:
        validate_weights(weights)
        self.root, self.weights, self.verify = root, dict(weights), verify
        self.pool, self.command = pool, command
        self.spent = {n: 0.0 for n, w in weights.items() if w}
        self.durations = {n: [] for n in self.spent}
        self.tracks, self.optimizers, self.active = {}, {}, {}
        self.dispatched = 0
        self.exhausted = set()
        for name in self.spent:
            search = Search(
                root.output / 'tracks' / name,
                replace(root.limits, beam=1),
                seed=root.seed,
                context=dict(root.context, track=name),
                stop_on_complete=False,
                preserve_incumbent_requirements=False,
            )
            search.deadline = root.deadline
            self.tracks[name] = search
            self.optimizers[name] = factories[name](search.output)
        self.racers = {name: SeedRacer(model, policy, seed=root.seed) for name, model in self.optimizers.items()}
        for name, search in self.tracks.items():
            search.on_result = self.racers[name].observe

    def run(self) -> dict:
        """Dispatch batches until a shared budget, a pool stop or the end of proposals; return the root report."""
        try:
            while True:
                stop = self.monitor()
                if stop:
                    self.root.reason = stop
                    break
                batch = self.propose_batch()
                if not batch:
                    self.root.reason = (
                        'evaluation-budget'
                        if self.root.limits.evaluations is not None and self.dispatched >= self.root.limits.evaluations
                        else 'actions-exhausted'
                    )
                    break
                self.snapshot()
                outcomes = self.pool(
                    [i['task'] for i in batch], deadline=self.root.deadline, disk_bytes=self.root.limits.disk_bytes
                )
                if len(outcomes) != len(batch):
                    raise ValueError('Missing batch outcomes')
                for item, outcome in zip(batch, outcomes):
                    self.consume_item(item, outcome)
                stopped = getattr(self.pool, 'last_stop_reason', None)
                if stopped:
                    self.root.reason = stopped
                    break
        except BaseException:
            self.root.reason = 'interrupted-or-error'
            raise
        finally:
            self.finish()
        return self.snapshot()

    def snapshot(self) -> dict:
        """Write per-track summaries into the root search's context and save its `report.json`."""
        self.root.context['tracks'] = {
            n: dict(
                weight=self.weights[n],
                compute_s=self.spent[n],
                summary=self.racers[n].summary(),
                active=sum(v['track'] == n for v in self.active.values()),
                report=str(s.output / 'report.json'),
            )
            for n, s in self.tracks.items()
        }
        self.root.context['compute_weights'] = self.weights
        self.root.context['allocation'] = (
            'Shared persistent pool; weighted compute-slot seconds; proposal-order observations'
        )
        self.root.context['seed_allocation'] = '60/30/10 exploration/racing/validation; 40/50/10 near-zero plateau'
        self.root.context['proposal_origins'] = dict(
            Counter(r.get('proposal', {}).get('configuration_origin', 'unknown') for r in self.root.ledger)
        )
        self.root.active = (
            dict(
                directory=str(self.root.trials),
                trials=[dict(track=v['track'], directory=str(v['directory'])) for v in self.active.values()],
            )
            if self.active
            else None
        )
        return self.root.snapshot()

    # -- steps of one batch --

    def monitor(self) -> str | None:
        """Stop reason when the shared disk or time budget is used up, else None."""
        self.root.peak = max(self.root.peak, tree_bytes(self.root.output))
        if self.root.peak >= self.root.limits.disk_bytes:
            return 'disk-budget'
        if time.monotonic() >= self.root.deadline:
            return 'time-budget'
        return None

    def propose_batch(self) -> list:
        """Fill the pool's width with new trials, each from the track that is furthest behind its share."""
        batch = []
        reserved = defaultdict(float)
        lane_reserved = defaultdict(lambda: defaultdict(float))
        while len(batch) < self.pool.width:
            if self.root.limits.evaluations is not None and self.dispatched >= self.root.limits.evaluations:
                break
            name = self.next_track(reserved)
            if name is None:
                break
            self.verify()
            search = self.tracks[name]
            racer = self.racers[name]
            index = len(search.ledger) + sum(i['track'] == name for i in batch)
            action = racer(search.beam, search.best, search.attempted, search.rng, index, reserved=lane_reserved[name])
            if action is None:
                self.exhausted.add(name)
                continue
            batch.append(self.start_trial(name, index, action))
            # Until real durations exist, a trial in this batch is assumed to take the track's median time.
            estimate = statistics.median(self.durations[name][-16:]) if self.durations[name] else 60.0
            reserved[name] += estimate
            lane_reserved[name][racer.lane_by_key[action.key]] += estimate
        return batch

    def next_track(self, reserved: Mapping[str, float]) -> str | None:
        """The enabled track with the least compute time per unit of weight, or None when all are exhausted."""
        enabled = [n for n, w in self.weights.items() if w and n not in self.exhausted]
        return min(enabled, key=lambda n: (self.spent[n] + reserved[n]) / self.weights[n]) if enabled else None

    def start_trial(self, name: str, index: int, action: Action) -> dict:
        """Create the trial of a proposed action in its track and return the batch item describing it."""
        search = self.tracks[name]
        if action.kind != 'fresh' or action.parent is not None:
            raise ValueError('Seed search requires fresh source-only actions')
        if action.key in search.attempted:
            raise ValueError('Repeated track action')
        search.attempted.add(action.key)
        directory, request = search.start_action(action, index, shared_output=self.root.output)
        search.inflight[index] = dict(
            directory=str(directory), action_key=action.key, kind=action.kind, parent_directory=None
        )
        self.dispatched += 1
        item = dict(
            track=name,
            index=index,
            global_index=self.dispatched,
            action=action,
            directory=directory,
            task=dict(
                directory=str(directory),
                command=self.command(request),
                seconds=self.root.limits.action_seconds,
            ),
        )
        self.active[self.dispatched] = item
        return item

    def consume_item(self, item: Report, outcome: Mapping[str, Any]) -> None:
        """Hand one outcome to its track, charge the track for the time used, and update the root ledger and best."""
        self.verify()
        name = item['track']
        search = self.tracks[name]
        entry, state = search.consume(item['action'], item['index'], item['directory'], outcome)
        # Search protects all unconsumed batch artifacts before pruning.
        search.inflight.pop(item['index'])
        search.prune()
        self.active.pop(item['global_index'])
        work = max(0, outcome.get('evaluation_s', outcome.get('wall_s', 0)))
        self.spent[name] += work
        if work:
            self.durations[name].append(work)
        self.root.peak = max(self.root.peak, outcome['peak_bytes'])
        self.root.ledger.append(dict(entry, track=name, track_index=entry['index'], index=item['global_index']))
        bests = [s.best for s in self.tracks.values() if s.best]
        self.root.best = min(bests, key=lambda b: b['score']) if bests else None
        self.snapshot()
        print(
            f'Status: Running | Track: {name} | Trial: {item["global_index"]} | '
            f'Best: {self.root.best["opens"] if self.root.best else "none"} opens',
            flush=True,
        )

    def finish(self) -> None:
        """Close the pool, mark proposals that never got a result as interrupted, and write the final reports."""
        # If process termination cannot be confirmed, leave in-flight guards
        # intact. They prevent pruning active/unconsumed work.
        self.pool.close()
        for name, optimizer in self.optimizers.items():
            model = getattr(optimizer, 'model', optimizer)
            for pending, _ in model.pending_trials.values():
                pending['proposal']['status'] = 'interrupted'
            model.save()
        for search in self.tracks.values():
            search.reason = self.root.reason
            search.prune()
            search.snapshot()
        self.snapshot()


# ---- Part 3: SeedRacer ----


class SeedRacer:
    """Decides, for one optimizer, whether the next trial explores, races a contender or validates one.

    Use the instance as `propose` and `observe` as `on_result` in place of the optimizer's own. The lane
    that has used the least compute time relative to its share goes next. A contender starts with 2 seeds
    and may get 4, then `max_seeds`, as exploration progresses or as soon as a result is almost complete.
    State is saved to `seed-racing.json` next to the optimizer's history.
    """

    def __init__(self, optimizer: Optimizer, policy: SeedPolicy = SeedPolicy(), *, seed: int = 0) -> None:
        self.optimizer, self.policy = optimizer, policy
        # A GuidedOptimizer keeps the ParameterOptimizer that owns history and pending trials as `model`.
        self.model = getattr(optimizer, 'model', optimizer)
        self.panel = seed_panel(seed, 'race', policy.max_seeds)
        validation = seed_panel(seed, 'validation', policy.validation_seeds + policy.max_seeds)
        self.validation_panel = [2**40 + s for s in validation[: policy.validation_seeds]]
        self.spent = dict(explore=0.0, seed_race=0.0, validation=0.0)
        self.lane_by_key = {}
        self.path = self.model.output / 'seed-racing.json'
        self.save()

    def __call__(self, *args: Any, reserved: Mapping[str, float] | None = None) -> Action | None:
        """Propose the next action from the lane that is furthest behind its share of compute time.

        `args` are the `propose` arguments, passed on to the optimizer. `reserved` maps lanes to compute
        time already promised to trials that have not finished.
        """
        reserved = reserved or {}
        _, near_stall = self.targets()
        weights = dict(explore=0.4 if near_stall else 0.6, seed_race=0.5 if near_stall else 0.3, validation=0.1)
        eligible = {'explore': None}
        for lane in ('seed_race', 'validation'):
            candidates = self.candidates(lane)
            if candidates:
                eligible[lane] = candidates[0]
        lane = min(eligible, key=lambda k: (self.spent[k] + reserved.get(k, 0)) / weights[k])
        if lane == 'explore':
            action = self.optimizer(*args)
            if action is not None:
                return self.explored(action)
            if len(eligible) == 1:
                return None
            # The optimizer has nothing new: spend the slot on a contender instead.
            lane = next(k for k in eligible if k != 'explore')
        g, seed = eligible[lane]
        action = self.model.replicate(g['configuration'], seed, lane)
        self.lane_by_key[action.key] = lane
        self.save()
        return action

    def explored(self, action: Action) -> Action:
        """Book an action proposed by the optimizer itself under the lane it belongs to."""
        event = self.model.pending_trials[action.key][0]['proposal']
        # The optimizer may itself ask for another seed of a known configuration; that is racing, not exploring.
        lane = 'seed_race' if event['allocation'] == 'seed_repeat' else 'explore'
        event.setdefault('seed_reason', 'seed_race' if lane == 'seed_race' else 'initial')
        self.lane_by_key[action.key] = lane
        self.model.save()
        self.save()
        return action

    def observe(self, entry: Report, state: Report | None) -> None:
        """Pass a result on to the optimizer and charge its compute time to the lane that proposed it."""
        self.optimizer.observe(entry, state)
        lane = self.lane_by_key.pop(entry['key'])
        self.spent[lane] += max(0, entry.get('evaluation_s', entry.get('wall_s', 0)))
        self.save()

    def summary(self) -> dict:
        """The optimizer's summary plus compute time per lane and the policy."""
        return dict(self.optimizer.summary(), seed_compute_s=self.spent, seed_policy=asdict(self.policy))

    def save(self) -> None:
        """Write panels, compute time per lane, pending lanes and the current contenders to `seed-racing.json`."""
        save(
            self.path,
            dict(
                version=1,
                policy=asdict(self.policy),
                common_panel=self.panel,
                validation_panel=self.validation_panel,
                compute_s=self.spent,
                pending=self.lane_by_key,
                ranking_scope='Search-only contenders; validation results excluded from model and selection',
                contenders=[
                    dict(
                        configuration=g['configuration'],
                        seeds=len(g['seeds']),
                        successes=sum(r['success'] for r in g['rows']),
                        mean_cost=statistics.mean(r['cost'] for r in g['rows']),
                        best_opens=min((r['opens'] for r in g['rows'] if r['opens'] is not None), default=None),
                    )
                    for g in self.contenders()
                ],
            ),
        )

    # -- who gets more seeds, and how many --

    def groups(self) -> list:
        """Counted search observations grouped by configuration, one row per seed; validation rows are left out."""
        groups = {}
        for row in self.model.history:
            if not row.get('model_status') or row['proposal'].get('seed_reason') == 'validation':
                continue
            key = digest(row['configuration'])
            g = groups.setdefault(key, dict(configuration=row['configuration'], rows=[], seeds=set()))
            if row['seed'] not in g['seeds']:
                g['rows'].append(row)
                g['seeds'].add(row['seed'])
        return list(groups.values())

    def contenders(self) -> list:
        """The configurations worth more seeds: most reliable, best single result, then the most different one."""
        groups = [g for g in self.groups() if any(r.get('score') is not None for r in g['rows'])]
        if not groups:
            return []

        def typical(g):
            return (
                sum(r.get('score') is None or r['score'][0] > 0 for r in g['rows']) / len(g['rows']),
                statistics.mean(r['cost'] for r in g['rows']),
            )

        def best(g):
            return min((r['score'] for r in g['rows'] if r.get('score') is not None), default=[10**9] * 3)

        selected = [min(groups, key=typical)]
        winner = min(groups, key=best)
        if winner not in selected:
            selected.append(winner)
        # A categorical Hamming distance is only a diversity tie-breaker, never
        # a physical-quality claim or numeric seed similarity.
        remaining = sorted([g for g in groups if g not in selected], key=typical)
        if remaining and len(selected) < self.policy.contenders:
            shortlist = remaining[: max(3, self.policy.contenders)]

            def distance(g):
                return min(
                    sum(
                        g['configuration'].get(k) != s['configuration'].get(k)
                        for k in set(g['configuration']) | set(s['configuration'])
                    )
                    for s in selected
                )

            selected.append(max(shortlist, key=distance))
        return selected[: self.policy.contenders]

    def targets(self) -> tuple[int, bool]:
        """`(epoch, near_stall)`: how far seed allocation has progressed, and whether the search has stalled near zero.

        The epoch is the number of distinct configurations divided by the policy interval. It sets how many
        seeds a contender may get (2, then 4, then the maximum). A best result with no unmet requirement and
        at most 2 opens raises the epoch to 1 at once, and to 2 when no improvement followed for a whole
        interval; that second case is the stall.
        """
        # Reassess after interval new configurations, or immediately after a
        # checked score improvement. Sparse initial evidence earns a second seed.
        rows = [
            r for r in self.model.history if r.get('model_status') and r['proposal'].get('seed_reason') != 'validation'
        ]
        configs = len({digest(r['configuration']) for r in rows})
        epoch = configs // self.policy.interval
        best = None
        last_improvement = 0
        for i, row in enumerate(rows):
            score = row.get('score')
            if score is not None and (best is None or score < best):
                best = score
                last_improvement = i
        near_stall = bool(
            best and best[0] == 0 and best[-1] <= 2 and len(rows) - last_improvement - 1 >= self.policy.interval
        )
        if best and best[0] == 0 and best[-1] <= 2:
            epoch = max(epoch, 2 if near_stall else 1)
        return epoch, near_stall

    def candidates(self, lane: str) -> list:
        """`(contender, next seed)` pairs that the lane may run now, least-tested contender first."""
        choices = []
        groups = self.contenders()
        epoch, _ = self.targets()
        for g in groups:
            config = g['configuration']
            seen = {r['seed'] for r in self.model.history if r['configuration'] == config and r.get('model_status')}
            seen.update(row['seed'] for row, _ in self.model.pending_trials.values() if row['configuration'] == config)
            if lane == 'validation':
                if len(g['seeds']) < 2 or epoch < 1:
                    continue
                panel = self.validation_panel
            else:
                # 1→2 immediately; after each exploration epoch progressively
                # allow 4 and 8 (or configured maximum) independent search seeds.
                target = min(self.policy.max_seeds, 2 if epoch == 0 else 4 if epoch == 1 else self.policy.max_seeds)
                search_seen = {
                    r['seed']
                    for r in self.model.history
                    if r['configuration'] == config
                    and r.get('model_status')
                    and r['proposal'].get('seed_reason') != 'validation'
                }
                search_seen.update(
                    r['seed']
                    for r, _ in self.model.pending_trials.values()
                    if r['configuration'] == config and r['proposal'].get('seed_reason') != 'validation'
                )
                if len(search_seen) >= target:
                    continue
                panel = self.panel
            seed = next((s for s in panel if s not in seen), None)
            if seed is not None:
                choices.append((g, seed))
        # Expand least-tested contenders first on the same seed panel.
        return sorted(
            choices,
            key=lambda item: (
                sum(
                    s in self.validation_panel
                    for s in [r['seed'] for r in self.model.history if r['configuration'] == item[0]['configuration']]
                )
                if lane == 'validation'
                else len(item[0]['seeds'])
            ),
        )


# ---- Part 4: helpers ----


def validate_weights(weights: Mapping[str, float]) -> None:
    """Raise ValueError unless track weights are finite, not negative, and at least one is positive."""
    if not weights or any(isinstance(w, bool) or not math.isfinite(w) or w < 0 for w in weights.values()):
        raise ValueError('Track weights must be finite and nonnegative')
    if not any(weights.values()):
        raise ValueError('At least one track must have positive weight')


def seed_panel(controller_seed: int, purpose: str, count: int) -> list:
    """`count` distinct seeds that depend only on the controller seed and the purpose ('race' or 'validation')."""
    rng = random.Random(int(digest(dict(seed=controller_seed, purpose=purpose)), 16))
    panel = []
    while len(panel) < count:
        value = rng.randrange(2**31 - 1)
        if value not in panel:
            panel.append(value)
    return panel
