# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The files that also run inside KiCad's own Python must not need a newer Python than KiCad ships, and a worker
that dies under that Python must say why.

`kicad_worker.py` is started under KiCad's interpreter and imports `audits`, `power_audit`, `physical` and
`transmission` by bare name. KiCad bundles its own Python, as old as 3.9 on some platforms, so these five files may
not use anything newer at run time (annotations are fine: they are never evaluated, thanks to `from __future__ import annotations`).
"""

import ast
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1] / 'python' / 'pcbdc'
KICAD_SIDE = ('kicad_worker.py', 'audits.py', 'power_audit.py', 'physical.py', 'transmission.py')
OLDEST = (3, 9)


class KicadSide(unittest.TestCase):
    def test_syntax_is_old_enough(self):
        for name in KICAD_SIDE:
            with self.subTest(file=name):
                ast.parse((PACKAGE / name).read_text(), name, feature_version=OLDEST)

    def test_annotations_are_never_evaluated(self):
        for name in KICAD_SIDE:
            text = (PACKAGE / name).read_text()
            annotated = any(
                isinstance(node, ast.AnnAssign)
                or (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and (node.returns or any(a.annotation for a in node.args.args + node.args.kwonlyargs))
                )
                for node in ast.walk(ast.parse(text))
            )
            with self.subTest(file=name):
                self.assertTrue(not annotated or 'from __future__ import annotations' in text)

    def test_library_use_is_old_enough(self):
        vermin = Path(sys.executable).with_name('vermin')
        if not vermin.is_file():
            self.skipTest('vermin not installed: pip install -e .[dev]')
        paths = [str(PACKAGE / name) for name in KICAD_SIDE]
        target = f'-t={OLDEST[0]}.{OLDEST[1]}-'  # the trailing dash: this version or older
        result = subprocess.run(
            [str(vermin), target, '--no-tips', '--violations', *paths], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stdout[-2000:])

    def test_they_load_by_bare_name_without_the_package(self):
        code = 'import physical, transmission, audits, power_audit'
        result = subprocess.run([sys.executable, '-S', '-c', code], cwd=PACKAGE, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])


if __name__ == '__main__':
    unittest.main()


class WorkerExit(unittest.TestCase):
    def test_exit_message_carries_the_workers_stderr(self):
        from pcbdc.check import KicadWorker

        with tempfile.TemporaryDirectory() as tmp:
            stand_in = Path(tmp) / 'python3'
            stand_in.write_text(
                '#!/bin/sh\n'
                'echo "Traceback (most recent call last):" >&2\n'
                'echo "ModuleNotFoundError: No module named pcbnew" >&2\n'
                'exit 1\n'
            )
            stand_in.chmod(stand_in.stat().st_mode | stat.S_IXUSR)
            with mock.patch.dict(os.environ, {'PCBDC_KICAD_PYTHON': str(stand_in)}):
                with self.assertRaises(RuntimeError) as raised:
                    KicadWorker().call(Path(tmp) / 'request.json', 30)
        message = str(raised.exception)
        self.assertIn('KiCad worker exited', message)
        self.assertIn('PCBDC_KICAD_PYTHON', message)
        self.assertIn('No module named pcbnew', message)
