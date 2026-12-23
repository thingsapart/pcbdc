# The job bridge

The bridge lets a local agent in a VM run pcbdc on the host where KiCad and the native engine are
installed. It also works between two terminals on one machine. The default queue is private to the
current user. The bridge opens no network listener. SSH requires an explicit `--remote` on each command.

**The bridge provides no sandbox or security guarantee.** An agent that can submit host jobs can escape
the VM’s isolation by running Python on the host. Jobs have the worker account’s access to files,
credentials and the network. Editing a shared project can also change what an approved job runs.
Only grant this access to trusted agents and projects. If VM isolation matters, keep the worker inside
the VM. A dedicated, unprivileged host account limits the consequences of a mistake.

`pcbdc bridge submit` writes a JSON record to the queue. A single worker schedules jobs by priority,
dependencies and available slots. The queue also holds arguments, logs and results, so avoid putting
secrets in commands. Anyone with write access can interfere with jobs and control files, even when
submission signing is enabled.

## Local use

Start the worker in the project directory containing `pcbdc.toml`.

```sh
pcbdc bridge serve --slots 2
```

From another terminal in the same project, submit a job or inspect the queue.

```sh
pcbdc bridge submit --wait -- pcbdc compile core --output out/core
pcbdc bridge status
```

By default, the worker accepts only the current project. `serve --project DIR` selects a specific project.
Repeated `--allow-project DIR` options select an explicit list instead of the current directory.
An explicit `--project` also counts when given with that list. Checks compare resolved project paths.
The worker checks the job’s project at admission. Scripts and command arguments can still access other paths.

The default queue is `$XDG_STATE_HOME/pcbdc/bridge` or `~/.local/state/pcbdc/bridge`. The queue root,
`queue/` and `jobs/` must belong to the worker user and have owner-only permissions (0700).
For an older queue, check ownership and contents before tightening permissions or start with a fresh directory.
`--dir` takes precedence over `PCBDC_BRIDGE_DIR`. Use the same setting for all commands.

## Local VM with a shared folder

Share only the project and a dedicated queue. In this example the VM mounts the host’s
`/Users/me/proj` at `/home/me/proj`. The host worker advertises the mapping to clients.

```sh
cd /Users/me/proj
export PCBDC_BRIDGE_DIR=/Users/me/proj/.bridge
pcbdc bridge serve --shared --map /home/me/proj=/Users/me/proj
```

In the VM, use the guest paths.

```sh
cd /home/me/proj
export PCBDC_BRIDGE_DIR=/home/me/proj/.bridge
pcbdc bridge status --shared
pcbdc bridge submit --shared --wait -- pcbdc compile core --output out/core
```

`--shared` permits a queue with shared ownership or permissions. It requires an explicit queue path
and does not change the mount permissions. Without it, the worker rejects jobs reporting a different
hostname. The hostname is self-reported and cannot authenticate a client. Configure the share so the worker and VM user can read
and write the queue, ideally with the VM user mapped to the host owner. Use a separate queue per
trust group. Keep the worker installation and its trusted keys outside the share.

If both machines use the same hostname or the client submits before the worker starts, set
`PCBDC_BRIDGE_PATH_MAP="/home/me/proj=/Users/me/proj"` in the VM or add the mapping to `pcbdc.toml`.

```toml
[bridge]
path_map = [{client = "/home/me/proj", worker = "/Users/me/proj"}]
```

The longest matching prefix wins. The client translates absolute project paths and arguments before
submission and translates reported paths back for display. A mapping grants no project access.

## Optional job signatures

Signing verifies the submitted job record and its ID. It does not cover project contents, output files,
logs, cancellation or restart requests. A trusted signer can still run arbitrary code. Use separate keys
for each client and worker pair.

Install the optional dependency on both sides with `python3 -m pip install -e '.[bridge]'` from the pcbdc
checkout. Generate an Ed25519 key pair inside the VM, outside the shared folder.

```sh
mkdir -p ~/.pcbdc-keys
pcbdc bridge keygen ~/.pcbdc-keys/host.key
```

Keep `host.key` private. The file is unencrypted and must have owner-only permissions (0600).
Transfer **only** `host.key.pub` to the host through a trusted channel. Verify the public key against
the VM copy and save it in a host-controlled directory, for example as `~/.pcbdc-keys/vm.pub`.

On the host, compare the fingerprint below with the one printed by `keygen` in the VM.

```sh
pcbdc bridge key-id ~/.pcbdc-keys/vm.pub
```

If the fingerprints match, start the host worker with the same project and queue settings as above.

```sh
pcbdc bridge serve --shared --map /home/me/proj=/Users/me/proj --require-key ~/.pcbdc-keys/vm.pub
```

