# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Copper keep-outs that travel with a part, and net ties.

A rule area drawn inside a footprint becomes an exclusion anchored to the part (the router used to ignore it and
KiCad's check then rejected the board); on the bottom side its layers flip with the part. A cell's copper keep-out
is an exclusion anchored to the owner or to a member. A net tie is a part on a net-tie footprint that joins two
nets: out of the BOM and position files, a 0 ohm link for the circuit, refused on a footprint without
net_tie_pad_groups. Compile only: no engine or KiCad."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAD = ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod'

ZONE = """  (zone (net 0) (net_name "") (layers "{layers}") (name "cut") (hatch edge 0.5)
    (connect_pads (clearance 0)) (min_thickness 0.25)
    (keepout (tracks {tracks}) (vias {vias}) (pads allowed) (copperpour not_allowed) (footprints {footprints}))
    (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))
    (polygon (pts (xy -1 -1) (xy 1 -1) (xy 1 1) (xy -1 1))))
"""


def footprint(name, zone='', extra=''):
    text = PAD.read_text().replace('(footprint "Pad"', f'(footprint "{name}"')
    return text.replace('  (pad "1"', zone + extra + '  (pad "1"')


TIE = """(footprint "Tie"
  (version 20240108)
  (generator "test")
  (layer "F.Cu")
  {groups}
  (attr smd)
  (fp_rect (start -0.6 -0.3) (end 0.6 0.3) (stroke (width 0.05) (type default)) (fill none) (layer "F.CrtYd"))
  (fp_poly (pts (xy -0.2 -0.1) (xy 0.2 -0.1) (xy 0.2 0.1) (xy -0.2 0.1)) (stroke (width 0) (type solid)) (fill yes) (layer "F.Cu"))
  (pad "1" smd rect (at -0.35 0) (size 0.3 0.3) (layers "F.Cu"))
  (pad "2" smd rect (at 0.35 0) (size 0.3 0.3) (layers "F.Cu"))
)
"""

BOARD = """from pcbdc.board import Board, At, Pin
from pcbdc.physical import Outline, Stackup, Fabrication

def build():
    b = Board('keep', outline=Outline(((0, 0), (30, 0), (30, 20), (0, 20))), stackup=Stackup(4),
              fabrication=Fabrication())
    b.footprints_from('footprints')
    n = {k: b.net(k) for k in ('A', 'B', 'C', 'FB')}
    one = {'1': Pin('1')}
    b.part('Z1', 'z', 'Interop:Cut', one, At(5, 5), 'm', side='B').pins(**{'1': n['A']})
    b.part('Z2', 'z', 'Interop:Pour', one, At(10, 5), 'm').pins(**{'1': n['B']})
    b.part('Z3', 'z', 'Interop:Place', one, At(15, 5), 'm').pins(**{'1': n['C']})
    b.part('U1', 'u', 'Interop:Pad', one, At(5, 15), 'm').pins(**{'1': n['A']})
    b.part('L1', 'l', 'Interop:Pad', one, At(8, 15), 'm').pins(**{'1': n['B']})
    b.cell('U1', {'L1': (3, 0, 90)}, reason='switching loop',
           copper_keepouts=[(((0, 0), (1, 0), (1, 1)), ('In1.Cu',)),
                            (((0, 0), (2, 0), (2, 1)), ('In1.Cu', 'In2.Cu'), 'L1')])
    b.net_tie('NT1', 'A', 'FB', 'Interop:Tie', At(20, 15), 'm', reason='sense at the capacitor')
    b.part('U2', 'u', 'Interop:Pad', one, At(25, 15), 'm').pins(**{'1': n['FB']})
    return b
"""


class KeepoutsAndTies(unittest.TestCase):
    def compile(self, groups='(net_tie_pad_groups "1, 2")'):
        from pcbdc.compiler import compile_design

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / 'boards').mkdir()
        (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
        fp = root / 'assets/footprints/Interop'
        fp.mkdir(parents=True)
        shutil.copy2(PAD, fp / 'Pad.kicad_mod')
        rule = dict(tracks='not_allowed', vias='not_allowed', footprints='allowed')
        (fp / 'Cut.kicad_mod').write_text(footprint('Cut', ZONE.format(layers='In1.Cu', **rule)))
        (fp / 'Pour.kicad_mod').write_text(
            footprint('Pour', ZONE.format(layers='F.Cu', tracks='allowed', vias='allowed', footprints='allowed'))
        )
        (fp / 'Place.kicad_mod').write_text(
            footprint('Place', ZONE.format(layers='F.Cu', tracks='allowed', vias='allowed', footprints='not_allowed'))
        )
        (fp / 'Tie.kicad_mod').write_text(TIE.format(groups=groups))
        (root / 'boards/keep.py').write_text(BOARD)
        self.addCleanup(self.tmp.cleanup)
        return compile_design('keep', project=root)

    def test_footprint_rule_areas_and_cell_keepouts_are_anchored_exclusions(self):
        design, report = self.compile()
        ci = {c['reference']: i for i, c in enumerate(design['components'])}
        rows = [e for e in design['exclusions'] if e['anchor'] >= 0 and e['kind'] in ('copper', 'component')]
        by = {(e['anchor'], e['kind'], e['layer_mask']) for e in rows}
        # Z1 is on the bottom of a 4-layer board: its In1 rule area becomes In2 (bit 2 of F, In1, In2, B)
        self.assertIn((ci['Z1'], 'copper', 1 << 2), by)
        self.assertIn((ci['Z3'], 'component', 0b1111), by)
        self.assertFalse([e for e in rows if e['anchor'] == ci['Z2']])
        self.assertIn('Z2', json.dumps(report))  # noted: forbids only the pour
        self.assertIn((ci['U1'], 'copper', 1 << 1), by)  # cell keep-out in the owner frame
        self.assertIn((ci['L1'], 'copper', 0b0110), by)  # in the member's frame

    def test_net_tie(self):
        from pcbdc.project import Project

        design, _ = self.compile()
        tie = next(c for c in design['components'] if c['reference'] == 'NT1')
        meta = json.loads(tie['metadata_json'])
        self.assertTrue(meta['exclude_from_bom'] and meta['exclude_from_position_files'])
        nets = {
            design['nets'][p['net']]['name']
            for p in design['pads']
            if p['component'] == design['components'].index(tie)
        }
        self.assertEqual(nets, {'A', 'FB'})
        intent = json.loads(design['intent_json'])
        self.assertEqual(intent['net_ties'][0]['nets'], ['A', 'FB'])
        with Project.open(Path(self.tmp.name)).activate() as project:
            board = project.module('keep').build()
        self.assertEqual(board.circuit.devices['NT1'].kind, 'link')

    def test_net_tie_needs_a_net_tie_footprint(self):
        with self.assertRaisesRegex(ValueError, 'net_tie_pad_groups'):
            self.compile(groups='')


if __name__ == '__main__':
    unittest.main()
