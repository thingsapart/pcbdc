# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a run keeps on disk, and how its inputs are identified.

Identities are SHA-256 digests. `digest(value)` names any JSON value and `file_digest(path)` names a file (both
in pcbdc.project, so that lower layers can use them); `candidate_binding(candidate)` names the exact design and
placement a result belongs to. Reports carry these so that a result can be matched to its inputs later.

The artifact level decides how much a routing run writes. It is read from the environment variable
PCBDC_ARTIFACTS; the levels, smallest first:

  lean     Same pipeline and the same files while a seed runs, written compactly: a check refers to its
           connectivity file instead of embedding it, rows drop native access-proposal geometry, large JSON
           is not indented, identical per-view scenes and published PNGs are hard links. A seed that ends
           checked-complete without stage failures is then pruned to its result (see prune_seed); failed
           and partial seeds keep every diagnostic. The sources are named by digest in report.json and
           copied only for a replay package (keeps_sources).
  stages   Every stage's views and files in full, indented, nothing pruned. Used when the variable is unset.
  planner  stages plus all internal planner geometry and per-sweep exports.
  all      Every stage view, planner and access diagnostic.

    from pcbdc.artifacts import dumps, load_check

    path.write_text(dumps(row))            # compact in lean runs, indented otherwise
    check = load_check(stem + '.check.json')   # always with its full connectivity

Parts
  1. Content identities: candidate_binding
  2. Artifact levels: level, lean, keeps_sources, resolve_level
  3. Compact check rows: dumps, persisted, load_check and the functions behind them
  4. Identical files stored once: link_identical, publish_copy, dedupe_bundles
  5. Pruning a finished seed: should_prune, prune_seed
  6. Source inventory: source_inventory, source_path
  7. Frozen measurement cohorts: load_cohort, reference_entry
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pcbdc.project import digest, file_digest

if TYPE_CHECKING:
    from pcbdc.board import Report
    from pcbdc.engine import Candidate

# ---- Part 1: content identities ----


def candidate_binding(candidate: Candidate) -> Report:
    """What a result belongs to: the board, its compiled design, its rules and the placement."""
    db = candidate.database
    report = candidate.report()
    binding = dict(
        board=db.design['name'],
        design_sha256=db.manifest['sha256'],
        design_json_sha256=db.manifest['json_sha256'],
        rules_sha256=digest(db.design['rules']),
        pose_digest=report['pose_digest'],
    )
    if report.get('packages', {}).get('store_digest'):
        binding['package_store_sha256'] = report['packages']['store_digest']
    if report.get('package_access', {}).get('digest'):
        binding['access_store_sha256'] = report['package_access']['digest']
    return binding


# ---- Part 2: artifact levels ----

ENV = 'PCBDC_ARTIFACTS'

LEVELS = ('lean', 'stages', 'planner', 'all')


def level() -> str:
    """The artifact level of this process; 'stages' when PCBDC_ARTIFACTS is unset or unknown."""
    value = os.environ.get(ENV, 'stages')
    return value if value in LEVELS else 'stages'


def lean() -> bool:
    """Whether this process writes compactly (level 'lean')."""
    return level() == 'lean'


def keeps_sources(artifacts: str, replay: bool) -> bool:
    """Whether a run copies the pcbdc and project sources into its directory: a replay package is made from them."""
    return replay or artifacts != 'lean'


def resolve_level(
    artifacts: str | None = None,
    *,
    all_artifacts: bool = False,
    planner_artifacts: str = 'final',
    default: str = 'lean',
) -> str:
    """One level from the three ways of asking for it; the largest request wins."""
    chosen = artifacts or default
    if chosen not in LEVELS:
        raise ValueError(f'Unknown artifact level {chosen!r}; choose one of {", ".join(LEVELS)}')
    requests = [chosen]
    if all_artifacts:
        requests.append('all')
    if planner_artifacts == 'all':
        requests.append('planner')
    return max(requests, key=LEVELS.index)


# ---- Part 3: compact check rows ----


def dumps(obj: Any) -> str:
    """save() bytes: lean runs write compact rows, and files over 64 KB without indentation
    (about a third of the indented size; read them with jq or json.load). Small files and
    other levels keep the indented form."""
    if lean():
        obj = compact_rows(obj)
        text = json.dumps(obj, separators=(',', ':'))
        return (text if len(text) > 65536 else json.dumps(obj, indent=2)) + '\n'
    return json.dumps(obj, indent=2) + '\n'


