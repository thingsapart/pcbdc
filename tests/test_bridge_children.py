# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Real isolated queues: one-slot joins, concurrent children and tree cancellation."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
from pcbdc.bridge.display import Monitor
from pcbdc.bridge import bridge


class ChildJobContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='pcbdc-children-')
        self.root = Path(self.tmp.name)
        self.project = self.root / 'project'
        shutil.copytree(ROOT / 'tests/project', self.project)
        (self.project / 'tools').mkdir()
        (self.project / 'tools/child.py').write_text("""import json,sys,time
from pathlib import Path
name,seconds,code=sys.argv[1:]
start=time.time();time.sleep(float(seconds))
Path(name+'.json').write_text(json.dumps(dict(start=start,end=time.time())))
raise SystemExit(int(code))
""")
        (self.project / 'tools/parent.py').write_text("""import json,sys
from pathlib import Path
from pcbdc.bridge.jobs import Children
c=Children();mode=sys.argv[1]
if mode=='nested':
    ids=[c.spawn('tools/parent.py',['ok'],coordinator=True,no_build=True,label='Nested parent')]
else:
    seconds='30' if mode in ('cancel','timeout') else '2'
    ids=[c.spawn('tools/child.py',[str(i),seconds,'7' if mode=='fail' and i==0 else '0'],
                 exclusive=mode=='exclusive' and i==0,no_build=True,label='Child '+str(i)) for i in range(2)]
Path('children-'+c.parent+'.json').write_text(json.dumps(ids))
if mode!='orphan':
    result=c.wait(ids,timeout=.3 if mode=='timeout' else 20,check=mode!='timeout')
    Path('result-'+c.parent+'.json').write_text(json.dumps(result))
""")
        self.env = dict(
            os.environ,
            PCBDC_BRIDGE_DIR=str(self.root / 'queue'),
            PYTHONPATH=str(ROOT / 'python'),
            PCBDC_BUILD_DIR=str(ROOT / 'build'),
        )
        self.env.pop('PCBDC_PROJECT', None)
        queue = self.root / 'queue'
        queue.mkdir(mode=0o700)
        (queue / 'built.json').write_text(json.dumps(dict(native=bridge.native_fingerprint())))
        self.command = [sys.executable, '-m', 'pcbdc.bridge']
        self.worker = None

    def tearDown(self):
        if self.worker and self.worker.poll() is None:
            self.worker.terminate()
            try:
                self.worker.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.worker.kill()
                self.worker.wait()
        if hasattr(self, 'log'):
            self.log.close()
        self.tmp.cleanup()

    def submit(self, mode):
        result = subprocess.run(
            [
                *self.command,
                'submit',
                '--coordinator',
                '--no-build',
                '--project',
                str(self.project),
                '--label',
                'Parent',
                'tools/parent.py',
                mode,
            ],
            env=self.env,
            text=True,
            capture_output=True,
            check=True,
        )
        return result.stdout.strip().splitlines()[0]

    def start(self, slots):
        self.log = (self.root / 'worker.log').open('w')
        self.worker = subprocess.Popen(
            [
                *self.command,
                'serve',
                '--allow-project',
                str(self.project),
                '--slots',
                str(slots),
                '--once',
                '--no-notify',
                '--min-free-gb',
                '0',
                '--poll',
                '.1',
            ],
            env=self.env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )

    def state(self, job):
        path = self.root / 'queue/jobs' / job / 'status.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def wait_worker(self, timeout=30):
        self.worker.wait(timeout=timeout)
        self.assertEqual(self.worker.returncode, 0, (self.root / 'worker.log').read_text())

    def child_ids(self, parent):
        return json.loads((self.project / ('children-' + parent + '.json')).read_text())

    def test_single_slot_parent_wait_and_exclusive_child(self):
        parent = self.submit('exclusive')
        self.start(1)
        self.wait_worker()
        self.assertEqual(self.state(parent)['state'], 'finished', (self.root / 'worker.log').read_text())
        ids = self.child_ids(parent)
        self.assertTrue(all(self.state(child)['returncode'] == 0 for child in ids))
        a, b = [json.loads((self.project / (str(i) + '.json')).read_text()) for i in range(2)]
        self.assertGreaterEqual(b['start'], a['end'])
        log = (self.root / 'worker.log').read_text()
        self.assertIn('Awaiting Children', log)
        self.assertIn('no compute slot', log)

    def test_two_children_use_two_slots_while_parent_waits(self):
        parent = self.submit('ok')
        self.start(2)
        self.wait_worker()
        self.assertEqual(self.state(parent)['returncode'], 0, (self.root / 'worker.log').read_text())
        a, b = [json.loads((self.project / (str(i) + '.json')).read_text()) for i in range(2)]
        self.assertLess(max(a['start'], b['start']), min(a['end'], b['end']))
        for child in self.child_ids(parent):
            self.assertEqual(self.state(child)['parent'], parent)

    def test_failure_propagates_and_nested_join_does_not_deadlock(self):
        failed = self.submit('fail')
        nested = self.submit('nested')
        self.start(2)
        self.wait_worker()
        self.assertEqual(self.state(failed)['state'], 'failed')
        self.assertIn('ChildFailed', (self.root / 'queue/jobs' / failed / 'output.log').read_text())
        self.assertEqual(self.state(nested)['state'], 'finished', (self.root / 'worker.log').read_text())

    def test_parent_cancel_stops_running_and_queued_children(self):
        parent = self.submit('cancel')
        self.start(1)
        deadline = time.monotonic() + 15
        while self.state(parent).get('state') != 'waiting-children':
            if time.monotonic() > deadline:
                self.fail((self.root / 'worker.log').read_text())
            time.sleep(0.1)
        subprocess.run([*self.command, 'cancel', parent], env=self.env, check=True, capture_output=True)
        self.wait_worker()
        self.assertEqual(self.state(parent)['state'], 'cancelled')
        self.assertTrue(all(self.state(child)['state'] == 'cancelled' for child in self.child_ids(parent)))

    def test_timeout_cancels_children_and_orphans_cannot_succeed(self):
        timed = self.submit('timeout')
        orphan = self.submit('orphan')
        self.start(1)
        self.wait_worker()
        self.assertEqual(self.state(timed)['state'], 'finished', (self.root / 'worker.log').read_text())
        result = json.loads((self.project / ('result-' + timed + '.json')).read_text())
        self.assertEqual(result['reason'], 'time-budget')
        self.assertTrue(all(self.state(child)['state'] == 'cancelled' for child in self.child_ids(timed)))
        self.assertEqual(self.state(orphan)['state'], 'failed')
        self.assertIn('unfinished children', self.state(orphan)['error'])

    def test_display_groups_parent_and_children_without_changing_card_height(self):
        output = io.StringIO()
        monitor = Monitor(output)
        for job, parent in [('parent', None), ('other', None), ('child', 'parent')]:
            monitor.start(job, dict(target=job, parent=parent), Path('/queue') / job)
            monitor.progress(job, 'waiting-children' if job == 'parent' else 'running', [], 'elapsed 1s')
        self.assertEqual(list(monitor.rows), ['parent', 'child', 'other'])
        self.assertIn('[#1]', monitor.header('child', 'running'))
        self.assertNotIn('✗', monitor.status('waiting-children'))

    def test_checked_search_result_metrics_and_explicit_report(self):
        state = dict(eligible=True, opens=3, physical_errors=0, warnings=16, dangling_copper=0)
        for key in ('best', 'state'):
            self.assertIn('3 opens', '\n'.join(bridge.report_metrics({key: state})))
            self.assertEqual(bridge.report_metrics({key: dict(state, eligible=False)}), [])
        report = self.project / 'result.json'
        report.write_text(json.dumps(dict(state=state)))
        summary = bridge.result_summary(
            dict(project=str(self.project), result='result.json'), dict(run_started_epoch=0), self.root
        )
        self.assertIn('3 opens', '\n'.join(summary))

    def test_search_dispatches_real_child_jobs_and_keeps_checked_incumbent(self):
        (self.project / 'tools/evaluate.py').write_text("""import json,sys
from pathlib import Path
r=json.loads(Path(sys.argv[1]).read_text());d=Path(r['directory']);n=r['action']['parameters']['index']
for name in ('catalog.json','board.kicad_pcb','board.pcst'):(d/name).write_text('{}')
s=dict(directory=str(d),catalog=str(d/'catalog.json'),board=str(d/'board.kicad_pcb'),checkpoint=str(d/'board.pcst'),
 identity=str(n),diversity=str(n),eligible=True,complete=n==1,opens=1-n,partition_gap=1-n,score=[0,1-n,1-n],hard_passes=[])
(d/'result.json').write_text(json.dumps(dict(state=s)))
""")
        (self.project / 'tools/parent.py').write_text("""import sys
from pathlib import Path
from pcbdc.search import Search,Limits,Action
from pcbdc.bridge.jobs import run_bridge_bounded
s=Search(Path('search'),Limits(seconds=20,evaluations=2,beam=1),executor=run_bridge_bounded)
r=s.run(lambda beam,best,seen,rng,index:Action('fresh',dict(index=index)),
        lambda request:[sys.executable,str(Path('tools/evaluate.py').resolve()),str(request)])
assert r['best']['complete']
""")
        parent = self.submit('unused')
        self.start(1)
        self.wait_worker()
        self.assertEqual(self.state(parent)['state'], 'finished', (self.root / 'worker.log').read_text())
        report = json.loads((self.project / 'search/report.json').read_text())
        self.assertEqual(report['best']['opens'], 0)
        self.assertEqual(len(list((self.project / 'search/trials').iterdir())), 1)
        for row in report['ledger']:
            self.assertEqual(self.state(row['bridge_job'])['parent'], parent)
            self.assertEqual(row['bridge_state'], 'finished')
            self.assertIn(str(row['opens']) + ' opens', '\n'.join(self.state(row['bridge_job'])['result_summary']))


if __name__ == '__main__':
    unittest.main()
