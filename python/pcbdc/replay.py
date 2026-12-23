# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Self-contained, content-addressed replay packages; no run-directory links.

Packages contain executable project/toolchain sources. Inspect unknown packages
before explicitly running them, just as with a source checkout.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time
import zipfile
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pcbdc.board import Report


def _path(value):
    p = PurePosixPath(value)
    if not value or p.is_absolute() or '..' in p.parts or '\\' in value:
        raise ValueError('Package paths must stay relative: ' + str(value))
    return str(p)


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise ValueError('Invalid replay identifier')
    return value


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _validate(manifest):
    if manifest.get('format') != 'pcbdc-replay' or manifest.get('version') != 1:
        raise ValueError('Unsupported replay package')
    for path, entry in manifest['files'].items():
        _path(path)
        if not re.fullmatch('[0-9a-f]{64}', entry['sha256']) or entry['size'] < 0:
            raise ValueError('Invalid replay object')
    contexts = set(manifest['contexts'])
    roots = set(manifest['roots'])
    seen = set()
    for key in contexts | roots:
        _id(key)
    for step in manifest['steps']:
        key = _id(step['id'])
        if key in seen or step['context'] not in contexts:
            raise ValueError('Invalid replay step/context')
        target = step['target']
        if not target.startswith('project-tools/') or not _path(target[14:]).endswith('.py'):
            raise ValueError('Replay target must be a project Python tool')
        for arg in step['args']:
            if isinstance(arg, str):
                if Path(arg).is_absolute():
                    raise ValueError('Use a packaged root or step reference instead of an absolute argument')
                continue
            if not isinstance(arg, dict) or len(arg) != 1:
                raise ValueError('Invalid replay argument')
            kind, value = next(iter(arg.items()))
            if kind == 'output' and value == key:
                continue
            if kind == 'step' and value in seen:
                continue
            if kind == 'root' and value in roots:
                continue
            raise ValueError('Unresolved or cyclic replay input')
        seen.add(key)
    if not seen:
        raise ValueError('Replay package has no steps')


