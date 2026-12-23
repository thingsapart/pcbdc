# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Proposals that choose settings: a model that learns from results, and rules that react to measurements.

`Search` asks a `propose` callback what to try next. The classes here answer with a configuration (one value
for each tunable placer or router setting) plus a seed, always as a fresh action that starts from the board
sources. No copper from an earlier trial is ever reused.

- `ParameterOptimizer` wraps SMAC, a model-based optimizer (optional: `pip install 'pcbdc[search]'`). It is
  told the checked result of every trial and proposes configurations that its model expects to do better.
- `GuidedOptimizer` wraps a ParameterOptimizer and, half of the time, proposes a small change to a good
  measured configuration instead. The change comes from project-written rules such as "when many pads are
  blocked, raise the fanout length". `RuleWeights` remembers which rules helped, and `MetricCollector`
  (pcbdc.stages) produces the measurements that rules react to.
- `SuccessArchive` keeps a small durable record of every configuration that produced a complete checked board.

    spec = dict(version=1, parameters={'via_cost': dict(type='float', bounds=[1, 20], default=5)})
    search = Search('runs/demo', limits, stop_on_complete=False, preserve_incumbent_requirements=False)
    optimizer = ParameterOptimizer(search.output, spec, base_settings, cohort, board='demo')
    search.on_result = optimizer.observe
    search.run(optimizer, command)

Words used here:

- configuration: the values of the tunable settings. The evaluator receives `settings = base + configuration`.
- cohort: everything that must be equal for two results to be comparable (evaluator and source identities,
  the parameter space, the trial time limit, optimizer versions). History is only reused within one cohort.
- observation: the recorded outcome of one trial, one row of `optimizer-history.json`.
- censored observation: a trial that was cut short for a reason unrelated to its settings (the whole search
  ran out of time, disk or memory, or was cancelled). It is recorded without a cost and the model is not
  trained on it, so the stop never counts as evidence against the configuration.
- control, matched seed: a rule's change is judged by running the changed configuration with the same seed
  as the measured configuration it started from (the control), so the difference is not seed luck.
- rule credit: a weight per rule, 1 at first and kept between 1/8 and 8. It rises when the rule's change beat
  its control and falls otherwise; rules with more credit are picked more often. It fades back toward 1
  over a few weeks.
- bundle, ablation: a bundle is two or three rule changes applied together. When a bundle wins, each change
  is then undone in turn (an ablation) to learn which of them mattered.

Parts
  1. ParameterOptimizer: model-based proposals through SMAC
  2. SuccessArchive: durable records of successful configurations
  3. GuidedOptimizer and RuleWeights: rule-triggered changes judged against a same-seed control
  4. Helpers: parameter space, seed pairs, cost, success verification, origin labels
