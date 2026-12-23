# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Real interprocess checker bounds and lock release after termination."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CHILD = """from pathlib import Path
import json,sys,time
from pcbdc.check import checker_slot
with checker_slot():
 start=time.monotonic();Path(sys.argv[1]+'.ready').touch()
 time.sleep(float(sys.argv[2]))
 Path(sys.argv[1]).write_text(json.dumps([start,time.monotonic()]))
"""


class CheckerSlotsContracts(unittest.TestCase):
    def test_shared_slot_counts_and_killed_holder_release(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-checker-slots-') as tmp:
            root = Path(tmp)
            script = root / 'child.py'
            script.write_text(CHILD)
            for slots in (1, 2):
                env = dict(
                    os.environ, PCBDC_CHECKER_DIRECTORY=str(root / f'locks-{slots}'), PCBDC_CHECKER_SLOTS=str(slots)
                )
                paths = [root / f'{slots}-{i}.json' for i in range(4)]
                children = [subprocess.Popen([sys.executable, str(script), str(p), '.2'], env=env) for p in paths]
                try:
                    for child in children:
                        self.assertEqual(child.wait(timeout=10), 0)
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.kill()
                            child.wait()
                events = sorted((t, delta) for p in paths for t, delta in zip(json.loads(p.read_text()), (1, -1)))
                count = maximum = 0
                for _, delta in events:
                    count += delta
                    maximum = max(maximum, count)
                self.assertEqual(maximum, slots)
            env = dict(os.environ, PCBDC_CHECKER_DIRECTORY=str(root / 'crash-lock'), PCBDC_CHECKER_SLOTS='1')
            path = root / 'holder.json'
            holder = subprocess.Popen([sys.executable, str(script), str(path), '30'], env=env)
            try:
                end = time.monotonic() + 5
                while not Path(str(path) + '.ready').exists():
                    self.assertLess(time.monotonic(), end)
                    time.sleep(0.02)
                holder.terminate()
                holder.wait(timeout=5)
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait()
            self.assertEqual(
                subprocess.run(
                    [sys.executable, str(script), str(root / 'after.json'), '.01'], env=env, timeout=5
                ).returncode,
                0,
            )
