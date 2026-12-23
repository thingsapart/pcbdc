# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Submit pcbdc jobs to a private local queue or an explicitly shared worker.

A local VM agent can run jobs on the host with the worker account's privileges. This can bypass VM
isolation. There is no sandbox. Only trusted projects, clients and queue writers should have access.

Start `pcbdc bridge serve` in a project and submit from another terminal in that project.
For VM access use --shared and an explicit queue directory. For SSH use --remote and a worker
configured with --allow-mirrors. See docs/bridge.md for path maps, signing and resource limits.

Job life cycle: `submit` writes queue/<id>.json -> the worker claims it into jobs/<id>/ (rebuilding the native
library first when its sources changed) -> `running` (or `waiting-children` for a coordinator) -> `finished`,
`failed`, `cancelled`, `skipped` or `rejected`, with a result summary in status.json. Jobs see `PCBDC_PROJECT`,
`BRIDGE_JOB` and a progress context; a job calls `report()` to show its step and a coordinator uses `Children`.

Files:
- `bridge.py`: settings (queue directory, path maps, remote), queue records, the worker, the SSH transport and
  the command line
- `policy.py`: project access, optional signatures, environment and resource limits
- `jobs.py`: what a running job uses: `report`, `child_env`, `Children`, `ChildFailed`, `run_bridge_bounded`
- `display.py`: the terminal monitor of `serve`, `watch` and `wait`
- `estimates.py`: duration estimates learned from earlier jobs

User guide: docs/bridge.md.
"""

from pcbdc.bridge.jobs import ChildFailed, Children, child_env, report, run_bridge_bounded

__all__ = ['ChildFailed', 'Children', 'child_env', 'report', 'run_bridge_bounded']