"""

from __future__ import annotations

import fcntl
import json
import math
import random
import re
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

from pcbdc.project import digest, file_digest
from pcbdc.search.search import Action, tree_bytes
from pcbdc.stages import save

if TYPE_CHECKING:
    from ConfigSpace import Configuration, ConfigurationSpace
    from smac.runhistory.dataclasses import TrialInfo

    from pcbdc.board import Report

Config: TypeAlias = dict[str, Any]  # one configuration as plain data: {parameter name: value}

FAILURE_COST = 1_000_000.0
DAY = 86400

# Stop reasons that say nothing about the trial's own settings; such observations are censored.
SUPERVISION_STOPS = ('disk-budget', 'memory-budget', 'worker-start-failed', 'interrupted', 'cancelled-before-start')


# ---- Part 1: ParameterOptimizer ----


class ParameterOptimizer:
    """Proposes fresh actions from a SMAC model and learns from the checked result of each.

    Use the instance as the `propose` callback of a `Search` and its `observe` as `on_result`. `spec` is the
    parameter space (see `configuration_space`), `base` the fixed settings every trial starts from, `cohort`
    the identities that make results comparable. The first `initial` configurations are the defaults plus a
    spread-out sample; after that the model chooses. SMAC may ask for up to `seed_repeats` seeds of one
    configuration before trusting it. `track` is a label written into every proposal record.

    State is saved to `optimizer-history.json` in `output` after every step. `resume` names such a file from
    an earlier run of the same cohort: its observations train the new model (a warm start; the optimizer's
    random state is not continued). With an `archive`, successes are also recorded durably.
    """

    def __init__(
        self,
        output: Path | str,
        spec: Mapping[str, Any],
        base: Mapping[str, Any],
        cohort: Mapping[str, Any],
        *,
        board: str,
        seed: int = 0,
        initial: int = 8,
        seed_repeats: int = 3,
        action_seconds: float = 900,
        archive: SuccessArchive | None = None,
        resume: Path | str | None = None,
        track: str = 'smac',
    ) -> None:
        from smac import AlgorithmConfigurationFacade, Scenario
        from smac.initial_design.sobol_design import SobolInitialDesign

        self.output = Path(output)
        self.board, self.base = board, dict(base)
        self.track = track
        self.action_seconds, self.archive = action_seconds, archive
        self.space = configuration_space(spec, seed)
        self.cohort = dict(
            cohort,
            parameter_space=digest(spec),
            base=digest(base),
            optimizer=dependency_versions(),
            seed_mapping=1,
            action_seconds=action_seconds,
        )
        self.history = []
        self.proposals = []
        self.pending_trials = {}
        self.path = self.output / 'optimizer-history.json'
        if resume:
            previous = json.loads(Path(resume).read_text())
            if previous.get('version') != 1 or previous.get('cohort') != self.cohort:
                raise ValueError('Resume evaluator/space/budget/dependency identities do not match')
            self.history = previous['observations']
            self.proposals = previous.get('proposals', [])
        if initial < 1 or seed_repeats < 1:
            raise ValueError('Initial configuration and seed repeat counts must be positive')
        scenario = Scenario(
            self.space,
            name='parameters',
            output_directory=self.output / 'optimizer',
            deterministic=False,
            n_trials=2**31 - 1,
            seed=seed,
            crash_cost=FAILURE_COST,
            use_default_config=True,
        )
        self.optimizer = AlgorithmConfigurationFacade(
            scenario,
            target_function=None,
            initial_design=SobolInitialDesign(scenario, n_configs=initial - 1, max_ratio=1),
            intensifier=AlgorithmConfigurationFacade.get_intensifier(scenario, max_config_calls=seed_repeats),
            overwrite=True,
            logging_level=40,
        )
        for row in self.history:
            if row['model_status'] and row.get('model_training', True):
                self._tell(row, save_model=False)
        self.save()

    def __call__(
        self, beam: list[Report], best: Report | None, attempted: set[str], rng: random.Random, index: int
    ) -> Action | None:
        """Propose the model's next configuration and seed as a fresh action; None when it has nothing left."""
        asked = self.ask_unmeasured()
        if asked is None:
            return None
        info, config, event = asked
        parameters = self.fresh_parameters('smac', config, info.seed)
        pending = self.pending_row(config, info.seed, parameters, event, info.config)
        self.save()
        action = Action('fresh', parameters)
        if action.key in self.pending_trials:
            raise RuntimeError('Optimizer repeated a pending trial')
        self.pending_trials[action.key] = (pending, info)
        self.save()
        return action

    def observe(self, entry: Report, state: Report | None) -> None:
        """Record the result of a proposed trial (a Search `on_result` callback) and train the model on it."""
        key = entry.get('key')
        if key is None and len(self.pending_trials) == 1:
            key = next(iter(self.pending_trials))
        if key not in self.pending_trials:
            raise RuntimeError('No matching pending parameter trial')
        pending, info = self.pending_trials[key]
        row = self.observation(pending, entry, state)
        self.history.append(row)
        self.save()  # never lose a completed observation if model/manifest update fails
        entry.update(
            configuration=row['configuration'],
            optimizer_seed=row['seed'],
            cost=row['cost'],
            success=row['success'],
            proposal=row['proposal'],
            observed_at=row['observed_at'],
            model_training=row['model_training'],
        )
        if self.archive:
            entry['success_record'] = self.archive.observe(self.cohort, row, self.history)
        if row['model_status'] and row['model_training']:
            self._tell(row, info=info)
        del self.pending_trials[key]
        self.save()
        print(
            'Status: Searching | Trial: %d | Successes: %d | Best: %s'
            % (
                len(self.history),
                sum(x['success'] for x in self.history),
                min((x['opens'] for x in self.history if x['opens'] is not None), default='none'),
            ),
            flush=True,
        )

    def external(self, config: Mapping[str, Any], seed: int, decision: Report) -> Action:
        """Propose a configuration chosen outside the model (by a rule, or as its control); the result trains it too."""
        from ConfigSpace import Configuration
        from smac.runhistory.dataclasses import TrialInfo

        candidate = Configuration(self.space, values=config)
        candidate.origin = 'Heuristic:' + decision['kind']
        config = dict(candidate)
        event = dict(
            id=uuid.uuid4().hex,
            proposed_at=time.time(),
            source='guided',
            track=self.track,
            configuration_id=digest(config),
            configuration=config,
            seed=int(seed),
            allocation='paired_control' if decision['kind'] == 'control' else 'heuristic',
            allocation_origin='rule_scheduler',
            current_origin_raw=candidate.origin,
            configuration_origin_raw=candidate.origin,
            configuration_origin='heuristic',
            status='proposed',
            reused_observation=None,
            decision=decision,
        )
        event['original_proposal_id'] = event['id']
        info = TrialInfo(config=candidate, seed=int(seed))
        parameters = self.fresh_parameters('guided', config, seed)
        pending = self.pending_row(config, seed, parameters, event, candidate)
        self.proposals.append(event)
        action = Action('fresh', parameters)
        if action.key in self.pending_trials:
            raise RuntimeError('Repeated pending guided trial')
        self.pending_trials[action.key] = (pending, info)
        self.save()
        return action

    def replicate(self, config: Mapping[str, Any], seed: int, reason: str) -> Action:
        """Propose an already measured configuration again with another seed, for 'seed_race' or 'validation'."""
        from ConfigSpace import Configuration
        from smac.runhistory.dataclasses import TrialInfo

        if reason not in ('seed_race', 'validation'):
            raise ValueError('Invalid seed repetition reason')
        original = next((r for r in self.history if r['configuration'] == config), None)
        if original is None:
            raise ValueError('Cannot replicate an unmeasured configuration')
        if any(
            r['configuration'] == config and r['seed'] == seed and r.get('model_status') for r in self.history
        ) or any(r['configuration'] == config and r['seed'] == seed for r, _ in self.pending_trials.values()):
            raise ValueError('Repeated configuration/seed pair')
        candidate = Configuration(self.space, values=config)
        prior = original['proposal']
        # The repeat keeps the label of whatever first generated the configuration.
        candidate.origin = prior.get('configuration_origin_raw')
        event = dict(
            id=uuid.uuid4().hex,
            proposed_at=time.time(),
            source='seed_scheduler',
            track=self.track,
            configuration_id=digest(config),
            configuration=config,
            seed=int(seed),
            allocation='seed_repeat',
            allocation_origin=reason,
            seed_reason=reason,
            reference_observation_id=original['id'],
            current_origin_raw=None,
            configuration_origin_raw=candidate.origin,
            configuration_origin=prior.get('configuration_origin', 'unknown'),
            original_proposal_id=prior.get('original_proposal_id', prior.get('id')),
            status='proposed',
            reused_observation=None,
        )
        placement_seed, route_seed = seed_pair(seed)
        parameters = dict(original['parameters'], placement_seed=placement_seed, route_seed=route_seed)
        action = Action('fresh', parameters)
        pending = self.pending_row(config, seed, parameters, event, candidate)
        self.proposals.append(event)
        self.pending_trials[action.key] = (pending, TrialInfo(config=candidate, seed=int(seed)))
        self.save()
        return action

    def summary(self) -> dict:
        """Counts for reports: observations, successes, results per configuration, and where proposals came from."""
        configs = {}
        for row in self.history:
            key = digest(row['configuration'])
            item = configs.setdefault(
                key, dict(configuration=row['configuration'], attempts=0, successes=0, best_opens=None, seeds=[])
            )
            if not row['model_status']:
                continue
            item['attempts'] += 1
            item['successes'] += int(row['success'])
            if row['seed'] not in item['seeds']:
                item['seeds'].append(row['seed'])
            if row['opens'] is not None:
                item['best_opens'] = (
                    row['opens'] if item['best_opens'] is None else min(item['best_opens'], row['opens'])
                )
        origins = {}
        for event in self.proposals:
            if event['allocation'] == 'new_configuration' and not event['reused_observation']:
                key = event['configuration_origin']
                origins[key] = origins.get(key, 0) + 1
        return dict(
            observations=len(self.history),
            successes=sum(r['success'] for r in self.history),
            configurations=list(configs.values()),
            proposal_origins=origins,
            evaluated_new_configuration_origins={
                key: sum(
                    r.get('proposal', {}).get('configuration_origin') == key
                    and r.get('proposal', {}).get('allocation') == 'new_configuration'
                    and bool(r['model_status'])
                    for r in self.history
                )
                for key in origins
            },
            seed_repeat_proposals=sum(e['allocation'] == 'seed_repeat' for e in self.proposals),
            cached_proposals=sum(bool(e['reused_observation']) for e in self.proposals),
        )

    def save(self) -> None:
        """Write observations, proposal records and pending trials to `optimizer-history.json`."""
        save(
            self.path,
            dict(
                version=1,
                kind='parameter-search-history',
                cohort=self.cohort,
                observations=self.history,
                proposals=self.proposals,
                pending=self.pending,
                pending_trials={key: row for key, (row, _) in self.pending_trials.items()},
                resume_scope='Warm-start observations; not an exact continuation of optimizer RNG state',
            ),
        )

    @property
    def pending(self) -> Report | None:
        """The pending trial when exactly one is waiting for its result, else None."""
        return next(iter(self.pending_trials.values()))[0] if len(self.pending_trials) == 1 else None

    # -- steps of proposing and observing --

    def ask_unmeasured(self) -> tuple[TrialInfo, Config, Report] | None:
        """Ask SMAC until it names a configuration and seed without a result; `(info, config, event)` or None.

        SMAC does not know the observations loaded by a warm start one by one. When it asks for a pair that
        was already measured, it is told the stored result at once and asked again.
        """
        from smac.main.exceptions import ConfigurationSpaceExhaustedException

        cached = {(digest(row['configuration']), row['seed']): row for row in self.history if row['model_status']}
        for _ in range(128):
            try:
                info = self.optimizer.ask()
            except (StopIteration, ConfigurationSpaceExhaustedException):
                return None
            config = {k: v.item() if hasattr(v, 'item') else v for k, v in dict(info.config).items()}
            prior = cached.get((digest(config), int(info.seed)))
            event = self.model_event(info, config, prior)
            self.proposals.append(event)
            self.save()  # records even a dispatched trial that is later cancelled
            if prior is None:
                return info, config, event
            self._tell(prior, info=info)
        raise RuntimeError('SMAC repeatedly proposed already measured configuration/seed pairs')

    def model_event(self, info: TrialInfo, config: Config, prior: Report | None) -> dict:
        """The proposal record of one SMAC suggestion: a new configuration, or another seed of a known one."""
        previous = next(
            (r for r in [*self.history, *[v[0] for v in self.pending_trials.values()]] if r['configuration'] == config),
            None,
        )
        raw = info.config.origin
        original = previous.get('proposal', {}) if previous else {}
        origin_raw = original.get('configuration_origin_raw') if previous else raw
        event = dict(
            id=uuid.uuid4().hex,
            proposed_at=time.time(),
            source='smac',
            track=self.track,
            configuration_id=digest(config),
            configuration=config,
            seed=int(info.seed),
            allocation='seed_repeat' if previous else 'new_configuration',
            allocation_origin='smac_intensifier',
            current_origin_raw=raw,
            configuration_origin_raw=origin_raw,
            configuration_origin=original.get('configuration_origin', proposal_origin(origin_raw)),
            original_proposal_id=original.get('original_proposal_id') or original.get('id'),
            status='proposed',
            reused_observation=prior['id'] if prior else None,
        )
        if previous is None:
            event['original_proposal_id'] = event['id']
        return event

    def fresh_parameters(self, recipe: str, config: Mapping[str, Any], seed: int) -> dict:
        """Action parameters of a fresh trial: the base settings overlaid with the configuration, and its seeds."""
        placement_seed, route_seed = seed_pair(seed)
        return dict(
            board=self.board,
            recipe=recipe,
            settings={**self.base, **config},
            placement_seed=placement_seed,
            route_seed=route_seed,
            halos=[],
            feedback_round=0,
        )

    @staticmethod
    def pending_row(
        config: Mapping[str, Any], seed: int, parameters: Report, event: Report, candidate: Configuration
    ) -> dict:
        """What is remembered about a proposed trial until its result arrives; it becomes the observation."""
        return dict(
            configuration=config,
            seed=int(seed),
            parameters=parameters,
            proposal=event,
            vector=[float(x) if math.isfinite(x) else None for x in candidate.get_array()],
            placement_seed=parameters['placement_seed'],
            route_seed=parameters['route_seed'],
        )

    def observation(self, pending: Report, entry: Report, state: Report | None) -> dict:
        """Turn a pending trial and its ledger entry into an observation row with cost and model status."""
        success = verify_success(state)
        reason = entry.get('reason')
        # Disk/whole-search stops are supervision outcomes, not fair evaluations.
        censored = reason in SUPERVISION_STOPS or (reason == 'time-budget' and entry.get('global_time_exhausted'))
        row = dict(
            pending,
            model_training=pending['proposal'].get('seed_reason') != 'validation',
            metrics=entry.get('metrics', {}),
            score=state['score'] if state else None,
            id=uuid.uuid4().hex,
            success=success,
            opens=state['opens'] if state else None,
            wall_s=entry.get('evaluation_s', entry['wall_s']),
            dispatch_wall_s=entry['wall_s'],
            observed_at=time.time(),
            outcome=reason or entry.get('rejection', 'checked'),
            cost=None
            if censored
            else checked_cost(state, entry.get('evaluation_s', entry['wall_s']), self.action_seconds),
            model_status=None
            if censored
            else 'SUCCESS'
            if state
            else 'TIMEOUT'
            if reason == 'time-budget'
            else 'CRASHED',
        )
        if success:
            row['verification'] = {
                k: state[k]
                for k in (
                    'board_sha256',
                    'checkpoint_sha256',
                    'requirements',
                    'physical_errors',
                    'dangling_copper',
                    'warnings',
                )
            }
        row['proposal']['status'] = 'completed' if row['model_status'] else 'censored'
        row['proposal']['observation_id'] = row['id']
        return row

    def _tell(self, row, *, save_model=False, info=None):
        """Give SMAC the cost of one observation, rebuilding its trial description when it is not at hand."""
        from ConfigSpace import Configuration
        from smac.runhistory.dataclasses import TrialInfo, TrialValue
        from smac.runhistory.enumerations import StatusType

        if info is None:
            if 'vector' in row:
                import numpy as np

                config = Configuration(self.space, vector=np.array([np.nan if x is None else x for x in row['vector']]))
            else:
                config = Configuration(self.space, values=row['configuration'])
            config.origin = row.get('proposal', {}).get('configuration_origin_raw')
            info = TrialInfo(config=config, seed=row['seed'])
        self.optimizer.tell(
            info,
            TrialValue(cost=row['cost'], time=row['wall_s'], status=StatusType[row['model_status']]),
            save=save_model,
        )