In the VM, sign each submission with `--sign-key` or set `PCBDC_BRIDGE_SIGN_KEY` to the private key path.

```sh
pcbdc bridge submit --shared --sign-key ~/.pcbdc-keys/host.key --wait -- pcbdc compile core --output out/core
```

Repeat `--require-key` to trust several clients. With this option, missing or invalid signatures cause
rejection before execution. A worker without trusted keys rejects signed records. To revoke a key, stop
the worker and restart with the remaining public keys. Removing the last option enables unsigned jobs,
so stop the worker if no clients should have access.

The worker records accepted IDs under `$XDG_STATE_HOME/pcbdc/accepted` (default
`~/.local/state/pcbdc/accepted`). Keep this directory private and intact to prevent replay after
queue cleanup. A coordinator receives a temporary signing key valid only for its own children while it runs.

## Worker environment and limits

Jobs and automatic builds receive a limited set of environment variables for the user, locale, temporary
directories, toolchain and pcbdc paths. The worker sets the Python import path and job metadata.
Use `serve --pass-env NAME` for each additional variable a job needs. Filtering reduces accidental
disclosure. A job can still read files available to the worker account.

| Worker option | Scope |
|---|---|
| `--timeout N` | Wall time in seconds, including rebuild and time waiting for children. A timeout fails the job with code 124. |
| `--cpu-seconds N` | CPU time in seconds per process |
| `--file-mb N` | Maximum size of each file in MiB |
| `--memory-mb N` | Address space in MiB per process on Linux |
| `--min-free-gb N` | Pause new work below this much free space on the queue volume (default 5 GB) |

The first four limits default to zero, which leaves the existing system limits in place. Per-process
and per-file limits do not cap the total memory or storage used by an entire job.

## SSH between trusted machines

On the remote machine, start a worker with a dedicated, private directory for incoming projects.

```sh
pcbdc bridge serve --allow-mirrors ~/pcbdc-jobs
```

On the client, select the SSH host explicitly for each operation.

```sh
pcbdc bridge submit --remote me@buildbox --exclude 'renders/' --wait tools/route_all.py --output runs/r1
pcbdc bridge status --remote me@buildbox
pcbdc bridge fetch --remote me@buildbox JOB_ID
```

Each submission creates a separate `job-<random id>` directory under the remote mirror root.
The client copies the project with rsync, skipping unsafe symlinks. It never deletes an earlier snapshot.
Snapshots remain on the remote host until removed. Keep them while jobs or results still depend on them.
`fetch` copies the job’s output back to the project and can overwrite existing local files.

Review the project before sending it. The default exclusions cover run directories, common caches,
Git metadata, virtual environments, the standard bridge folder and common credential files such as
`.env`, `*.key` and `*.pem`. Other files, including Git-ignored files, may be sent. Add exclusions with
repeated `--exclude PATTERN` or `[bridge] exclude` in `pcbdc.toml`. Keep private material outside the project.

SSH uses the client’s normal SSH authentication. Local job signing options do not transfer to SSH.
Set `PCBDC_BRIDGE_REMOTE_DIR` to match a custom mirror root and `PCBDC_BRIDGE_REMOTE_COMMAND` for a
different remote executable, using an absolute path or a command on the remote PATH.
`PCBDC_BRIDGE_SSH` and `PCBDC_BRIDGE_RSYNC` select the local transport commands.

Older `[bridge]` settings for `dir`, `remote`, `remote_dir` and `remote_command` no longer select a
queue or transport. Move those choices to the command line or the user environment.

## Submitting and following jobs

A target is one of:

| Target | Runs |
|---|---|
| `tools/route_all.py ARGS` | a script inside the project (relative to it), with the project as working directory |
| `pcbdc ARGS` | any pcbdc command line, as `python -m pcbdc ARGS` with the project selected |
| `unittest ARGS` | `python -m unittest ARGS` |
| `build` | an explicit native rebuild (source checkouts only) |
| `search-worker ARGS` | a persistent evaluator of `pcbdc.search.workers` |

Scripts outside the project and outside pcbdc are rejected. Local targets receive an argument list. Put `--` before
the target when its arguments could be mistaken for bridge options. Jobs receive `PCBDC_PROJECT`, `BRIDGE_JOB`,
`PCBDC_BRIDGE_DIR` and a progress context.

Submit options: `--wait` (stream the log until the end), `--priority N` (higher first), `--after JOB` (run only if
that job finished with exit code 0, otherwise skip), `--not-before 'YYYY-MM-DD HH:MM'` (worker local time),
`--exclusive` (run alone, for timing measurements), `--label TEXT`, `--result FILE` (a JSON result to summarize),
`--no-build` (skip the native rebuild check), `--project PATH` (the project the job runs in; default `$PCBDC_PROJECT`, else the `pcbdc.toml` above the working directory).

