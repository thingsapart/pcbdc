# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Running many attempts: an optional layer for boards that do not route completely on the first try.

Placement and routing are randomised and have settings. One run of the normal flow uses one seed and one
set of settings; a hard board may need dozens of attempts before one comes out fully routed and checked.
This subpackage runs those attempts for you, within a fixed budget of time and disk, and keeps only the
best independently checked results.

You do not need it for a board that the normal compile, place and route flow already completes, nor to try
a handful of seeds by hand. Reach for it when you want the computer to keep trying for an hour or a night,
and to learn along the way which settings work for this board.

The four pieces, each usable without the ones after it:

  search.py      `Search`, `Limits`, `Action`. The controller: asks a `propose` callback what to try, runs
                 the project's evaluator on it, keeps the best checked results and deletes the rest.
  parameters.py  Things to use as `propose`: `ParameterOptimizer` lets a model (SMAC, an optional install)
                 choose settings; `GuidedOptimizer` adds changes triggered by project-written rules.
  seeds.py       `SeedRacer` decides how many seeds a promising set of settings gets; `SeedSearch` runs
                 several optimizers side by side on one pool of workers.
  workers.py     `EvaluatorPool`. Worker processes that stay alive between attempts, so several
                 evaluations run at once.

    propose ──> Search ──> evaluator (one process, or a pool of workers) ──> result.json ──> Search
    (your function, or an optimizer)                            keeps the best, records the rest ──┘

The project writes the evaluator: a script that reads `request.json`, builds, places, routes and checks one
board, and writes `result.json` with a checked state (see `Search` and `checked_metrics`). The smallest
complete use:

    import sys
    from pcbdc.search import Action, Limits, Search

    def propose(beam, best, attempted, rng, index):  # what to try next: here simply one new seed each time
        return Action('fresh', dict(board='demo', route_seed=index))

    def command(request):  # how to try it: the argv of the project's evaluator
        return [sys.executable, 'tools/evaluate.py', '--evaluate', str(request)]

    report = Search('runs/demo', Limits(seconds=1800, evaluations=8)).run(propose, command)
    print(report['status'], report['best']['opens'] if report['best'] else None)

Everything under the output directory is disposable. A fully routed result here is a routing result only;
it is not manufacturing acceptance.
"""

from __future__ import annotations

from typing import Any

from pcbdc.search.search import Action, Limits, Search, checked_metrics, choose_beam, run_bounded, signal_group
from pcbdc.search.search import tree_bytes
from pcbdc.search.parameters import GuidedOptimizer, ParameterOptimizer, RuleWeights
from pcbdc.search.parameters import SuccessArchive, configuration_space, dependency_versions
from pcbdc.search.seeds import SeedPolicy, SeedRacer, SeedSearch, validate_weights

__all__ = [
    'Action',
    'EvaluatorPool',
    'GuidedOptimizer',
    'Limits',
    'ParameterOptimizer',
    'RuleWeights',
    'Search',
    'SeedPolicy',
    'SeedRacer',
    'SeedSearch',
    'SuccessArchive',
    'checked_metrics',
    'choose_beam',
    'configuration_space',
    'dependency_versions',
    'run_bounded',
    'signal_group',
    'tree_bytes',
    'validate_weights',
    'worker_main',
]


def __getattr__(name: str) -> Any:
    # `workers` is imported on first use, so that a worker started with `python -m pcbdc.search.workers`
    # runs the module once instead of finding it already imported by its own package.
    if name in ('EvaluatorPool', 'worker_main'):
        from pcbdc.search import workers

        return getattr(workers, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