# ---- Part 2: SuccessArchive ----


class SuccessArchive:
    """Small JSON records of configurations that produced a complete checked board, kept outside run directories.

    `retained` is the project's directory for generated files that must outlive runs. Records go to
    `retained/search-successes/<board>/` and are listed in `retained/manifest.json`. A record holds the
    configuration, its cohort and every measured seed with its outcome: a recipe and its evidence, not a
    copy of the board. Replaying it still needs the matching sources and assets.

    A lock file lets several searches publish at once. Each record is written atomically, and the next
    publisher repairs a manifest that was interrupted after a record was written.
    """

    def __init__(self, retained: Path | str, board: str, *, max_bytes: int = 64 * 1024**2) -> None:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', board):
            raise ValueError('Invalid board name')
        self.root = Path(retained).resolve()
        self.board = board
        self.directory = self.root / 'search-successes' / board
        self.max_bytes = max_bytes

    def observe(
        self, cohort: Mapping[str, Any], row: Mapping[str, Any], history: Sequence[Mapping[str, Any]]
    ) -> str | None:
        """Record an observation of a successful configuration; returns the record path, or None if it has none.

        A failed observation is added only to the record of a configuration that already succeeded with
        another seed, so the record shows how often the configuration works.
        """
        identity = digest(dict(cohort=cohort, configuration=row['configuration']))
        path = self.directory / (identity + '.json')
        if not row['success'] and not path.exists():
            return None
        with self.locked():
            self.directory.mkdir(parents=True, exist_ok=True)
            record = (
                json.loads(path.read_text())
                if path.exists()
                else dict(
                    kind='observed-source-only-routing-success',
                    version=1,
                    identity=identity,
                    board=self.board,
                    cohort=cohort,
                    configuration=row['configuration'],
                    parameters=row['parameters'],
                    attempts=[],
                    scope='Checked routing success, not manufacturing acceptance. '
                    'Replay requires matching maintained sources.',
                )
            )
            attempts = {x['id']: x for x in record['attempts']}
            for item in history:
                if item['configuration'] == row['configuration'] and item['model_status']:
                    attempts[item['id']] = self.attempt(item)
            record['attempts'] = list(attempts.values())
            record['successful_attempts'] = sum(x['success'] for x in attempts.values())
            record['attempt_count'] = len(attempts)
            record['unique_seed_pairs'] = len({(x['placement_seed'], x['route_seed']) for x in attempts.values()})
            record['successful_seed_pairs'] = len(
                {(x['placement_seed'], x['route_seed']) for x in attempts.values() if x['success']}
            )
            if not record['successful_attempts']:
                raise ValueError('Cannot archive a configuration without a checked success')
            save(path, record)
            self.sync_manifest()
            # Keep a just-found success even at the cap, then stop dispatch.
            if tree_bytes(self.root / 'search-successes') > self.max_bytes:
                raise RuntimeError('Success archive storage limit reached; success preserved')
        return str(path.relative_to(self.root))

    @staticmethod
    def attempt(item: Mapping[str, Any]) -> dict:
        """The compact part of an observation that a record keeps for one measured seed."""
        attempt = {
            k: item[k]
            for k in (
                'id',
                'seed',
                'placement_seed',
                'route_seed',
                'success',
                'opens',
                'wall_s',
                'outcome',
                'observed_at',
            )
        }
        attempt['proposal'] = item.get('proposal', {})
        if item['success']:
            attempt['verification'] = item['verification']
        return attempt

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the archive's lock file so that only one process publishes at a time."""
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / '.search-successes.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def sync_manifest(self) -> None:
        """List this board's record files, with hashes and sizes, in `retained/manifest.json`."""
        path = self.root / 'manifest.json'
        manifest = (
            json.loads(path.read_text()) if path.exists() else dict(version=1, path_base='retained/', dependencies=[])
        )
        if manifest.get('version') != 1 or not isinstance(manifest.get('dependencies'), list):
            raise ValueError('Unsupported retained dependency manifest')
        files = [
            dict(path=str(p.relative_to(self.root)), sha256=file_digest(p), bytes=p.stat().st_size)
            for p in sorted(self.directory.glob('*.json'))
        ]
        if not files:
            return
        item = dict(
            id='parameter-search-successes-' + self.board,
            purpose='Observed source-only routing successes and compact seed outcomes; no copper input',
            files=files,
            unique_bytes=sum(f['bytes'] for f in files),
            retirement='Remove obsolete evaluator cohorts when their recipes are no longer useful',
            replay='Requires maintained source/assets and matching evaluator identities; no run directory dependency',
        )
        manifest['dependencies'] = [x for x in manifest['dependencies'] if x.get('id') != item['id']] + [item]
        save(path, manifest)


