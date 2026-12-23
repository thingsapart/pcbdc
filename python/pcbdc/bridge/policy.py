# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Host bridge policy. A job runs as the worker account, with no sandbox.

Parts:
1. Local queue and allowed projects
2. Optional Ed25519 signatures and a host-only record of accepted jobs
3. Process environment and resource limits
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sys
from pathlib import Path

# ---- Part 1: queue and project access -------------------------------------------------------------------------


def directory(path: Path, shared: bool = False) -> None:
    path.mkdir(mode=0o770 if shared else 0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'Expected a directory, not a link: {path}')
    if not shared and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError(f'Expected an owner-only directory (0700): {path}. Use --shared only for a trusted share.')


def projects(options, current):
    roots = list(options.allow_project)
    if options.project or not (roots or options.allow_mirrors):
        if not current:
            raise ValueError('Start in a project or specify --allow-project DIR or --allow-mirrors DIR')
        roots.append(current)
    roots = {Path(p).expanduser().resolve(strict=True) for p in roots}
    for root in roots:
        if not (root / 'pcbdc.toml').is_file():
            raise ValueError(f'No pcbdc.toml in allowed project {root}')
    mirrors = None
    if options.allow_mirrors:
        mirrors = Path(options.allow_mirrors).expanduser().absolute()
        directory(mirrors)
        mirrors = mirrors.resolve()
    return roots, mirrors


def check_job(job, roots, mirrors):
    name = job.get('project')
    if not isinstance(name, str) or not Path(name).is_absolute():
        raise ValueError('A job needs an approved project')
    root = Path(name).resolve(strict=True)
    mirror = mirrors and root.parent == mirrors and re.fullmatch(r'job-[0-9a-f]{32}', root.name)
    if (root not in roots and not mirror) or not (root / 'pcbdc.toml').is_file():
        raise ValueError('Project not authorized by this worker')
    if not isinstance(job.get('target'), str) or '\0' in job['target'] or not isinstance(job.get('priority', 0), int):
        raise TypeError('Invalid target or priority')
    for field in ('build', 'exclusive', 'coordinator'):
        if field in job and not isinstance(job[field], bool):
            raise TypeError(f'Invalid {field}')
    for field in ('args', 'after'):
        values = job.get(field, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or '\0' in v for v in values):
            raise ValueError(f'Invalid {field}')
    for identifier in [*job.get('after', []), *([job['parent']] if job.get('parent') is not None else [])]:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', identifier):
            raise ValueError('Invalid job reference')
    start = job.get('not_before')
    if start is not None and (
        not isinstance(start, (int, float)) or not 0 <= start < 253402300800 or not math.isfinite(start)
    ):
        raise ValueError('Invalid start time')
    for field in ('label', 'result'):
        if job.get(field) is not None and not isinstance(job[field], str):
            raise ValueError(f'Invalid {field}')


# ---- Part 2: client keys and signatures -----------------------------------------------------------------------


def ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519 as api
    except ImportError:
        raise ValueError("Bridge signatures require the 'bridge' extra: pip install -e '.[bridge]'") from None
    return api


def public_key(path):
    api = ed25519()
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_public_key(Path(path).expanduser().read_bytes())
    if not isinstance(key, api.Ed25519PublicKey):
        raise TypeError('Expected an Ed25519 public key')
    return key


def fingerprint(key):
    return 'SHA256:' + hashlib.sha256(key.public_bytes_raw()).hexdigest()


def generate(path: Path):
    key = ed25519().Ed25519PrivateKey.generate()
    from cryptography.hazmat.primitives import serialization as fmt

    public = Path(str(path) + '.pub')
    if public.exists() or public.is_symlink():
        raise ValueError(f'Public key already exists: {public}')
    private_bytes = key.private_bytes(fmt.Encoding.PEM, fmt.PrivateFormat.PKCS8, fmt.NoEncryption())
    public_bytes = key.public_key().public_bytes(fmt.Encoding.PEM, fmt.PublicFormat.SubjectPublicKeyInfo)
    for dest, data in ((path, private_bytes), (public, public_bytes)):
        with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
            stream.write(data)
    print(f'Private key: {path}\nCopy only the public key to the worker: {public}\n{fingerprint(key.public_key())}')


