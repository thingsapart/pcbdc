# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Track weight validation, and bridge children that finish out of order or are cancelled."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pcbdc.search.seeds import validate_weights

ROOT = Path(__file__).resolve().parents[1]


class WeightContracts(unittest.TestCase):
    def test_track_weights_must_be_finite_nonnegative_and_not_all_zero(self):
        for bad in ({'a': 0, 'b': 0}, {'a': -1}, {'a': float('nan')}, {'a': True}):
            with self.assertRaises(ValueError):
                validate_weights(bad)
        validate_weights(dict(smac=0, guided=1))


class RealQueueContract(unittest.TestCase):
    def test_parallel_children_wait_first_and_cancellation(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-dual-') as tmp:
            tmp = Path(tmp)
            project = tmp / 'project'
            shutil.copytree(ROOT / 'tests/project', project)
            (project / 'tools').mkdir()
            (project / 'tools/child.py').write_text("""import json,sys,time
from pathlib import Path
path,delay=sys.argv[1:];start=time.time();time.sleep(float(delay))
Path(path).write_text(json.dumps(dict(start=start,end=time.time())))
""")
            (project / 'tools/parent.py').write_text("""import json,time
from pathlib import Path
from pcbdc.bridge.jobs import Children
c=Children()
a=c.spawn('tools/child.py',['slow.json','8'],no_build=True)
b=c.spawn('tools/child.py',['fast.json','1'],no_build=True)
r=c.wait([a,b],return_when='first',check=False)
Path('first.json').write_text(json.dumps(r))
assert any(s['state']=='finished' for s in r['jobs'])
assert any(s['state']=='running' for s in r['jobs'])
c.cancel([a]);c.wait([a],check=False)
Path('done.json').write_text(json.dumps([c.state(a),c.state(b)]))
""")
            queue = tmp / 'queue'
            queue.mkdir(mode=0o700)
            from pcbdc.bridge import bridge

            (queue / 'built.json').write_text(json.dumps(dict(native=bridge.native_fingerprint())))
            env = dict(
                os.environ,
                PCBDC_BRIDGE_DIR=str(queue),
                PYTHONPATH=str(ROOT / 'python'),
                PCBDC_BUILD_DIR=str(ROOT / 'build'),
            )
            env.pop('PCBDC_PROJECT', None)
            cmd = [sys.executable, '-m', 'pcbdc.bridge']
            result = subprocess.run(
                [*cmd, 'submit', '--coordinator', '--no-build', '--project', str(project), 'tools/parent.py'],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            job = result.stdout.splitlines()[0]
            with (tmp / 'worker.log').open('w') as log:
                worker = subprocess.Popen(
                    [
                        *cmd,
                        'serve',
                        '--allow-project',
                        str(project),
                        '--slots',
                        '2',
                        '--once',
                        '--no-notify',
                        '--min-free-gb',
                        '0',
                        '--poll',
                        '.1',
                    ],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                try:
                    worker.wait(timeout=25)
                finally:
                    if worker.poll() is None:
                        worker.kill()
                        worker.wait()
            status = json.loads((queue / 'jobs' / job / 'status.json').read_text())
            self.assertEqual(
                status.get('returncode'),
                0,
                (tmp / 'worker.log').read_text() + str(status) + (queue / 'jobs' / job / 'output.log').read_text(),
            )
            states = json.loads((project / 'done.json').read_text())
            self.assertEqual(states[0]['state'], 'cancelled')
            self.assertEqual(states[1]['state'], 'finished')
            self.assertFalse((project / 'slow.json').exists())