# ---- Part 3: GuidedOptimizer and RuleWeights ----


class GuidedOptimizer:
    """Mixes rule-triggered changes into the proposals of a ParameterOptimizer and keeps score of the rules.

    `rules` is a list written by the project. A rule names a `metric`, a `threshold`, a `parameter` and
    either a `direction` (+1 or -1: one step up or down) or a `value` to set. It applies when the metric of
    a measured configuration is above the threshold. `optimizer` (kept as `model`) owns history and SMAC;
    every guided trial also trains it. `weights` is the `RuleWeights` store of rule credit.

    Used exactly like the optimizer it wraps: the instance is `propose`, `observe` is `on_result`, and other
    attributes such as `history` and `pending_trials` pass through. Decisions are saved to `steering.json`.
    """

    def __init__(
        self,
        optimizer: ParameterOptimizer,
        spec: Mapping[str, Any],
        rules: Sequence[Mapping[str, Any]],
        weights: RuleWeights,
        *,
        seed: int = 0,
    ) -> None:
        self.model, self.spec, self.rules, self.weights = optimizer, spec, rules, weights
        self.rng = random.Random(seed)
        self.queue = []
        self.decisions = []
        self.path = optimizer.output / 'steering.json'
        self.save()

    def __call__(self, *args: Any) -> Action | None:
        """Propose a queued ablation, else (half of the time) a rule-triggered change, else the model's proposal."""
        while self.queue:
            next_ = self.queue.pop(0)
            if not self.claimed(next_['configuration'], next_['seed']):
                return self.dispatch(next_['configuration'], next_['seed'], next_['decision'])
        parents = [
            r
            for r in self.model.history
            if r.get('score') is not None and r['model_status'] and r.get('model_training', True)
        ]
        if not parents or self.rng.random() < 0.5:
            return self.model(*args)
        # Prioritize good measured configurations. Seed replicates remain paired.
        parent = min(parents, key=lambda r: (r['score'], r['cost']))
        candidates = self.candidates(parent)
        if not candidates:
            return self.model(*args)
        chosen = self.choose_change(parent, candidates)
        if chosen is None:
            return self.model(*args)
        config, decision = chosen
        return self.dispatch(config, parent['seed'], decision)

    def observe(self, entry: Report, state: Report | None) -> None:
        """Record a result in the wrapped optimizer, then credit or debit the rules behind a guided trial."""
        self.model.observe(entry, state)
        row = self.model.history[-1]
        decision = row['proposal'].get('decision')
        if not decision or decision['kind'] == 'control' or not row['model_status']:
            self.save()
            return
        control = next((r for r in self.model.history if r['id'] == decision['control_id']), None)
        if not control or not control['model_status'] or control['seed'] != row['seed']:
            raise ValueError('Guided comparison lacks a measured same-seed control')
        # Lexicographic checked quality, not speed noise, earns rule credit.
        better = row['score'] is not None and (control['score'] is None or row['score'] < control['score'])
        equal = row['score'] == control['score']
        factor = 1.5 if better else 0.25 if row['score'] is None else 0.5
        evidence = dict(
            control=control['id'],
            mutant=row['id'],
            seed=row['seed'],
            control_score=control['score'],
            mutant_score=row['score'],
            kind=decision['kind'],
        )
        if decision['kind'] == 'bundle':
            bundle_key = dict(bundle=sorted((c['rule'] for c in decision['changes']), key=digest))
            self.weights.update(bundle_key, factor, evidence)
            if better:
                self.queue_ablations(row, decision)
        elif decision['kind'] == 'ablation':
            # Removing a useful change worsens quality: conditional positive credit.
            factor = 0.5 if better or equal else 1.5
            self.weights.update(decision['changes'][0]['rule'], factor, evidence)
        else:
            self.weights.update(decision['changes'][0]['rule'], factor, evidence)
        self.save()

    def summary(self) -> dict:
        """The wrapped optimizer's summary plus the number of guided decisions and rule credit updates."""
        return dict(self.model.summary(), guided_decisions=len(self.decisions), rule_updates=len(self.weights.events))

    def save(self) -> None:
        """Write decisions, credit updates and queued ablations to `steering.json`."""
        save(
            self.path,
            dict(
                version=1,
                decisions=self.decisions,
                credits=self.weights.events,
                pending_followups=self.queue,
                scope='Matched seed comparisons; conditional ablation credit',
            ),
        )

    def __getattr__(self, name: str) -> Any:
        # Everything not defined here (history, pending_trials, replicate, ...) is the wrapped optimizer's.
        return getattr(self.model, name)

    # -- choosing a change --

    def candidates(self, parent: Mapping[str, Any]) -> list:
        """Every rule that applies to a measured configuration, with the changed configuration and its weight."""
        candidates = []
        for rule in self.rules:
            metric = parent.get('metrics', {}).get(rule['metric'], {})
            value = metric.get('value')
            if not metric.get('support') or not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            threshold = rule['threshold']
            if value <= threshold:
                continue
            config = self.change(parent['configuration'], rule)
            if config is None:
                continue
            credit = dict(
                id=rule['id'],
                parameter=rule['parameter'],
                direction=rule.get('direction'),
                value=rule.get('value'),
                step=[parent['configuration'][rule['parameter']], config[rule['parameter']]],
            )
            weight = self.weights.get(credit)
            severity = min(4.0, max(0.1, (value - threshold) / max(1.0, abs(threshold))))
            candidates.append(
                dict(
                    rule=rule,
                    credit=credit,
                    configuration=config,
                    trigger=dict(metric=rule['metric'], **metric),
                    severity=severity,
                    weight=weight,
                    selection_weight=(0.125 + weight) * severity,
                )
            )
        return candidates

    def change(self, config: Mapping[str, Any], rule: Mapping[str, Any]) -> Config | None:
        """Apply one rule to a configuration; None when the rule has no legal effect on it."""
        name = rule['parameter']
        p = self.spec['parameters'].get(name)
        if not p or name not in config:
            return None
        current = config[name]
        if 'value' in rule:
            target = rule['value']
        elif p['type'] == 'float':
            lo, hi = p['bounds']
            target = round(min(hi, max(lo, current + rule['direction'] * (hi - lo) * 0.25)), 8)
        else:
            values = sorted(p['choices'])
            index = values.index(current) + rule['direction']
            if not 0 <= index < len(values):
                return None
            target = values[index]
        if target == current:
            return None
        proposed = dict(config, **{name: target})
        self.apply_conditions(proposed)
        from ConfigSpace import Configuration

        Configuration(self.model.space, values=proposed)
        return proposed

    def apply_conditions(self, config: Config) -> None:
        """Make conditional parameters consistent in place after a change.

        A parameter with `active_unless` exists only while its condition does not hold: switching it on fills
        in its declared default, switching it off drops it rather than inventing an illegal value.
        """
        for child, definition in self.spec['parameters'].items():
            condition = definition.get('active_unless')
            if condition:
                if config[condition['parameter']] == condition['value']:
                    config.pop(child, None)
                else:
                    config.setdefault(child, definition['default'])

    def choose_change(self, parent: Mapping[str, Any], candidates: Sequence[Report]) -> tuple[Config, Report] | None:
        """Draw one rule change, or sometimes a bundle of two or three; `(configuration, decision)` or None.

        Rules are drawn in proportion to credit times how far the metric is over its threshold. Up to 32
        draws are made to find a configuration that is not already measured or pending with the parent's seed.
        """
        bundle = self.rng.random() < 0.3  # 15% of all proposals, before availability/dedup
        bundles = {}
        for _ in range(32):
            selected, available = [], list(candidates)
            count = self.rng.randint(2, 3) if bundle and len(available) >= 2 else 1
            config = dict(parent['configuration'])
            for _ in range(count):
                if not available:
                    break
                item = self.rng.choices(available, weights=[c['selection_weight'] for c in available])[0]
                config = self.change(config, item['rule'])
                if config is None:
                    break
                selected.append(item)
                available = [c for c in available if c['rule']['parameter'] != item['rule']['parameter']]
            if not config or not selected or self.claimed(config, parent['seed']):
                continue
            decision = dict(
                kind='bundle' if len(selected) > 1 else 'single',
                control_id=parent['id'],
                control_configuration=parent['configuration'],
                changes=[
                    dict(
                        rule=c['credit'],
                        trigger=c['trigger'],
                        severity=c['severity'],
                        weight=c['weight'],
                        before=parent['configuration'].get(c['rule']['parameter']),
                        after=config[c['rule']['parameter']],
                    )
                    for c in selected
                ],
            )
            if len(selected) > 1:
                bundle_key = dict(bundle=sorted((c['credit'] for c in selected), key=digest))
                decision['bundle_weight'] = self.weights.get(bundle_key)
                bundles[digest(config)] = (config, decision)
                continue
            return config, decision
        if bundles:
            return self.rng.choices(
                list(bundles.values()), weights=[0.125 + d['bundle_weight'] for _, d in bundles.values()]
            )[0]
        return None

    def dispatch(self, config: Mapping[str, Any], seed: int, decision: Report) -> Action:
        """Record a guided decision and propose its configuration through the wrapped optimizer."""
        decision = dict(decision, id=uuid.uuid4().hex, seed=seed, proposed_at=time.time())
        self.decisions.append(decision)
        self.save()
        return self.model.external(config, seed, decision)

    def queue_ablations(self, row: Mapping[str, Any], decision: Mapping[str, Any]) -> None:
        """After a winning bundle, queue one trial per change with that change undone, on the same seed."""
        # At most one leave-one-out per changed parameter; these are
        # fresh trials with the winning bundle's exact seed.
        for change in decision['changes'][:3]:
            config = dict(row['configuration'])
            name = change['rule']['parameter']
            if change['before'] is None:
                config.pop(name, None)
            else:
                config[name] = change['before']
            self.apply_conditions(config)
            self.queue.append(
                dict(
                    configuration=config,
                    seed=row['seed'],
                    decision=dict(kind='ablation', control_id=row['id'], changes=[change]),
                )
            )

    def measured(self, config: Mapping[str, Any], seed: int) -> Report | None:
        """The latest counted observation of a configuration with a seed, or None."""
        return next(
            (
                r
                for r in reversed(self.model.history)
                if r['configuration'] == config and r['seed'] == seed and r['model_status']
            ),
            None,
        )

    def claimed(self, config: Mapping[str, Any], seed: int) -> Report | bool:
        """Whether a configuration with a seed is already measured or waiting for its result."""
        return self.measured(config, seed) or any(
            r['configuration'] == config and r['seed'] == seed for r, _ in self.model.pending_trials.values()
        )