def pack(
    output: Path | str,
    *,
    files: Mapping[str, Path | str | bytes],
    contexts: Mapping[str, Report],
    roots: Mapping[str, Any],
    steps: Sequence[Report],
    provenance: Report | None = None,
) -> Report:
    """files maps package-relative names to source files (links are dereferenced).

    Explicit step/root references replace old run paths. Each context has its
    own frozen project and PCBDC runtime; shared bytes are stored only once.
    """
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(output)
    manifest = dict(
        format='pcbdc-replay',
        version=1,
        contexts=contexts,
        roots=roots,
        steps=steps,
        provenance=provenance or {},
        files={},
        external_requirements=[
            'compatible Python and Pillow',
            'flatc',
            'KiCad CLI and matching pcbnew Python',
            'native library platform dependencies',
        ],
        acceptance='Replay results require their own independent checks; original certificates are not transferred',
    )
    temporary = output.with_name(output.name + '.partial')
    if temporary.exists():
        raise FileExistsError(temporary)
    objects = set()
    try:
        with zipfile.ZipFile(temporary, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for relative, source in sorted(files.items()):
                relative = _path(relative)
                raw = source if isinstance(source, bytes) else Path(source).read_bytes()
                sha = _hash(raw)
                manifest['files'][relative] = dict(sha256=sha, size=len(raw))
                if sha not in objects:
                    archive.writestr('objects/' + sha, raw)
                    objects.add(sha)
            _validate(manifest)
            archive.writestr('manifest.json', json.dumps(manifest, indent=2) + '\n')
        # No replacement of an earlier selected package.
        os.link(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return dict(
        path=str(output),
        sha256=_hash(output.read_bytes()),
        bytes=output.stat().st_size,
        files=len(files),
        unique_objects=len(objects),
        steps=len(steps),
    )


def inspect(package: Path | str, *, verify: bool = True) -> Report:
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        _validate(manifest)
        if verify:
            checked = set()
            for entry in manifest['files'].values():
                sha = entry['sha256']
                if sha in checked:
                    continue
                raw = archive.read('objects/' + sha)
                if len(raw) != entry['size'] or _hash(raw) != sha:
                    raise ValueError('Replay object digest mismatch: ' + sha)
                checked.add(sha)
    return manifest


def unpack(package: Path | str, directory: Path | str) -> Report:
    directory = Path(directory)
    if directory.exists():
        raise FileExistsError(directory)
    manifest = inspect(package)
    directory.mkdir(parents=True)
    with zipfile.ZipFile(package) as archive:
        for relative, entry in manifest['files'].items():
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read('objects/' + entry['sha256']))
        (directory / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return manifest


def outcomes(report: Mapping[str, Any]) -> list[Report]:
    """Small comparison surface; timings, paths and serialized UUIDs can differ."""
    result = []
    for case in report.get('cases', []):
        row = case.get('retained', {})
        check = row.get('check', {})
        result.append(
            dict(
                board=case.get('board'),
                seed=case.get('seed'),
                physical_digest=row.get('physical_digest'),
                opens=check.get('missing_connection_records'),
                physical_errors=check.get('physical_errors'),
                warnings=check.get('warnings'),
                dangling_copper=row.get('dangling_copper'),
            )
        )
    return result


def run(package: Path | str, output: Path | str, *, details: bool = False) -> Report:
    output = Path(output).resolve()
    if output.exists():
        raise FileExistsError(output)
    manifest = unpack(package, output / 'inputs')
    result = dict(
        format='pcbdc-replay-result',
        version=1,
        package_sha256=_hash(Path(package).read_bytes()),
        steps=[],
        acceptance=manifest['acceptance'],
    )
    started = time.perf_counter()
    for step in manifest['steps']:
        key = step['id']
        context = output / 'inputs/contexts' / step['context']
        project = context / 'project'
        engine = context / 'engine'
        destination = output / 'results' / key
        destination.parent.mkdir(parents=True, exist_ok=True)
        args = []
        for value in step['args']:
            if isinstance(value, str):
                args.append(value)
                continue
            kind, reference = next(iter(value.items()))
            args.append(str(output / 'inputs/roots' / reference if kind == 'root' else output / 'results' / reference))
        if details:
            args.extend(step.get('detail_args', []))
        command = [sys.executable, str(project / 'tools' / step['target'][14:]), *args]
        env = dict(
            os.environ,
            PYTHONPATH=os.pathsep.join([str(engine / 'python'), str(project), str(engine)]),
            PCBDC_PROJECT=str(project),
            PCBDC_BUILD_DIR=str(engine / 'build'),
            PCBDC_ASSET_STORE=str(output / 'cache/assets'),
            PCBDC_CACHE_DIR=str(output / 'cache'),
            PCBDC_REPLAY_CAPTURE='0',
            KICAD10_3DMODEL_DIR=str(context / 'models'),
            KISYS3DMOD=str(context / 'models'),
        )
        log = output / (key + '.log')
        tick = time.perf_counter()
        with log.open('w') as stream:
            process = subprocess.run(command, cwd=project, env=env, stdout=stream, stderr=subprocess.STDOUT)
        report_path = destination / 'report.json'
        actual = outcomes(json.loads(report_path.read_text())) if report_path.exists() else []
        expected = step.get('expected')
        status = (
            'failed'
            if process.returncode
            else 'reproduced'
            if expected and actual == expected
            else 'diverged'
            if expected
            else 'uncompared'
        )
        result['steps'].append(
            dict(
                id=key,
                status=status,
                returncode=process.returncode,
                wall_s=time.perf_counter() - tick,
                expected=expected,
                actual=actual,
                report=str(report_path),
                log=str(log),
            )
        )
        result['wall_s'] = time.perf_counter() - started
        (output / 'report.json').write_text(json.dumps(result, indent=2) + '\n')
        if process.returncode:
            break
    return result