def persisted(obj: Any) -> Any:
    """What save() writes: compact in lean runs, unchanged otherwise."""
    return compact_rows(obj) if lean() else obj


def load_check(path: Path | str) -> Report:
    """Read a saved .check.json with its full connectivity (compact or not)."""
    path = Path(path)
    check = json.loads(path.read_text())
    if (check.get('connectivity') or {}).get('detail') == 'summary':
        check['connectivity'] = full_connectivity(check, base=path.parent)
    return check


def full_connectivity(check: Mapping[str, Any], base: Path | str | None = None) -> Report:
    """The check's complete connectivity, reading the referenced file when compacted."""
    connectivity = check.get('connectivity') or {}
    if connectivity.get('detail') != 'summary':
        return connectivity
    path = connectivity_path(check, base)
    if path is None or not path.is_file():
        raise FileNotFoundError(f'Connectivity file for this compact check is missing: {path}')
    if connectivity.get('file_sha256') and file_digest(path) != connectivity['file_sha256']:
        raise ValueError(f'Connectivity file does not match the check: {path}')
    return json.loads(path.read_text())


def is_kicad_check(obj: object) -> bool:
    """An independent KiCad check result with its full connectivity inspection."""
    return (
        isinstance(obj, dict)
        and isinstance(obj.get('raw_report'), str)
        and 'board_sha256' in obj
        and isinstance(obj.get('connectivity'), dict)
        and obj['connectivity'].get('detail') != 'summary'
        and 'copper' in obj['connectivity']
    )


def connectivity_path(check: Mapping[str, Any], base: Path | str | None = None) -> Path | None:
    """The sibling `<stem>.connectivity.json` the check's inspection was read from."""
    candidates = []
    if check.get('raw_report'):
        report = Path(check['raw_report'])
        candidates.append(report.with_name(report.name.removesuffix('.drc.json') + '.connectivity.json'))
    name = (check.get('connectivity') or {}).get('file')
    if base is not None and name:
        candidates.append(Path(base) / name)
    return next((p for p in candidates if p.is_file()), candidates[0] if candidates else None)


def compact_connectivity(connectivity: Mapping[str, Any], path: Path | str | None = None) -> Report:
    """Keep partitions and checker verdicts; copper and the power-model cases stay in
    the connectivity file (and the board). Groups stay: preservation, replay roots and
    checked-link repair read them."""
    out = {k: v for k, v in connectivity.items() if k not in ('copper', 'power')}
    nets = {}
    for group in connectivity.get('groups', []):
        nets[group['net']] = nets.get(group['net'], 0) + 1
    out.update(
        detail='summary',
        copper_items=len(connectivity.get('copper', [])),
        group_count=len(connectivity.get('groups', [])),
        split_nets=sum(1 for n in nets.values() if n > 1),
        extra_partitions=sum(n - 1 for n in nets.values()),
    )
    power = connectivity.get('power')
    if isinstance(power, dict):
        summary = {
            k: power[k] for k in ('status', 'frozen_input_sha256', 'limitations', 'material_model') if k in power
        }
        summary['requirements'] = [
            {k: r[k] for k in ('id', 'status', 'reason') if k in r} for r in power.get('requirements', [])
        ]
        summary['case_count'] = len(power.get('cases', []))
        out['power'] = summary
    if path is not None and Path(path).is_file():
        out.update(file=Path(path).name, file_sha256=file_digest(path))
    out['scope'] = (
        connectivity.get('scope', '') + '; summary: copper and power-model cases in the connectivity file'
    ).lstrip('; ')
    return out


def compact_check(check: Report) -> Report:
    """A KiCad check with its connectivity reduced to the summary; anything else unchanged."""
    if not is_kicad_check(check):
        return check
    result = dict(check)
    result['connectivity'] = compact_connectivity(check['connectivity'], connectivity_path(check))
    return result


def _compact_native(native):
    """Native access-proposal geometry is a render input regenerated from the checkpoint;
    rows keep its count (failures and connectivity stay)."""
    detailed = native.get('detailed')
    if not isinstance(detailed, dict) or not isinstance(detailed.get('access_proposals'), list):
        return native
    detailed = dict(detailed, access_proposal_count=len(detailed['access_proposals']))
    del detailed['access_proposals']
    return dict(native, detailed=detailed)