class RuleWeights:
    """Rule credit kept in one JSON file shared by all searches of a project.

    `context` separates unrelated uses (for example one board from another): a weight is stored under the
    digest of context and rule. A stored weight moves halfway back to 1 (on a log scale) every 14 days,
    entries untouched for 90 days are dropped, and at most 256 entries are kept. `events` lists the updates
    made through this instance.
    """

    def __init__(self, path: Path | str, context: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.path, self.context, self.clock = Path(path), context, clock
        self.events = []

    def get(self, rule: Mapping[str, Any]) -> float:
        """Current weight of a rule, 1.0 when nothing is known about it."""
        with self.locked():
            data = self.load()
            save(self.path, data)
            entry = data['entries'].get(self.key(rule))
            return self.decayed(entry) if entry else 1.0

    def update(self, rule: Mapping[str, Any], factor: float, evidence: Report) -> dict:
        """Multiply a rule's weight by `factor`, clamped to 1/8..8, and return the recorded update event."""
        with self.locked():
            data = self.load()
            key = self.key(rule)
            old = self.decayed(data['entries'][key]) if key in data['entries'] else 1.0
            new = min(8.0, max(0.125, old * factor))
            event = dict(rule=rule, before=old, after=new, factor=factor, evidence=evidence, updated=self.clock())
            data['entries'][key] = dict(weight=new, updated=event['updated'])
            data['entries'] = dict(sorted(data['entries'].items(), key=lambda x: x[1]['updated'])[-256:])
            save(self.path, data)
            self.events.append(event)
            return event

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the lock file next to the store while reading and writing it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix('.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def load(self) -> dict:
        """Read the store without entries older than 90 days; an absent file is an empty store."""
        data = json.loads(self.path.read_text()) if self.path.exists() else dict(version=1, entries={})
        if data.get('version') != 1:
            raise ValueError('Unsupported rule weight store')
        now = self.clock()
        data['entries'] = {k: v for k, v in data['entries'].items() if now - v['updated'] <= 90 * DAY}
        return data

    def key(self, rule: Mapping[str, Any]) -> str:
        """Storage key of a rule within this instance's context."""
        return digest(dict(context=self.context, rule=rule))

    def decayed(self, entry: Mapping[str, Any]) -> float:
        """A stored weight faded toward 1 according to its age."""
        age = max(0, self.clock() - entry['updated'])
        return math.exp(math.log(entry['weight']) * 2 ** (-age / (14 * DAY)))


# ---- Part 4: helpers ----


def configuration_space(spec: Mapping[str, Any], seed: int) -> ConfigurationSpace:
    """Build the SMAC parameter space from a project's spec.

    `spec` is `dict(version=1, parameters={name: definition})`. A definition has a `type` of 'float' or
    'integer' (with `bounds`, optional `log`), 'categorical' or 'ordinal' (with `choices`), and a `default`.
    `active_unless=dict(parameter=other, value=v)` makes it exist only while `other` is not `v`.
    """
    from ConfigSpace import Categorical, ConfigurationSpace, Float, Integer, NotEqualsCondition, OrdinalHyperparameter

    if spec.get('version') != 1 or not spec.get('parameters'):
        raise ValueError('Expected a version-1 parameter space')
    space = ConfigurationSpace(seed=seed)
    for name, p in spec['parameters'].items():
        kind = p['type']
        if kind == 'categorical':
            hp = Categorical(name, p['choices'], default=p['default'])
        elif kind == 'ordinal':
            hp = OrdinalHyperparameter(name, sequence=p['choices'], default_value=p['default'])
        elif kind in ('float', 'integer'):
            hp = (Float if kind == 'float' else Integer)(
                name, bounds=tuple(p['bounds']), default=p['default'], log=p.get('log', False)
            )
        else:
            raise ValueError('Unknown parameter type: ' + kind)
        space.add(hp)
    for name, p in spec['parameters'].items():
        if 'active_unless' in p:
            condition = p['active_unless']
            space.add(NotEqualsCondition(space[name], space[condition['parameter']], condition['value']))
    return space


def dependency_versions() -> dict:
    """Installed versions of the optimizer packages; part of the cohort, since they change what is proposed."""
    return {name: version(name) for name in ('smac', 'ConfigSpace', 'scikit-learn', 'numpy', 'scipy')}


def seed_pair(seed: int) -> tuple[int, int]:
    """The `(placement seed, routing seed)` that an optimizer seed stands for."""
    # Same replicate key maps to the same independent streams for every config.
    rng = random.Random(int(seed))
    return rng.getrandbits(32), rng.getrandbits(32)


def checked_cost(state: Mapping[str, Any] | None, wall_s: float, action_seconds: float) -> float:
    """The number SMAC minimises for one trial: mostly opens, with running time as a small tie-breaker.

    No eligible state costs `FAILURE_COST`; an eligible state with an unmet hard requirement costs half of that
    plus its opens.
    """
    if not state or not state.get('eligible'):
        return FAILURE_COST
    if state['score'][0]:
        return FAILURE_COST / 2 + min(10000, state['opens'])
    # A single incomplete trial cannot beat a complete trial on speed. Compare
    # seed aggregates in SMAC; the archive reports success fractions separately.
    return min(100000, state['opens']) + 0.1 * min(1.0, max(0, wall_s) / action_seconds)


def verify_success(state: Mapping[str, Any]) -> bool:
    """True for a complete state after re-checking its claim; raises ValueError when the claim does not hold.

    A success needs zero opens and partition gap, no physical errors or dangling copper, every hard
    requirement passed including routing completion, and board and checkpoint files that still match
    their recorded hashes.
    """
    if not state or not state.get('complete'):
        return False
    if (
        not state.get('eligible')
        or state['opens'] != 0
        or state['partition_gap'] != 0
        or any(state['score'])
        or state.get('physical_errors') != 0
        or state.get('dangling_copper') != 0
    ):
        raise ValueError('Invalid success claim')
    hard = [r for r in state.get('requirements', []) if r.get('cls') == 'hard']
    if not hard or not any(r['id'] == 'routing-complete' for r in hard) or any(r['status'] != 'pass' for r in hard):
        raise ValueError('Success lacks passed hard acceptance requirements')
    for key in ('board', 'checkpoint'):
        if file_digest(state[key]) != state[key + '_sha256']:
            raise ValueError('Success artifact changed: ' + key)
    return True


def proposal_origin(raw: str | None) -> str:
    """Classify SMAC's label of where a configuration came from.

    'initial_design' is the starting sample. 'model_acquisition' covers everything ranked by the model,
    including random samples it scored. 'random_exploration' is SMAC's deliberately interleaved random
    configurations. Anything else is 'unknown'; the raw label is kept next to the class.
    """
    if not raw:
        return 'unknown'
    if raw.lower().startswith('initial'):
        return 'initial_design'
    if raw.startswith('Acquisition Function Maximizer:'):
        return 'model_acquisition'
    if raw.startswith('Random Search'):
        return 'random_exploration'
    return 'unknown'