Commands:

```sh
pcbdc bridge status                 # worker identity and heartbeat, queued jobs, recent results
pcbdc bridge watch                  # live monitor; Ctrl-C stops watching, not the jobs
pcbdc bridge wait JOB_ID            # follow one job and its children; exit code 0 only on success
pcbdc bridge log JOB_ID [--follow]
pcbdc bridge show JOB_ID            # job record, status and paths as JSON
pcbdc bridge cancel JOB_ID          # also cancels its child jobs
pcbdc bridge restart                # reload the worker once it is idle
```

Before a job starts, a worker running from a source checkout compares the native sources (`native/`, `schema/`,
`CMakeLists.txt`) with the last successful build and rebuilds first when they changed, after running jobs have
finished. Each job's `status.json` records the source inventory digest, the native library hash, host, Python and
KiCad versions. The worker reloads itself between jobs when the bridge's own source changes.

## Results of a job

A job that writes a run `report.json`, such as a `pcbdc run` job with `--output DIR`, is summarised when it
finishes: per-case results, failures and the report path appear in `status`, `watch`, `wait` and the worker's
scrollback.

The report is looked up as `PROJECT/DIR/report.json`. A wrapper job that selects another project with
`--project SUB` among its own arguments, for example `submit -- pcbdc run board --project sub --output runs/X`,
writes into `PROJECT/SUB/runs/X`. The summary looks there first and then under the job's own project
(`pcbdc.bridge.bridge.report_path`). `--result FILE` names a JSON result explicitly, relative to the job's project.

For a run with two or more seeds, the summary starts with one line:

| Line | Meaning |
|---|---|
| `All N seeds routed with 0 opens` | every case has 0 opens and no error |
| `Mixed result: K of N seeds routed with 0 opens (s1, s3); s2 2 opens, s4 failed` | some seeds are usable and others have opens or an error |
| `No seed routed with 0 opens: s1 3 opens, s2 failed` | no usable seed |

The monitor shows a job with a mixed result as `mixed` instead of `failed`. Its exit code stays 1, and a job that
waits on it with `--after` is skipped as after any other failed job.

## Coordinators and child jobs

A script submitted with `--coordinator` takes no compute slot and may queue child jobs, which use the ordinary
slots; so a parent can wait for children even with `serve --slots 1`.

```sh
pcbdc bridge submit --coordinator tools/search.py
```

```python
from pcbdc.bridge import Children

children = Children()
ids = [children.spawn('tools/evaluate.py', ['--seed', str(seed)], label=f'Seed {seed}') for seed in (1, 4)]
result = children.wait(ids)
```

`wait` raises `ChildFailed` unless every child finished with exit code 0 (`check=False` returns the states
instead). Timeouts and parent cancellation cancel the children; a coordinator that exits with unfinished children
fails. `spawn(..., coordinator=True)` nests a coordinator. `pcbdc.bridge.run_bridge_bounded` plugs into
`Search(executor=...)` to run one child job per evaluation. Report progress from any job with
`pcbdc.bridge.report('route', step=2, total=4, fraction=0.5)`.

## Estimates and the monitor

`status` and `watch` show a typical duration with a range, learned from earlier finished jobs of the same kind on
the same machine and scaled by the board's size. The samples live in `<queue>/estimates.json` (at most 256,
14-day half-life, deleted after 90 days); the file may be deleted at any time. Estimates are for display only.

`serve`, `watch` and `wait` show queued and running jobs as compact blocks at the bottom of the terminal and leave
a summary of every finished job (opens, DRC errors, warnings, run time, exit code, report path) in scrollback.
`NO_COLOR` turns colour off; redirected output and `TERM=dumb` get plain lines.

## Troubleshooting

`no worker heartbeat`: no worker has written `worker.json` in the queue directory this command uses. Check
that `status` prints the same directory on both sides (`--dir` or `PCBDC_BRIDGE_DIR`) and start `pcbdc bridge serve` there. `NOT RUNNING (last seen ...)` means the worker stopped.

`path is not mapped`: path maps are configured, but the project path of the submission matches none of them.
Add a map for it (`[bridge] path_map`, `PCBDC_BRIDGE_PATH_MAP` or `serve --map`); if the worker sees the same path,
map it to itself. The job is not queued.

`Source changed during run`: the job's report says its inputs changed while it ran, so its results are not a
frozen comparison. Editing the project, or syncing it to the remote, while a measurement runs causes this; resubmit once the sources are stable.
