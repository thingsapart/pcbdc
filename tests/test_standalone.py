# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""External project isolation, retained authoring, and real queued-job contract."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from tests.support import requires_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from pcbdc import At, Board, DesignError, Pin, PowerRail
from pcbdc.compiler import compile_design, write_bundle
from pcbdc.engine import Database
from pcbdc.project import Project


class StandaloneContracts(unittest.TestCase):
    @requires_engine
    def test_external_projects_and_portable_bundle(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-external-') as tmp:
            tmp = Path(tmp)
            projects = []
            for name in ('one', 'two'):
                project = tmp / name
                shutil.copytree(ROOT / 'tests/project', project)
                path = project / 'designs/routing_fixture.py'
                path.write_text(path.read_text().replace("Board('routing_fixture'", f"Board('{name}'"))
                projects.append(project)
            first, _ = compile_design('routing_fixture', project=projects[0])
            second, _ = compile_design('routing_fixture', project=projects[1])
            again, _ = compile_design('routing_fixture', project=projects[0])
            self.assertEqual((first['name'], second['name'], again['name']), ('one', 'two', 'one'))
            self.assertEqual(first['semantic_hash'], again['semantic_hash'])
            write_bundle('routing_fixture', tmp / 'bundle', project=projects[0], shared_assets=False)
            shutil.rmtree(projects[0])
            shutil.move(tmp / 'bundle', tmp / 'relocated')
            with Database(tmp / 'relocated') as database, database.candidate() as candidate:
                self.assertEqual(candidate.report()['pads'], 4)
                self.assertEqual(database.design['name'], 'one')
            with self.assertRaisesRegex(ValueError, 'Board must identify'):
                Project.open(projects[1]).module('../outside')

    def test_original_authoring_checks_and_explicit_unsupported_features(self):
        design = Board('power_contract', 10, 10, layers=2)
        ground = design.net('GND')
        rail = design.net('VCC', PowerRail(3.3, 3.0, 3.6))
        design.part('J1', 'supply', 'Test:Pad', {'1': Pin('1', 'power_out', 3.0, 3.6, 100)}, At(1, 1), 'power').pins(
            **{'1': rail}
        )
        design.part('U1', 'load', 'Test:Pad', {'1': Pin('1', 'power_in', 3.0, 3.6, 150)}, At(5, 5), 'power').pins(
            **{'1': rail}
        )
        with self.assertRaisesRegex(DesignError, 'load budget exceeds'):
            design.check()
        simple = Board('functional_contract', 10, 10, layers=2)
        simple.part('R1', '10k', 'Test:Pad', {'1': Pin('1')}, At(2, 3), 'support').pins(**{'1': None})
        simple.functional_block('power/input', 'R1')
        manifest = simple.to_dict()
        self.assertEqual(manifest['documentation']['functional_blocks']['R1'], 'power/input')
        self.assertEqual(simple.functional_groups, {'power/input': ['R1']})
        with tempfile.TemporaryDirectory(prefix='pcbdc-unsupported-') as tmp:
            project = Path(tmp) / 'project'
            shutil.copytree(ROOT / 'tests/project', project)
            (project / 'designs/unsupported.py').write_text(
                "from .routing_fixture import build as base\ndef build():\n    d=base()\n    d.physical['recipes'].append(dict(net='A'))\n    return d\n"
            )
            with self.assertRaisesRegex(ValueError, 'does not yet support.*recipes'):
                compile_design('unsupported', project=project)

    def test_bridge_executes_external_project_and_records_identity(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-bridge-') as tmp:
            tmp = Path(tmp)
            project = tmp / 'project'
            shutil.copytree(ROOT / 'tests/project', project)
            (project / 'tools').mkdir()
            (project / 'tools/probe.py').write_text(
                "from pathlib import Path\nimport json,os\nimport pcbdc\nfrom pcbdc.project import Project\nfrom pcbdc.bridge import report\nreport('external compile',step=1,total=1)\nPath('probe.json').write_text(json.dumps(dict(project=str(Project.open().root),version=pcbdc.__version__,job=os.environ['BRIDGE_JOB'])))\n"
            )
            env = dict(os.environ, PCBDC_BRIDGE_DIR=str(tmp / 'queue'), PYTHONPATH=str(ROOT / 'python'))
            env.pop('PCBDC_PROJECT', None)
            bridge = [sys.executable, '-m', 'pcbdc.bridge']
            submitted = subprocess.run(
                [*bridge, 'submit', '--no-build', '--project', str(project), 'tools/probe.py'],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            job = submitted.stdout.strip().splitlines()[0]
            with (tmp / 'worker.log').open('w') as log:
                worker = subprocess.Popen(
                    [
                        *bridge,
                        'serve',
                        '--allow-project',
                        str(project),
                        '--slots',
                        '1',
                        '--poll',
                        '.1',
                        '--min-free-gb',
                        '0',
                    ],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
                try:
                    status = {}
                    deadline = time.monotonic() + 20
                    path = tmp / 'queue/jobs' / job / 'status.json'
                    while time.monotonic() < deadline:
                        if path.exists():
                            status = json.loads(path.read_text())
                            if status.get('state') in ('finished', 'failed', 'rejected', 'build-failed'):
                                break
                        if worker.poll() is not None:
                            break
                        time.sleep(0.1)
                    self.assertEqual(status.get('state'), 'finished', (status, (tmp / 'worker.log').read_text()))
                    self.assertEqual(status['project'], str(project.resolve()))
                    from pcbdc.artifacts import source_inventory
                    from pcbdc.project import digest

                    self.assertEqual(status['source_digest'], digest(source_inventory(project)))
                    self.assertIn('project/tools/probe.py', source_inventory(project))
                    result = json.loads((project / 'probe.json').read_text())
                    self.assertEqual(result['project'], str(project.resolve()))
                    self.assertEqual(result['job'], job)
                    self.assertTrue((tmp / 'queue/jobs' / job / 'progress-0.json').exists())
                finally:
                    worker.terminate()
                    try:
                        worker.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        worker.kill()
                        worker.wait()
