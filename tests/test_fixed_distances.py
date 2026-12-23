# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Distances that fixed geometry decides at compile time (intent.proximity_bounds): pin_proximity and decouple
rows between parts fixed with At(...), parts at their slots in one cell, and parts bound by a hard
relative_placement window. Without tools: hand-computed pad centres, the board side and rotation, rows only where
the bound is certain, the compiled requirement note and `pcbdc check`'s blocking rows. With the engine and KiCad:
the compile-time distance equals the one KiCad measures on the saved board, bottom side and rotations included."""

import json
import math
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc.board import At, Board, InRegion
from pcbdc.cli import blocking_rows, netlist_blocking
from pcbdc.compiler import fixed_distances, geometry_of
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup
from pcbdc.project import Project
from tests.support import requires

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / 'tests' / 'project'
DESIGNS = PROJECT / 'designs'
QUAD = Part('PART-Q', 'Interop:Quad', (1, 2, 3, 4), untyped=(1, 2, 3, 4))  # pads at (+-1, +-1) mm
PAD = Part('PAD', 'Interop:Pad', (1,), untyped=(1,))  # one pad at its origin


def board(name='distances'):
    b = Board(
        name,
        outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))),
        stackup=Stackup(2),
        fabrication=Fabrication(),
        root=DESIGNS,
    )
    b.footprints_from('assets/fixture/footprints')
    n = {net: b.net(net) for net in ('A', 'B', 'C', 'D')}
    return b, n


def quad(b, n, ref, where, side='F'):
    b.add(QUAD, ref, where, 'main', side=side).pins(**{'1': n['A'], '2': n['B'], '3': n['C'], '4': n['D']})


def pad(b, n, ref, where, net='A'):
    b.add(PAD, ref, where, 'main').pins(**{'1': n[net]})


def rows(b):
    return {r['id']: r for r in fixed_distances(b, *geometry_of(b, Project.open(PROJECT)))}


class Fixed(unittest.TestCase):
    def test_both_fixed(self):
        b, n = board()
        pad(b, n, 'J1', At(5, 10))
        pad(b, n, 'J2', At(7, 10))
        b.pin_proximity('near', 'J1.1', 'J2.1', maximum_mm=3, reason='test')
        b.pin_proximity('far', 'J1.1', 'J2.1', maximum_mm=1.5, target_mm=1, reason='test')
        found = rows(b)
        self.assertEqual(found['near']['status'], 'pass')
        self.assertIn('J1.1 to J2.1 is 2.000 mm', found['near']['reason'])
        self.assertIn('decided from fixed geometry', found['near']['reason'])
        self.assertEqual(found['far']['status'], 'fail')
        self.assertIn('cannot be met', found['far']['reason'])
        self.assertEqual(found['far']['evidence']['distance_nm'], [2_000_000, 2_000_000])

    def test_bottom_side_and_rotation(self):
        """U1 on the back at 90 degrees: pad 1 at (-1, -1) is mirrored to (-1, 1), turned to (1, 1): (11, 11) mm.
        C1 on the front at 0 degrees: pad 1 at (10, 13). Distance sqrt(1 + 4) mm."""
        b, n = board()
        quad(b, n, 'U1', At(10, 10, rotation=90), side='B')
        quad(b, n, 'C1', At(11, 14))
        b.pin_proximity('p', 'U1.1', 'C1.1', maximum_mm=2.3, target_mm=1, reason='test')
        b.pin_proximity('q', 'U1.1', 'C1.1', maximum_mm=2.2, target_mm=1, reason='test')
        found = rows(b)
        self.assertAlmostEqual(found['p']['evidence']['distance_nm'][0], math.hypot(1, 2) * 1e6, delta=1)
        self.assertEqual((found['p']['status'], found['q']['status']), ('pass', 'fail'))
        # On the front the same pad lands at (9, 11) instead: sqrt(1 + 4) as well, but pad 2 differs.
        b, n = board()
        quad(b, n, 'U1', At(10, 10, rotation=90))
        quad(b, n, 'C1', At(11, 14))
        b.pin_proximity('p', 'U1.2', 'C1.1', maximum_mm=5, reason='test')  # pad 2 (1, -1) -> (-1, -1): (9, 9)
        self.assertAlmostEqual(rows(b)['p']['evidence']['distance_nm'][0], math.hypot(1, 4) * 1e6, delta=1)

    def test_a_free_part_is_left_to_the_saved_board(self):
        b, n = board()
        pad(b, n, 'J1', At(5, 10))
        pad(b, n, 'J2', InRegion((10, 5, 30, 25)))
        b.pin_proximity('p', 'J1.1', 'J2.1', maximum_mm=3, reason='test')
        self.assertEqual(rows(b), {})


class Cells(unittest.TestCase):
    """The cell geometry, exercised with its switch on. It is off by default (`intent.CELLS_DECIDED`) until a
    saved board with the members at their slots has confirmed it."""

    def setUp(self):
        patcher = mock.patch('pcbdc.intent.CELLS_DECIDED', True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_owner_and_members_at_their_slots(self):
        """Owner U1 free; C1 at (4, 0) turned 90: its pad 1 (-1, -1) lands at (3, 1) in U1's frame; U1 pad 2 is
        at (1, -1). C2 at (-4, 0): its pad 2 at (-3, -1). Courtyards are 3.2 mm squares."""
        b, n = board()
        quad(b, n, 'U1', InRegion((5, 5, 35, 25), rotations=(0, 90, 180, 270)))
        quad(b, n, 'C1', InRegion((5, 5, 35, 25)))
        quad(b, n, 'C2', InRegion((5, 5, 35, 25)))
        b.cell('U1', {'C1': (4, 0, 90), 'C2': (-4, 0, 0)}, reason='test')
        b.pin_proximity('owner', 'U1.2', 'C1.1', maximum_mm=3, target_mm=1, reason='test')
        b.pin_proximity('members', 'C1.1', 'C2.2', maximum_mm=4, target_mm=1, reason='test')
        found = rows(b)
        self.assertAlmostEqual(found['owner']['evidence']['distance_nm'][0], math.hypot(2, 2) * 1e6, delta=1)
        self.assertEqual(found['owner']['status'], 'pass')
        self.assertIn('at their slots in the U1 cell', found['owner']['reason'])
        self.assertIn('passes provided the member is placed at its slot', found['owner']['reason'])
        self.assertEqual(found['owner']['evidence']['provided'], 'each cell member is placed at its slot')
        self.assertEqual(found['owner']['evidence']['guard_nm'], 3000)  # the placer's micrometre truncation
        self.assertEqual(found['members']['status'], 'fail')  # (3, 1) to (-3, -1): 6.32 mm
        self.assertAlmostEqual(found['members']['evidence']['distance_nm'][0], math.hypot(6, 2) * 1e6, delta=1)

    def test_fixed_owner_is_exact_and_an_overlapping_cell_decides_nothing(self):
        b, n = board()
        quad(b, n, 'U1', At(10, 10, rotation=270), side='B')
        quad(b, n, 'C1', InRegion((5, 5, 35, 25), rotations=(0, 90, 180, 270)))
        b.cell('U1', {'C1': (4, 0, 90)}, reason='test')
        b.pin_proximity('p', 'U1.2', 'C1.1', maximum_mm=10, reason='test')
        found = rows(b)['p']
        # U1 pad 2 (1, -1): mirrored (1, 1), turned 270 (-1, 1): (9, 11). The slot (4, 0) turned 270 is (0, 4), not
        # mirrored: C1 at (10, 14) at 0 degrees, its pad 1 at (9, 13).
        self.assertEqual(found['evidence']['distance_nm'], [2_000_000, 2_000_000])
        self.assertEqual(found['evidence']['guard_nm'], 10)
        self.assertIn('the fixed U1 cell', found['reason'])
        b, n = board()
        quad(b, n, 'U1', At(10, 10))
        quad(b, n, 'C1', InRegion((5, 5, 35, 25)))
        b.cell('U1', {'C1': (1, 0, 0)}, reason='test')  # overlaps its owner: the slot may be refused
        b.pin_proximity('p', 'U1.2', 'C1.1', maximum_mm=10, reason='test')
        self.assertEqual(rows(b), {})


class Windows(unittest.TestCase):
    def window(self, limit):
        b, n = board()
        pad(b, n, 'J1', At(10, 10))
        pad(b, n, 'J2', InRegion((5, 5, 35, 25)))
        b.relative_placement('w', 'J1', 'J2', dx_mm=(2, 3), dy_mm=0, reason='test')
        b.pin_proximity('p', 'J1.1', 'J2.1', maximum_mm=limit, target_mm=1, reason='test')
        return rows(b).get('p')

    def test_worst_and_best_case_over_the_window(self):
        self.assertEqual(self.window(3.5)['status'], 'pass')  # at most 3 mm (+1 um the saved check allows)
        self.assertIn('2.000..3.001 mm', self.window(3.5)['reason'].replace('1.999', '2.000'))
        self.assertEqual(self.window(1.5)['status'], 'fail')  # at least 2 mm
        self.assertIsNone(self.window(2.5))  # inside the window: the saved board decides

    def test_a_distance_limit_is_judged_as_the_placer_holds_it(self):
        """dx 2..3 mm and at most 3 mm apart: the placer holds dx 2..2.12 mm and dy within +-2.12 mm (the square
        inside the circle), so the pins are at least 2 mm apart, which decides a 1.5 mm limit."""
        b, n = board()
        pad(b, n, 'J1', At(10, 10))
        pad(b, n, 'J2', InRegion((5, 5, 35, 25)))
        b.relative_placement('w', 'J1', 'J2', dx_mm=(2, 3), max_distance_mm=3, reason='test')
        b.pin_proximity('p', 'J1.1', 'J2.1', maximum_mm=1.5, reason='test')
        found = rows(b)['p']
        self.assertEqual(found['status'], 'fail')
        self.assertAlmostEqual(found['evidence']['distance_nm'][0], 2e6, delta=2000)

    def test_rotations_widen_the_bound(self):
        b, n = board()
        pad(b, n, 'J1', At(10, 10))
        quad(b, n, 'U2', InRegion((5, 5, 35, 25), rotations=(0, 90, 180, 270)))
        b.relative_placement('w', 'J1', 'U2', dx_mm=(4, 4), dy_mm=(0, 0), reason='test')
        b.pin_proximity('p', 'J1.1', 'U2.1', maximum_mm=6, reason='test')
        found = rows(b)['p']
        low, high = found['evidence']['distance_nm']
        self.assertAlmostEqual(high, math.hypot(5, 1) * 1e6, delta=2000)  # pad 1 turned towards +x
        self.assertAlmostEqual(low, math.hypot(3, 1) * 1e6, delta=2000)


class Loose(unittest.TestCase):
    """A distance rule between two free parts is only a pull for the placer: pcbdc check says so, as a note."""

    def notes(self, first, second, cell=False):
        from pcbdc.cli import board_notes

        b, n = board()
        quad(b, n, 'U1', first)
        quad(b, n, 'C1', second)
        if cell:
            b.cell('U1', {'C1': (3, 0, 0)}, reason='test')
        b.decouple('U1.1', 'C1', maximum_mm=3, reason='test')
        return board_notes(b)

    def test_only_between_two_free_parts(self):
        free = InRegion((5, 5, 35, 25))
        found = self.notes(free, free)
        self.assertEqual([(f['id'], f['severity']) for f in found], [('decouple:U1.1', 'note')])
        self.assertIn('U1 and C1 are both free: its 3 mm limit is only a pull while placing', found[0]['text'])
        self.assertIn('put C1 in a cell of U1 (board.cell) or fix one of them', found[0]['text'])
        self.assertEqual(self.notes(At(10, 10), free), [])  # a fixed anchor
        self.assertEqual(self.notes(free, free, cell=True), [])  # the cell keeps the slot


class Reported(unittest.TestCase):
    def test_check_blocks_on_a_decided_failure_only(self):
        b, n = board()
        pad(b, n, 'J1', At(5, 10))
        pad(b, n, 'J2', At(9, 10))
        pad(b, n, 'J3', InRegion((10, 5, 30, 25)))
        b.decouple('J1.1', 'J2', maximum_mm=3, reason='datasheet layout')
        b.pin_proximity('free', 'J1.1', 'J3.1', maximum_mm=3, reason='test')
        blocking = netlist_blocking(b, Project.open(PROJECT))
        self.assertEqual([r['id'] for r in blocking], ['decouple:J1.1'])
        self.assertIn('4.000 mm', blocking[0]['reason'])
        requirements = [dict(id='decouple:J1.1', cls='hard', check='pin-proximity')]
        self.assertEqual(blocking_rows(requirements, []), [])  # no compile-time row: the saved board decides
        self.assertEqual(netlist_blocking(b), [])  # without the project no footprint is read

    def test_compiled_design_gives_the_rows_and_compile_reports_them(self):
        """The design does not store the rows (a board's compiled output stays as it was); they follow from it."""
        from pcbdc.cli import compile_blocking
        from pcbdc.compiler import compile_design, decided_distances

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            shutil.copy2(DESIGNS / 'assets/fixture/footprints/Interop/Pad.kicad_mod', assets / 'Pad.kicad_mod')
            (root / 'boards' / 'near.py').write_text(SOURCE.replace('SECOND', '9'))
            design, _ = compile_design('near', project=root)
            (root / 'out').mkdir()
            (root / 'out' / 'design.json').write_text(json.dumps(design))  # what a bundle holds
            self.assertNotIn('annotation_findings', json.loads(design['intent_json']))
            row = decided_distances(design)[0]
            self.assertEqual(
                (row['id'], row['status'], row['evidence']['decided']), ('local', 'fail', 'fixed geometry')
            )
            self.assertIn('the saved board measures the pad centres again', row['evidence']['note'])
            self.assertEqual([r['id'] for r in compile_blocking(root / 'out')], ['local'])


HOST = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,InRegion,Pin

def build():
 b=Board('NAME',outline=Outline(((0,0),(40,0),(40,30),(0,30))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints')
 n={k:b.net(k) for k in 'ABCD'}
 quad={str(i):Pin(str(i)) for i in range(1,5)}
 def put(ref,at,side='F'):
  b.part(ref,'quad','Interop:Quad',quad,at,'local',side=side).pins(**{'1':n['A'],'2':n['B'],'3':n['C'],'4':n['D']})
 put('U1',At(10,10,rotation=90),'B')
 put('U2',At(12,16,rotation=180))
 put('U3',At(28,12,rotation=270),'B')
 put('C3',InRegion((5,5,35,25),rotations=(0,90,180,270)))
 b.cell('U3',{'C3':(4,1,90)},reason='test')
 put('U4',At(20,22,rotation=90))
 put('C4',InRegion((5,5,35,25),rotations=(0,90,180,270)))
 b.cell('U4',{'C4':(4,1,90)},reason='test')
 pairs=[('U1.1','U2.1'),('U1.2','U2.4'),('U3.2','C3.1'),('U3.4','C3.3'),('U1.3','C3.1'),('U4.2','C4.1'),('U4.4','C4.3')]
 for k,(a,z) in enumerate(pairs):
  b.pin_proximity('p%d'%k,a,z,maximum_mm=30,reason='test')
 return b
"""


@requires('flatc', 'native', 'kicad')
class AgainstKiCad(unittest.TestCase):
    def test_compile_time_distances_equal_the_saved_board(self):
        """Placed as `pcbdc place` places (cells attached by cluster placement): fixed parts back and front at right
        angles, a fixed back-side cell and a fixed front-side cell. The distances decided before placement are the
        pad-centre distances KiCad measures on the placed board."""
        import contextlib
        import io

        from pcbdc.check import check_kicad
        from pcbdc.compiler import decided_distances
        from pcbdc.flow import Recipe, place_boards

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            shutil.copy2(DESIGNS / 'assets/fixture/footprints/Interop/Quad.kicad_mod', assets / 'Quad.kicad_mod')
            (root / 'boards' / 'host.py').write_text(HOST.replace('NAME', 'host'))
            printed = io.StringIO()
            with Project.open(root).activate(), contextlib.redirect_stdout(printed):
                place_boards(['host'], [1], Recipe(), root / 'out', board_files=True)  # as `pcbdc place` does
            design = json.loads((root / 'out' / 'bundles' / 'host' / 'design.json').read_text())
            decided = {r['id']: r for r in decided_distances(design)}
            self.assertEqual(sorted(decided), ['p0', 'p1'])  # cell cases are not decided at compile time
            pcb = root / 'out' / 'host' / 'host-placed-seed-1.kicad_pcb'
            measured = {r['id']: r for r in check_kicad(pcb)['connectivity']['pin_proximity']}
            print(
                {
                    id: (row['evidence']['distance_nm'][0], round(measured[id]['distance_nm']))
                    for id, row in decided.items()
                }
            )
            for id, row in decided.items():
                self.assertAlmostEqual(measured[id]['distance_nm'], row['evidence']['distance_nm'][0], delta=2, msg=id)


SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('NAME',outline=Outline(((0,0),(20,0),(20,20),(0,20))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints')
 n=b.net('N')
 b.part('J1','pad','Interop:Pad',{'1':Pin('1')},At(5,10),'local').pins(**{'1':n})
 b.part('J2','pad','Interop:Pad',{'1':Pin('1')},At(SECOND,10,rotation=ROT),'local',side=SIDE).pins(**{'1':n})
 b.pin_proximity('local','J1.1','J2.1',maximum_mm=3,reason='Test exact pad spacing')
 return b
""".replace('ROT', '0').replace('SIDE', "'F'")


if __name__ == '__main__':
    unittest.main()
