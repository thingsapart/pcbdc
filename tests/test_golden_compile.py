# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Compiler output is pinned: every fixture board compiles to the same design and report as recorded.

A refactor must leave these hashes unchanged. When a change is meant to alter compiled output, regenerate with
PCBDC_UPDATE_GOLDEN=1 and say in the commit which boards changed and why.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / 'tests' / 'project'
GOLDEN = ROOT / 'tests' / 'golden_compile.json'

CHILD = r"""
import hashlib, json, re, sys
from pathlib import Path
from pcbdc.compiler import compile_design
name, project, root, store = sys.argv[1:5]
try:
    data, report = compile_design(name, project=Path(project))
    report.pop('compilation_s', None)  # a timing
    report.pop('toolchain', None)  # version and git revision of this checkout
    # The compiler hashes every source file of the project into the design, so an edit to any fixture would
    # change every board; the semantic hashes cover that too. Everything else they cover is hashed here.
    provenance = json.loads(data['provenance_json'])
    provenance.pop('sources', None)
    data['provenance_json'] = json.dumps(provenance, sort_keys=True)
    data.pop('semantic_hash', None)
    report.pop('semantic_hash', None)
    text = json.dumps([data, report], sort_keys=True, default=str)
    # Provenance names the source line that declared a fact; line numbers move with every edit.
    text = re.sub(r'authored:[^"\\\\]*', 'authored', text)
    # Declarations record '<file>.py:<line>' of the board source line that made them; mask the line the same way.
    text = re.sub(r'([\w.-]+\.py):\d+', r'\1:<line>', text)
    for path, label in ((project, '<project>'), (root, '<root>'), (store, '<store>')):
        text = text.replace(path, label)
    print('sha256:' + hashlib.sha256(text.encode()).hexdigest())
except Exception as error:
    print('error:' + type(error).__name__)
"""


def boards():
    return sorted(p.stem for p in (PROJECT / 'designs').glob('*_fixture.py'))


def compile_hash(name):
    with tempfile.TemporaryDirectory() as store:
        env = dict(os.environ, PYTHONPATH=str(ROOT / 'python'), PCBDC_ASSET_STORE=store, KICAD10_3DMODEL_DIR=store)
        env.pop('PCBDC_PROJECT', None)
        out = subprocess.run(
            [sys.executable, '-c', CHILD, name, str(PROJECT), str(ROOT), store],
            env=env,
            capture_output=True,
            text=True,
        )
    lines = out.stdout.strip().splitlines()
    return lines[-1] if lines else 'crash:' + out.stderr.strip().splitlines()[-1][:80]


class GoldenCompile(unittest.TestCase):
    def test_fixture_boards_compile_to_recorded_output(self):
        current = {name: compile_hash(name) for name in boards()}
        if os.environ.get('PCBDC_UPDATE_GOLDEN'):
            GOLDEN.write_text(json.dumps(current, indent=1, sort_keys=True) + '\n')
        recorded = json.loads(GOLDEN.read_text())
        changed = sorted(n for n in set(current) | set(recorded) if current.get(n) != recorded.get(n))
        self.assertEqual(changed, [], f'compiled output changed for {changed}')


if __name__ == '__main__':
    unittest.main()