def message(job_id, job):
    payload = {k: v for k, v in job.items() if k != 'signature'}
    return json.dumps(['pcbdc.bridge.v1', job_id, payload], sort_keys=True, allow_nan=False).encode()


def sign(job_id, job, path):
    delegated = os.environ.get('BRIDGE_CHILD_KEY')
    if path:
        path = Path(path).expanduser()
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Signing key must be an owner-only regular file (0600)')
        api = ed25519()
        from cryptography.hazmat.primitives import serialization

        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, api.Ed25519PrivateKey):
            raise TypeError('Expected an Ed25519 private key')
    elif delegated:
        key = ed25519().Ed25519PrivateKey.from_private_bytes(bytes.fromhex(delegated))
    else:
        return
    job['signature'] = key.sign(message(job_id, job)).hex()


class Admission:
    """The VM holds the private key. A coordinator gets a fresh key valid only for its own children."""

    def __init__(self, paths):
        self.keys = [public_key(name) for name in paths]
        if self.keys:
            self.receipts = (
                Path(os.environ.get('XDG_STATE_HOME') or '~/.local/state').expanduser() / 'pcbdc' / 'accepted'
            )
            directory(self.receipts)

    def delegate(self, record, env):
        if self.keys and record['job'].get('coordinator'):
            key = ed25519().Ed25519PrivateKey.generate()
            record['child_key'] = key.public_key()
            env['BRIDGE_CHILD_KEY'] = key.private_bytes_raw().hex()

    def verify(self, job_id, job, running):
        if not self.keys:
            if 'signature' in job:
                raise ValueError('Signed submission requires a worker with --require-key')
            return
        from cryptography.exceptions import InvalidSignature

        keys = self.keys
        if job.get('parent'):
            key = running.get(job['parent'], {}).get('child_key')
            keys = [key] if key else []
        payload = message(job_id, job)
        signature = bytes.fromhex(job.get('signature', ''))
        for key in keys:
            try:
                key.verify(signature, payload)
                return
            except InvalidSignature:
                continue
        raise ValueError('Missing or invalid job signature')

    def consume(self, job_id):
        if self.keys:
            # Exclusive creation survives queue cleanup and worker restarts.
            try:
                (self.receipts / job_id).touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                raise ValueError('Job already accepted') from None


# ---- Part 3: environment and per-process limits ---------------------------------------------------------------


ENVIRONMENT = [
    'PATH',
    'HOME',
    'USER',
    'LOGNAME',
    'LANG',
    'LC_ALL',
    'LC_CTYPE',
    'TZ',
    'TMPDIR',
    'TEMP',
    'TMP',
    'SYSTEMROOT',
    'VIRTUAL_ENV',
    'PCBDC_BUILD_DIR',
    'PCBDC_CACHE_DIR',
    'PCBDC_ASSET_PATH',
    'PCBDC_ASSET_STORE',
    'PCBDC_KICAD_CLI',
    'PCBDC_KICAD_PYTHON',
    'PCBDC_NGSPICE',
    'CMAKE_PREFIX_PATH',
    'SDKROOT',
    'MACOSX_DEPLOYMENT_TARGET',
]


def environment(options):
    return {k: os.environ[k] for k in [*ENVIRONMENT, *options.pass_env] if k in os.environ}


def limited(argv, options):
    limits = [options.cpu_seconds, options.file_mb, options.memory_mb]
    if not any(limits):
        return argv
    # Apply limits after spawning, before exec. No Python callbacks between fork and exec.
    return [sys.executable, '-I', str(Path(__file__).resolve()), *map(str, limits), *argv]


def apply_limits():
    import resource

    cpu, file_mb, memory_mb = map(int, sys.argv[1:4])
    for kind, limit in (
        (resource.RLIMIT_CPU, cpu),
        (resource.RLIMIT_FSIZE, file_mb << 20),
        (resource.RLIMIT_AS, memory_mb << 20),
    ):
        if limit:
            hard = resource.getrlimit(kind)[1]
            ceiling = limit if hard == resource.RLIM_INFINITY else min(hard, limit)
            resource.setrlimit(kind, (ceiling, ceiling))
    os.execv(sys.argv[4], sys.argv[4:])


if __name__ == '__main__':
    apply_limits()
