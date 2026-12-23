# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Bridge policy with real temporary projects, jobs and workers.

Parts:
1. Local defaults and explicit VM access
2. Signed jobs, replay protection and child jobs
3. Worker environment and limits
"""

import importlib.util
import json
import shutil
import stat
import unittest
from pathlib import Path

from tests.test_bridge_paths import Environment, make_project, run


class Policy(Environment):
    def setUp(self):
        super().setUp()
        self.project = make_project(self.root / 'proj')
        self.queue = self.root / 'queue'
        self.env.update(XDG_STATE_HOME=str(self.root / 'state'), PCBDC_BRIDGE_DIR=str(self.queue))
        self.env.pop('PCBDC_BRIDGE_SIGN_KEY', None)
        self.script = self.project / 'tools/probe.py'
        self.script.write_text("from pathlib import Path\nPath('ran').touch()\n")

    def call(self, *args, success=True):
        result = run(list(map(str, args)), self.env, cwd=self.project)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout.strip() if success else result.stderr

    def submit(self, *options):
        return self.call('submit', '--no-build', *options, 'tools/probe.py').splitlines()[0]

    def status(self, job):
        return json.loads((self.queue / 'jobs' / job / 'status.json').read_text())

    # ---- Part 1: queue and project selection ----

    def test_project_settings_cannot_select_transport(self):
        with (self.project / 'pcbdc.toml').open('a') as f:
            f.write('\n[bridge]\nremote="unconfigured"\ndir="other"\nremote_command="unused"\n')
        del self.env['PCBDC_BRIDGE_DIR']
        self.submit()
        queue = self.root / 'state/pcbdc/bridge'
        for folder in (queue, queue / 'jobs', queue / 'queue'):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertFalse((self.project / 'other').exists())

    def test_shared_queue_requires_opt_in(self):
        self.queue.mkdir()
        self.queue.chmod(0o750)
        self.assertIn('owner-only', self.call('submit', 'tools/probe.py', success=False))
        job = self.submit('--shared')
        self.serve(self.queue, '--shared', '--project', self.project)
        self.assertEqual(self.status(job)['state'], 'finished')

    def test_different_host_requires_explicit_sharing(self):
        job = self.submit()
        path = self.queue / 'queue' / f'{job}.json'
        path.write_text(json.dumps(dict(json.loads(path.read_text()), submitted_from='other-host.example')))
        self.serve(self.queue, '--project', self.project)
        self.assertEqual(self.status(job)['state'], 'rejected')
        self.assertIn('--shared', self.status(job)['error'])

    def test_wrong_project_rejected(self):
        other = make_project(self.root / 'other')
        job = self.submit()
        self.serve(self.queue, '--allow-project', other)
        self.assertEqual(self.status(job)['state'], 'rejected')
        self.assertFalse((self.project / 'ran').exists())

    # ---- Part 2: signed submissions ----

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'requires bridge extra')
    def test_vm_maps_then_signs(self):
        key = self.root / 'vm.key'
        self.call('keygen', key)
        client = self.root / 'guest'
        client.symlink_to(self.project)
        self.queue.mkdir(mode=0o770)
        (self.queue / 'worker.json').write_text(
            json.dumps({'host': 'host.example', 'maps': [{'client': str(client), 'worker': str(self.project)}]})
        )
        job = self.submit('--shared', '--project', client, '--sign-key', key)
        queued = json.loads((self.queue / 'queue' / f'{job}.json').read_text())
        self.assertEqual(queued['client_project'], str(client))
        self.assertEqual(queued['project'], str(self.project))
        self.serve(self.queue, '--shared', '--allow-project', self.project, '--require-key', str(key) + '.pub')
        self.assertEqual(self.status(job)['state'], 'finished')

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'requires bridge extra')
    def test_keys_tampering_and_replay(self):
        private = self.root / 'client.key'
        public = Path(str(private) + '.pub')
        generated = self.call('keygen', private)
        self.assertEqual(generated.splitlines()[-1], self.call('key-id', public))
        self.call('key-id', private, success=False)
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)
        self.call('keygen', private, success=False)
        approved = ('--project', self.project, '--require-key', public)
        unsigned = self.submit()
        wrong = self.root / 'other.key'
        self.call('keygen', wrong)
        unknown = self.submit('--sign-key', wrong)
        changed = self.submit('--sign-key', private)
        file = self.queue / 'queue' / f'{changed}.json'
        file.write_text(json.dumps(dict(json.loads(file.read_text()), priority=5)))
        valid = self.submit('--sign-key', private)
        pending = self.queue / 'queue' / f'{valid}.json'
        saved = pending.read_bytes()
        self.serve(self.queue, *approved)
        for rejected in (unsigned, changed, unknown):
            self.assertEqual(self.status(rejected)['state'], 'rejected')
        self.assertEqual(self.status(valid)['state'], 'finished')
        shutil.rmtree(self.queue / 'jobs' / valid)
        pending.write_bytes(saved)
        self.serve(self.queue, *approved)
        self.assertEqual(self.status(valid)['state'], 'rejected')
        self.assertIn('already accepted', self.status(valid)['error'])

    @unittest.skipUnless(importlib.util.find_spec('cryptography'), 'requires bridge extra')
    def test_signed_coordinator(self):
        key = self.root / 'vm.key'
        self.call('keygen', key)
        self.script.write_text("""from pcbdc.bridge import Children
c = Children()
c.wait([c.spawn('tools/done.py', no_build=True)], timeout=12)
""")
        (self.project / 'tools/done.py').write_text("from pathlib import Path\nPath('child').touch()")
        parent = self.submit('--coordinator', '--sign-key', key)
        self.serve(self.queue, '--project', self.project, '--require-key', str(key) + '.pub')
        self.assertEqual(self.status(parent)['state'], 'finished')
        self.assertTrue((self.project / 'child').exists())

    # ---- Part 3: process controls ----

    def test_environment_and_limits(self):
        self.env.update(TEST_TOKEN='secret', TEST_ALLOWED='ok')
        self.script.write_text("""import os,resource
assert 'TEST_TOKEN' not in os.environ
assert os.getenv('TEST_ALLOWED')=='ok'
assert resource.getrlimit(resource.RLIMIT_FSIZE)[0]==4*1024**2
assert resource.getrlimit(resource.RLIMIT_CPU)[0]==10
""")
        job = self.submit()
        self.serve(
            self.queue, '--project', self.project, '--pass-env', 'TEST_ALLOWED', '--cpu-seconds', '10', '--file-mb', '4'
        )
        self.assertEqual(self.status(job)['state'], 'finished')

    def test_timeout(self):
        self.script.write_text('import time\ntime.sleep(30)\n')
        job = self.submit()
        self.serve(self.queue, '--project', self.project, '--timeout', '1')
        self.assertEqual(self.status(job)['returncode'], 124)
        self.assertEqual(self.status(job)['state'], 'failed')
