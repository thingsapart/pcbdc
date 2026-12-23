# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Queue directory resolution, path maps between client and worker views, and the SSH transport."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pcbdc.bridge import bridge

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = [sys.executable, '-m', 'pcbdc.bridge']
PROBE = """import json,os,sys
from pathlib import Path
Path('probe.json').write_text(json.dumps(dict(project=os.environ['PCBDC_PROJECT'],cwd=os.getcwd(),args=sys.argv[1:])))
out=Path(sys.argv[sys.argv.index('--output')+1]);out.mkdir(exist_ok=True)
(out/'data.txt').write_text('result')
(out/'report.json').write_text(json.dumps({'summary_lines':['probe done'],'opens':0}))
print('probe ran')
"""
SSH = """import json,os,subprocess,sys
with open(os.environ['FAKE_LOG'],'a') as log: log.write(json.dumps(['ssh',*sys.argv[1:]])+'\\n')
args=sys.argv[1:]
if args[0]=='-t': args=args[1:]
env=dict(os.environ,PCBDC_BRIDGE_DIR=os.environ['FAKE_QUEUE'],HOME=os.environ['FAKE_HOME'])
sys.exit(subprocess.run(['sh','-c',' '.join(args[1:])],cwd=os.environ['FAKE_HOME'],env=env).returncode)
"""
RSYNC = """import json,os,subprocess,sys
with open(os.environ['FAKE_LOG'],'a') as log: log.write(json.dumps(['rsync',*sys.argv[1:]])+'\\n')
def local(arg):
    if arg.startswith('me@box:'):
        path=arg[len('me@box:'):]
        return path if path.startswith('/') else os.path.join(os.environ['FAKE_HOME'],path)
    return arg
sys.exit(subprocess.run(['rsync',*map(local,sys.argv[1:])]).returncode)
"""


def make_project(path, bridge_table=''):
    shutil.copytree(ROOT / 'tests/project', path)
    (path / 'tools').mkdir()
    (path / 'tools/probe.py').write_text(PROBE)
    if bridge_table:
        with (path / 'pcbdc.toml').open('a') as stream:
            stream.write('\n[bridge]\n' + bridge_table)
    return path


def run(args, env, **kwargs):
    return subprocess.run([*BRIDGE, *args], env=env, capture_output=True, text=True, timeout=60, **kwargs)


class Environment(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='pcbdc-paths-')
        self.root = Path(self.tmp.name)
        self.env = dict(os.environ, PYTHONPATH=str(ROOT / 'python'))
        for key in ('PCBDC_PROJECT', 'PCBDC_BRIDGE_DIR', 'PCBDC_BRIDGE_PATH_MAP', 'BRIDGE_JOB'):
            self.env.pop(key, None)

    def tearDown(self):
        self.tmp.cleanup()

    def serve(self, queue, *allowed):
        worker = run(['serve', *map(str,allowed), '--dir', str(queue), '--once', '--no-notify', '--min-free-gb', '0', '--poll', '.1'],
                     self.env, cwd=self.root)  # fmt: skip
        self.assertEqual(worker.returncode, 0, worker.stdout + worker.stderr)
        return worker


class QueueDirectory(Environment):
    def resolve(self, **options):
        values = dict(dir=None, project=None, remote=None, local=False, map=None)
        values.update(options)
        return bridge.settings(argparse.Namespace(**values)).dir

    def test_resolution_order(self):
        project = self.root / 'proj'
        project.mkdir()
        (project / 'pcbdc.toml').write_text('[bridge]\ndir = "queue-here"\n')
        clean = {k: v for k, v in os.environ.items() if k not in ('PCBDC_BRIDGE_DIR', 'PCBDC_PROJECT', 'BRIDGE_JOB')}
        with patch.dict(os.environ, clean, clear=True):
            os.environ['XDG_STATE_HOME'] = str(self.root / 'state')
            self.assertEqual(self.resolve(), self.root / 'state/pcbdc/bridge')
            self.assertEqual(self.resolve(project=str(project)), self.root / 'state/pcbdc/bridge')
            os.environ['PCBDC_BRIDGE_DIR'] = str(self.root / 'env-queue')
            self.assertEqual(self.resolve(project=str(project)), self.root / 'env-queue')
            self.assertEqual(self.resolve(project=str(project), dir=str(self.root / 'cli')), self.root / 'cli')
            del os.environ['XDG_STATE_HOME'], os.environ['PCBDC_BRIDGE_DIR']
            self.assertEqual(self.resolve(), Path.home() / '.local/state/pcbdc/bridge')


