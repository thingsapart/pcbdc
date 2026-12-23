# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A hard relative rule places its reference part first.

Board.relative_placement('w', a, b, ...) says where b sits relative to a. The placer used to legalize b before
a, so a free reference then had to fit around a follower that was already down. On the board below, the
follower's best pose (next to its net partner) leaves the reference one blocked pose: with b first the reference
finds no pose; with a first, a takes a free pose and b follows it in its window."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]

BOARD = """from pathlib import Path
from pcbdc.board import Board, At, InRegion, Pin
from pcbdc.physical import Outline, Stackup, Fabrication

def build():
    board = Board('order', outline=Outline(((0, 0), (20, 0), (20, 20), (0, 20))), stackup=Stackup(2),
                  fabrication=Fabrication(), root=Path(__file__).parent)
    board.footprints_from('footprints')
    pad = lambda ref, at, net: board.part(ref, 'terminal', 'Interop:Pad', {'1': Pin('1')}, at, 'test').pins(**{'1': net})
    net_b = board.net('B')
    pad('X', At(10, 10), board.net('X'))                   # occupies the reference's preferred spot
    pad('P', At(10, 17.5), net_b)                          # pulls the follower to (10, 15)
    pad('A', InRegion((4, 10, 16, 10), grid_mm=1.0), board.net('A'))
    pad('B', InRegion((2, 2, 18, 18), grid_mm=1.0), net_b)
    board.relative_placement('w', 'A', 'B', dx_mm=0, dy_mm=5, reason='test')
    return board
"""


@requires('flatc', 'native')
class RelativeOrder(unittest.TestCase):
    def test_the_reference_is_placed_before_its_follower(self):
        from pcbdc import engine, lowering
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database

        with tempfile.TemporaryDirectory(prefix='pcbdc-order-') as temporary:
            root = Path(temporary)
            designs = root / 'designs'
            (designs / 'footprints/Interop').mkdir(parents=True)
            (designs / '__init__.py').touch()
            (designs / 'order.py').write_text(BOARD)
            (root / 'pcbdc.toml').write_text('[project]\nname="order"\ndesigns="designs"\n')
            footprint = ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'
            (designs / 'footprints/Interop/Pad.kicad_mod').write_text(footprint.read_text())
            bundle = root / 'bundle'
            with patch.dict(os.environ, {'PCBDC_PROJECT': str(root)}):
                write_bundle('order', bundle, {}, project=root)
            saved = engine.options.snapshot()
            engine.options.restore(dict(**lowering.placement_options(bundle)))
            try:
                with Database(bundle) as db, db.candidate() as candidate:
                    result = candidate.place_joint(seconds=10, seed=1, starts=1, moves=0)
                    poses = {c['reference']: p.dictionary() for c, p in zip(db.design['components'], candidate.poses())}
            finally:
                engine.options.restore(saved)
        self.assertEqual(result['status'], 'native-legalized', json.dumps(result)[:400])
        a, b = poses['A'], poses['B']
        self.assertEqual((b['x'] - a['x'], b['y'] - a['y']), (0, 5_000_000))   # the window holds
        self.assertNotEqual(a['x'], 10_000_000)                               # not on the occupied spot


if __name__ == '__main__':
    unittest.main()