def compact_rows(obj: Any) -> Any:
    """Copy of obj with every embedded KiCad check compacted (no mutation)."""
    if is_kicad_check(obj):
        obj = compact_check(obj)
    if isinstance(obj, dict) and 'checkpoint' in obj and isinstance(obj.get('native'), dict):
        obj = dict(obj, native=_compact_native(obj['native']))
    if isinstance(obj, dict):
        return {k: compact_rows(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [compact_rows(v) for v in obj]
    return obj


# ---- Part 4: identical files stored once ----


def link_identical(paths: Iterable[Path | str]) -> int:
    """Hard-link byte-identical files to the first one; returns bytes saved."""
    first = None
    saved = 0
    for path in map(Path, paths):
        if not path.is_file():
            continue
        if first is None:
            first, first_digest = path, file_digest(path)
            continue
        if (
            path.stat().st_size == first.stat().st_size
            and not os.path.samefile(path, first)
            and file_digest(path) == first_digest
        ):
            size = path.stat().st_size
            temporary = path.with_name(path.name + '.link')
            os.link(first, temporary)
            os.replace(temporary, path)
            saved += size
    return saved


def publish_copy(source: Path | str, target: Path | str) -> None:
    """A published copy of a run file: a hard link in lean runs, a copy otherwise."""
    source, target = Path(source), Path(target)
    if lean():
        try:
            target.unlink(missing_ok=True)
            os.link(source, target)
            return
        except OSError:
            pass
    shutil.copy2(source, target)


BUNDLE_FILES = (
    'design.json',
    'design.pcir',
    'bundle.json',
    'inventory.json',
    'intent-report.json',
    'pin-map.csv',
    'pin-map.json',
)


def dedupe_bundles(root: Path | str) -> Report:
    """Store identical compiled bundle files once per run (hard links between bundles)."""
    root = Path(root)
    groups = {}
    for bundle in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        for name in BUNDLE_FILES:
            path = bundle / name
            if path.is_file():
                groups.setdefault((name, path.stat().st_size, file_digest(path)), []).append(path)
    saved = 0
    linked = []
    for (name, _, _), paths in sorted(groups.items()):
        if len(paths) > 1:
            saved += link_identical(paths)
            linked.append(dict(file=name, bundles=[p.parent.name for p in paths]))
    return dict(
        linked=linked,
        saved_bytes=saved,
        scope='identical compiled files are hard links; differing bundles (per-seed pin swaps) keep their own copy',
    )


# ---- Part 5: pruning a finished seed ----

PRUNABLE = (
    '.scene.json',
    '.png',
    '.pcst',
    '.pcgr',
    '.iteration.json',
    '.request.json',
    '.export.json',
    '.kicad_pcb',
    '.kicad_pro',
    '.kicad_prl',
    '.check.json',
    '.connectivity.json',
    '.drc.json',
    '.rules.json',
    '.review-evidence.json',
    'allocation.json',
)

RETAINED_DROP = ('.scene.json', '.inspect.request.json')

PROJECT_SUPPORT = ('fp-lib-table', 'assets', 'libraries', 'designs')


def should_prune(case: Mapping[str, Any], current: str | None = None) -> bool:
    """Whether a finished seed may be pruned: lean level, checked complete, no stage failure or error."""
    return (
        (current or level()) == 'lean'
        and case.get('status') == 'checked-complete'
        and bool(case.get('retained'))
        and not case.get('stage_failures')
        and not case.get('error')
    )


def prune_seed(directory: Path | str, case: Report) -> Report:
    """Reduce a checked-complete seed to its result and update its rows to match.

    Kept: case.json, the retained stage's board/project/check/connectivity/DRC/rules/
    request/review evidence, its checkpoint (.pcst) and iteration row, its render PNGs,
    its export report without the pre-fill connectivity, the placement checkpoint, and
    small summaries (plan/access/allocation summaries).
    Removed: per-stage scenes and PNGs, intermediate checkpoints, cached planning grids
    (.pcgr, rebuilt when missing), iteration rows and KiCad hand-off files (request/export), and
    the retained stage's scenes.
    """
    directory = Path(directory)
    retained = case['retained']
    stem = Path(_absolute(retained['checkpoint'])).with_suffix('')
    keep = {_absolute(p) for p in stem.parent.glob(stem.name + '.*') if not p.name.endswith(RETAINED_DROP)}
    keep.update(_absolute(p) for p in (retained.get('render') or {}).get('pngs', []))
    if retained.get('review_evidence'):
        keep.add(_absolute(retained['review_evidence']['path']))
    first = (case.get('iterations') or [None])[0]
    if first and first.get('stage') == 'fresh-source-placement' and first.get('checkpoint'):
        keep.add(_absolute(first['checkpoint']))
    slimmed = _slim_export_report(stem.with_suffix('.export.json'))
    removed, removed_bytes = _remove_stage_files(directory, keep)
    if slimmed:
        removed_bytes += slimmed['saved_bytes']
    removed += _remove_unused_project_support(directory, stem)
    gone = {_absolute(directory / r) for r in removed}
    for row in [*(case.get('iterations') or []), retained, dict(render=case.get('final_render'))]:
        _forget_removed(row, gone)
    return dict(
        level='lean',
        reason='checked-complete seed without stage failures',
        removed_files=len(removed),
        removed_bytes=removed_bytes,
        removed=removed,
        slimmed_export=slimmed,
        kept=sorted(os.path.relpath(p, _absolute(directory)) for p in keep if os.path.exists(p)),
        scope='Rows keep their verdicts; removed checkpoints are flagged checkpoint_pruned '
        'and removed PNGs are dropped from their lists',
    )


def _absolute(value):
    return os.path.abspath(str(value))


def _slim_export_report(export):
    """Replace the export report's pre-fill connectivity by its summary; None when there is nothing to slim.

    The KiCad export report keeps pad positions and coordinate errors (production audits read them); its
    pre-fill connectivity is superseded by the retained check."""
    if not export.is_file():
        return None
    data = json.loads(export.read_text())
    if not (isinstance(data.get('connectivity'), dict) and 'copper' in data['connectivity']):
        return None
    before = export.stat().st_size
    data['connectivity'] = compact_connectivity(data['connectivity'])
    data['connectivity']['scope'] = 'pre-fill export connectivity summary; the retained check is authoritative'
    temporary = export.with_name(export.name + '.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n')
    os.replace(temporary, export)
    return dict(file=export.name, sha256=file_digest(export), saved_bytes=before - export.stat().st_size)


def _remove_stage_files(directory, keep):
    """Delete the prunable files of this seed that are not kept: (relative paths, bytes freed)."""
    removed, removed_bytes = [], 0
    for path in sorted(directory.rglob('*')):
        relative = path.relative_to(directory)
        if relative.parts[0].startswith('round-') or any(part in PROJECT_SUPPORT for part in relative.parts[:-1]):
            continue  # other feedback rounds own their files; asset trees are handled by the next step
        if path.is_symlink() or not path.is_file() or not path.name.endswith(PRUNABLE) or _absolute(path) in keep:
            continue
        info = path.stat()
        removed_bytes += info.st_size if info.st_nlink == 1 else 0
        path.unlink()
        removed.append(relative.as_posix())
    return removed, removed_bytes


def _remove_unused_project_support(directory, stem):
    """Delete library tables and asset trees of folders left without a board, and folders left empty.
    Returns the relative paths removed (folders with a trailing slash)."""
    removed = []
    for folder in sorted(
        (p for p in directory.rglob('*') if p.is_dir() and not p.is_symlink()), key=lambda p: -len(p.parts)
    ):
        if not folder.exists():
            continue
        relative = folder.relative_to(directory)
        if (
            folder == directory
            or relative.parts[0].startswith('round-')
            or any(part in PROJECT_SUPPORT for part in relative.parts)
        ):
            continue
        if folder.resolve() != stem.parent.resolve() and not any(folder.glob('*.kicad_pcb')):
            for name in PROJECT_SUPPORT:
                item = folder / name
                if item.is_symlink() or item.is_file():
                    item.unlink()
                    removed.append((relative / name).as_posix())
                elif item.is_dir():
                    shutil.rmtree(item)
                    removed.append((relative / name).as_posix() + '/')
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    return removed


def _forget_removed(row, gone):
    """Drop removed PNGs from a row's lists and flag a removed checkpoint."""
    if not isinstance(row, dict):
        return
    render = row.get('render')
    if isinstance(render, dict) and render.get('pngs'):
        kept = [p for p in render['pngs'] if _absolute(p) not in gone]
        if len(kept) != len(render['pngs']):
            render['pruned_pngs'] = render.get('pruned_pngs', 0) + len(render['pngs']) - len(kept)
            render['pngs'] = kept
    published = row.get('published_pngs')
    if published:
        kept = [p for p in published if _absolute(p['png']) not in gone]
        if len(kept) != len(published):
            row['published_pngs_pruned'] = row.get('published_pngs_pruned', 0) + len(published) - len(kept)
            row['published_pngs'] = kept
    if row.get('checkpoint') and _absolute(row['checkpoint']) in gone:
        row['checkpoint_pruned'] = True


# ---- Part 6: source inventory ----


def source_inventory(root: Path | str | None = None) -> dict[str, str]:
    """{relative path: digest} of the source files of this tool and, for another project root, of that
    project (its files under the key prefix project/)."""
    from pcbdc.project import ENGINE_ROOT

    root = Path(root or ENGINE_ROOT).resolve()
    paths = {ENGINE_ROOT / 'CMakeLists.txt', ENGINE_ROOT / 'pyproject.toml'}
    for folder in ('native', 'schema', 'python', 'tests', 'benchmarks'):
        paths.update(
            p
            for p in (ENGINE_ROOT / folder).rglob('*')
            if p.is_file()
            and '__pycache__' not in p.parts
            and p.suffix.lower() in ('.py', '.cpp', '.hpp', '.h', '.fbs', '.json', '.toml', '.kicad_mod')
        )
    result = {str(p.relative_to(ENGINE_ROOT)): file_digest(p) for p in sorted(paths)}
    if root != ENGINE_ROOT:
        from pcbdc.project import Project

        project = Project.open(root)
        inputs = [
            root / 'pcbdc.toml',
            *[
                p
                for p in project.designs.rglob('*')
                if p.is_file() and '__pycache__' not in p.parts and p.name != '.DS_Store'
            ],
        ]
        inputs.extend(
            p
            for p in project.assets.rglob('*')
            if p.is_file() and '__pycache__' not in p.parts and p.name != '.DS_Store'
        )
        if project.selections.is_file():
            inputs.append(project.selections)
        inputs.extend(p for p in (root / 'tools').glob('*.py'))
        inputs.extend(p for p in (root / 'benchmarks').rglob('*') if p.is_file() and p.suffix in ('.json', '.toml'))
        if (root / 'pcbdc-lock.json').is_file():
            inputs.append(root / 'pcbdc-lock.json')
        result.update({'project/' + str(p.relative_to(root)): file_digest(p) for p in sorted(inputs)})
    return result


def source_path(root: Path | str, relative: str) -> Path:
    """Resolve a snapshot entry without depending on sibling source trees."""
    from pcbdc.project import ENGINE_ROOT

    root = Path(root).resolve()
    if relative.startswith('project/'):
        return root / relative[len('project/') :]
    return ENGINE_ROOT / relative


# ---- Part 7: frozen measurement cohorts ----


def load_cohort(path: Path | str) -> tuple[Report, str]:
    """Read a frozen measurement cohort (cases of board, seed and variant with their bundles and placement
    snapshots), verify that nothing it names has changed, and return (cohort, digest of the file)."""
    path = Path(path).resolve()
    data = json.loads(path.read_text())
    if data.get('version') != 2 or not data.get('cases'):
        raise ValueError('Expected a version-2 frozen measurement cohort')
    if digest(data['policy']) != data['policy_sha256']:
        raise ValueError('Frozen policy digest changed')
    ids = [(c['board'], c['seed'], c['variant']) for c in data['cases']]
    expected = [tuple(c) for c in data['expected_cases']]
    if len(set(ids)) != len(ids) or set(ids) != set(expected):
        raise ValueError('Frozen cohort is missing or repeats required cases')
    for entry in data['cases']:
        for key in ('bundle', 'state'):
            target = Path(entry[key])
            entry[key] = str(target if target.is_absolute() else path.parent / target)
        verify_entry(entry)
    return data, file_digest(path)


def verify_entry(entry: Mapping[str, Any]) -> None:
    """Raise when the bundle or the placement snapshot of a cohort case differs from what was frozen."""
    bundle = Path(entry['bundle'])
    manifest = json.loads((bundle / 'bundle.json').read_text())
    if (
        manifest['sha256'] != entry['binding']['design_sha256']
        or manifest['json_sha256'] != entry['binding']['design_json_sha256']
    ):
        raise ValueError('Frozen cohort bundle identity changed')
    if file_digest(entry['state']) != entry['state_sha256']:
        raise ValueError('Frozen cohort placement snapshot changed')


def reference_entry(cohort: Mapping[str, Any]) -> Report:
    """The cohort case that global measurements refer to: the declared one, else seed 1 of the base variant."""
    selected = cohort.get('reference_case')
    if selected is not None:
        return next(
            c
            for c in cohort['cases']
            if c['board'] == selected['board'] and c['seed'] == selected['seed'] and c['variant'] == selected['variant']
        )
    return next(c for c in cohort['cases'] if c['seed'] == 1 and c['variant'] == 'base')