class PathMaps(Environment):
    def test_longest_prefix_wins(self):
        pairs = [('/home/me', '/Users/me'), ('/home/me/proj', '/Volumes/proj'), ('/home/me/proj', '/ignored')]
        self.assertEqual(bridge.translate('/home/me/proj/out/a', pairs), '/Volumes/proj/out/a')
        self.assertEqual(bridge.translate('/home/me/project', pairs), '/Users/me/project')
        self.assertEqual(bridge.translate('/home/me', pairs), '/Users/me')
        self.assertIsNone(bridge.translate('/home/meow', pairs))
        maps = bridge.parse_maps('/home/me=/Users/me:/home/me/proj=/Volumes/proj', 'test')
        text = bridge.to_client('Report: /Volumes/proj/out/r.json, log /Users/me/x /Users/meow', maps)
        self.assertEqual(text, 'Report: /home/me/proj/out/r.json, log /home/me/x /Users/meow')

    def test_two_views_of_one_project(self):
        real = self.root / 'real'
        real.mkdir()
        (self.root / 'client').symlink_to(real)
        client = self.root / 'client'
        map_line = 'path_map = [{client = "%s", worker = "%s"}]\n' % (client, real)
        make_project(real / 'proj', map_line)
        (real / 'proj/data.txt').write_text('input')
        submitted = run(
            ['submit', '--dir', str(client / 'queue'), '--project', str(client / 'proj'), '--no-build',
             'tools/probe.py', str(client / 'proj/data.txt'), '--output', 'out'],
            self.env,
        )  # fmt: skip
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        job_id = submitted.stdout.split()[0]
        record = json.loads((real / 'queue/queue' / (job_id + '.json')).read_text())
        self.assertEqual((record['project'], record['client_project']), (str(real / 'proj'), str(client / 'proj')))
        self.serve(real / 'queue', '--allow-project', real / 'proj')
        probe = json.loads((real / 'proj/probe.json').read_text())
        self.assertEqual(probe['project'], str(real / 'proj'))
        self.assertEqual(Path(probe['cwd']).resolve(), (real / 'proj').resolve())
        self.assertEqual(probe['args'], [str(real / 'proj/data.txt'), '--output', 'out'])
        client_args = ['--dir', str(client / 'queue'), '--project', str(client / 'proj')]
        shown = run(['show', job_id, *client_args], self.env)
        paths = json.loads(shown.stdout)['paths']
        self.assertEqual(paths['output'], str(client / 'proj/out'))
        self.assertEqual(paths['report'], str(client / 'proj/out/report.json'))
        self.assertEqual(paths['log'], str(client / 'queue/jobs' / job_id / 'output.log'))
        waited = run(['wait', job_id, *client_args], self.env)
        self.assertEqual(waited.returncode, 0, waited.stdout)
        self.assertIn('Report: ' + str(client / 'proj/out/report.json'), waited.stdout)
        status = run(['status', *client_args], self.env).stdout
        self.assertIn('Python', status)
        self.assertIn('worker queue directory: ' + str(real / 'queue'), status)
        self.assertIn('path maps here: %s=%s' % (client, real), status)

    def test_unmapped_project_fails_at_submit(self):
        project = make_project(self.root / 'proj')
        env = dict(self.env, PCBDC_BRIDGE_PATH_MAP='/somewhere/else=/on/worker')
        result = run(['submit', '--dir', str(self.root / 'queue'), '--project', str(project), 'tools/probe.py'], env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Path %s is not mapped' % project, result.stderr)
        self.assertIn('path_map = [{client = "%s"' % project, result.stderr)
        self.assertIn('serve --map', result.stderr)
        self.assertFalse(list((self.root / 'queue').rglob('*.json')))


class SSHTransport(Environment):
    def test_submit_mirrors_then_proxies_and_fetches(self):
        bin_ = self.root / 'bin'
        bin_.mkdir()
        (bin_ / 'ssh.py').write_text(SSH)
        (bin_ / 'rsync.py').write_text(RSYNC)
        home, queue, log = self.root / 'home', self.root / 'remote-queue', self.root / 'calls.jsonl'
        home.mkdir()
        table = 'remote = "me@box"\nremote_dir = "~/jobs"\nremote_command = "%s -m pcbdc"\nexclude = ["custom/"]\n'
        local = make_project(self.root / 'local/proj', table % sys.executable)
        (local / '.env').write_text('private')
        (local / 'client.key').write_text('private')
        for name in ('runs/old.txt', 'custom/skip.txt'):
            (local / name).parent.mkdir()
            (local / name).write_text('stays here')
        env = dict(
            self.env,
            PCBDC_BRIDGE_SSH='%s %s' % (sys.executable, bin_ / 'ssh.py'),
            PCBDC_BRIDGE_RSYNC='%s %s' % (sys.executable, bin_ / 'rsync.py'),
            PCBDC_BRIDGE_REMOTE_COMMAND=sys.executable + ' -m pcbdc',
            PCBDC_BRIDGE_REMOTE_DIR='~/jobs',
            FAKE_HOME=str(home),
            FAKE_QUEUE=str(queue),
            FAKE_LOG=str(log),
        )
        project = ['--project', str(local), '--remote', 'me@box']
        submitted = run(['submit', *project, '--no-build', 'tools/probe.py', '--output', str(local / 'out')], env)
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        job_id = submitted.stdout.split()[0]
        (mirror,) = (home / 'jobs').glob('job-*')
        self.assertTrue((mirror / 'pcbdc.toml').is_file())
        self.assertFalse((mirror / 'runs').exists())
        self.assertFalse((mirror / '.env').exists())
        self.assertFalse((mirror / 'client.key').exists())
        self.assertFalse((mirror / 'custom').exists())
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([call[0] for call in calls], ['ssh', 'rsync', 'ssh'])
        self.assertNotIn('--delete', calls[1])
        for pattern in ('runs/', 'output/', '.git/', 'custom/'):
            self.assertIn(pattern, calls[1][calls[1].index('--exclude') :])
        self.assertIn('submit --local --project jobs/job-', calls[2][-1])
        self.assertIn('-- tools/probe.py --output out', calls[2][-1])
        (mirror / 'retained.txt').write_text('retained')
        again = run(['submit', *project, '--no-build', 'tools/probe.py', '--output', 'out'], env)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(list((home / 'jobs').glob('job-*'))), 2)
        self.assertEqual((mirror / 'retained.txt').read_text(), 'retained')
        self.serve(queue, '--allow-mirrors', home / 'jobs')
        waited = run(['wait', job_id, *project], env)
        self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
        self.assertIn('probe ran', run(['log', job_id, *project], env).stdout)
        self.assertFalse((local / 'out').exists())
        fetched = run(['fetch', job_id, *project], env)
        self.assertEqual(fetched.returncode, 0, fetched.stderr)
        self.assertEqual((local / 'out/data.txt').read_text(), 'result')
        self.assertEqual((local / 'runs/old.txt').read_text(), 'stays here')
        run(['fetch', job_id, *project, 'probe.json'], env)
        self.assertEqual(json.loads((local / 'probe.json').read_text())['project'], str(mirror.resolve()))
        last = [json.loads(line) for line in log.read_text().splitlines()][-1]
        self.assertEqual(last[:2], ['rsync', '-a'])
        self.assertTrue(last[-2].startswith('me@box:') and last[-2].endswith('/probe.json'))


if __name__ == '__main__':
    unittest.main()
