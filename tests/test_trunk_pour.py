# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Trunk pours: a regional pour of an explicit-copper net counts as that net's explicit copper where
KiCad actually filled it; whole-layer pours and other nets keep the old contract."""

import os
import shutil
import sys
import tempfile
import types
import unittest
import uuid
from pathlib import Path

from pcbdc.power_audit import ConductorGraph, pour_island_members, trunk_pour_names

MM = 1_000_000
F, B = 0, 31


def box(x1, y1, x2, y2):
    return [(x1 * MM, y1 * MM), (x2 * MM, y1 * MM), (x2 * MM, y2 * MM), (x1 * MM, y2 * MM)]


# Minimal pcbnew stand-ins -------------------------------------------------------------------------
class P:
    def __init__(self, x, y):
        self.x, self.y = x * MM, y * MM


class Key:
    def __init__(self, value):
        self.value = value

    def AsString(self):
        return self.value


class Item:
    def __init__(self, key, net, layers):
        self.m_Uuid, self.net, self.layers = Key(key), net, set(layers)

    def GetNetCode(self):
        return self.net

    def IsOnLayer(self, layer):
        return layer in self.layers


class PAD(Item):
    def __init__(self, key, net, layers, at):
        super().__init__(key, net, layers)
        self.at = P(*at)

    def GetPosition(self):
        return self.at


class PCB_TRACK(Item):
    def __init__(self, key, net, layer, a, b):
        super().__init__(key, net, [layer])
        self.a, self.b, self.layer = P(*a), P(*b), layer

    def GetStart(self):
        return self.a

    def GetEnd(self):
        return self.b

    def GetLayer(self):
        return self.layer


class PCB_VIA(PCB_TRACK):
    def __init__(self, key, net, at):
        super().__init__(key, net, F, at, at)
        self.layers = {F, B}

    def GetPosition(self):
        return self.a


class Chain:
    def __init__(self, points):
        self.points = points

    def PointCount(self):
        return len(self.points)

    def CPoint(self, k):
        return types.SimpleNamespace(x=self.points[k][0], y=self.points[k][1])


class Fill:
    def __init__(self, islands):
        self.islands = islands

    def OutlineCount(self):
        return len(self.islands)

    def Outline(self, i):
        return Chain(self.islands[i])

    def HoleCount(self, i):
        return 0


class Zone:
    def __init__(self, name, net, layer, islands):
        self.name, self.net, self.layer, self.fill = name, net, layer, Fill(islands)

    def GetIsRuleArea(self):
        return False

    def GetZoneName(self):
        return self.name

    def GetNetCode(self):
        return self.net

    def GetPadConnection(self):
        return 'full'

    def IsOnLayer(self, layer):
        return layer == self.layer

    def HasFilledPolysForLayer(self, layer):
        return layer == self.layer

    def GetFilledPolysList(self, layer):
        return self.fill


def fake_pcbnew():
    module = types.ModuleType('pcbnew')
    module.PAD, module.PCB_TRACK, module.PCB_VIA = PAD, PCB_TRACK, PCB_VIA
    module.F_Cu, module.B_Cu, module.ZONE_CONNECTION_FULL = F, B, 'full'
    return module


def worker():
    """kicad_worker runs under KiCad's Python; import it here against the stand-ins."""
    sys.modules.setdefault('pcbnew', fake_pcbnew())
    package = str(Path(__file__).resolve().parents[1] / 'python/pcbdc')
    if package not in sys.path:
        sys.path.insert(0, package)
    import kicad_worker

    return kicad_worker


DESIGN = dict(
    name='trunk',
    layers=[{'name': 'F.Cu'}, {'name': 'B.Cu'}],
    nets=[{'name': 'V:5V', 'require_explicit_copper': True}],
    pads=[{'identity': 'U%d/1' % i, 'net': 0} for i in (1, 2, 3)],
    planes=[{'name': '5v-pour', 'net': 0, 'trunk': True}],
)


class Board:
    """U1 -> via into the pour; U2 -> via into the pour; U3 -> B.Cu track ending in the pour."""

    def __init__(self, islands, name='5v-pour'):
        ident = lambda i: str(uuid.uuid5(uuid.NAMESPACE_URL, 'pcbdc:trunk/U%d/1' % i))
        self.pads = [PAD(ident(1), 7, [F], (0, 0)), PAD(ident(2), 7, [F], (40, 0)), PAD(ident(3), 7, [B], (60, 0))]
        self.tracks = [
            PCB_TRACK('t1', 7, F, (0, 0), (10, 0)),
            PCB_VIA('v1', 7, (10, 0)),
            PCB_TRACK('t2', 7, F, (40, 0), (25, 0)),
            PCB_VIA('v2', 7, (25, 0)),
            PCB_TRACK('t3', 7, B, (60, 0), (28, 1)),
        ]
        links = {('t1', 0), ('t1', 'v1'), ('t2', 1), ('t2', 'v2'), ('t3', 2)}
        self.edges = {}
        objects = {
            **{
                't1': self.tracks[0],
                'v1': self.tracks[1],
                't2': self.tracks[2],
                'v2': self.tracks[3],
                't3': self.tracks[4],
            },
            0: self.pads[0],
            1: self.pads[1],
            2: self.pads[2],
        }
        for a, b in links:
            self.edges.setdefault(id(objects[a]), []).append(objects[b])
            self.edges.setdefault(id(objects[b]), []).append(objects[a])
        self.zones = [Zone(name, 7, B, islands)]

    def GetConnectivity(self):
        edges = self.edges
        return types.SimpleNamespace(
            GetConnectedTracks=lambda i: [o for o in edges.get(id(i), []) if isinstance(o, PCB_TRACK)],
            GetConnectedPads=lambda i: [o for o in edges.get(id(i), []) if isinstance(o, PAD)],
        )

    def GetFootprints(self):
        return [types.SimpleNamespace(Pads=lambda: self.pads)]

    def GetTracks(self):
        return self.tracks

    def Zones(self):
        return self.zones


class TrunkPourAudit(unittest.TestCase):
    def test_island_members_follow_filled_pieces(self):
        pieces = [(box(5, -5, 20, 5), []), (box(22, -5, 30, 5), [box(26, -1, 29, 2)])]
        contacts = [
            ('a', (10 * MM, 0)),
            ('b', (25 * MM, 0)),
            ('c', (27 * MM, 0)),
            ('d', (50 * MM, 0)),
            ('a', (11 * MM, 0)),
        ]
        self.assertEqual(pour_island_members(pieces, contacts), [['a'], ['b']])
        self.assertEqual(trunk_pour_names(DESIGN), {'5v-pour'})
        self.assertEqual(trunk_pour_names({'planes': [{'name': 'gnd'}]}), set())

    def test_explicit_audit_counts_one_filled_trunk_island(self):
        rows = worker().audit_explicit_copper(Board([box(5, -5, 30, 5)]), DESIGN)
        self.assertEqual([r['status'] for r in rows], ['pass'])
        self.assertIn('5v-pour', rows[0]['scope'])

    def test_explicit_audit_rejects_a_pour_split_into_islands(self):
        rows = worker().audit_explicit_copper(Board([box(5, -5, 20, 5), box(22, -5, 30, 5)]), DESIGN)
        self.assertEqual(rows[0]['status'], 'fail')
        self.assertEqual(rows[0]['groups'], [[0], [1, 2]])

    def test_non_trunk_pours_stay_outside_the_explicit_contract(self):
        design = dict(DESIGN, planes=[{'name': '5v-pour', 'net': 0}])
        rows = worker().audit_explicit_copper(Board([box(5, -5, 30, 5)]), design)
        self.assertEqual(rows[0]['status'], 'fail')
        self.assertEqual(len(rows[0]['groups']), 3)
        self.assertEqual(rows[0]['scope'], 'Exact saved KiCad tracks, vias and pads; all pours excluded')

    def test_power_audit_takes_track_ends_only_on_trunk_pours(self):
        board = Board([box(5, -5, 30, 5)])
        g = ConductorGraph.__new__(ConductorGraph)
        g.pcb = fake_pcbnew()
        g.items = {'t3': board.tracks[4], 'v2': board.tracks[3], 'u1': board.pads[0]}
        g.design = DESIGN
        pieces = [(box(5, -5, 30, 5), [])]
        contacts = g.zone_contacts(board.zones[0], B, pieces, True)
        self.assertEqual(sorted(k for k, _ in contacts), ['t3', 'v2'])  # F.Cu pad not on B.Cu; track end at (28, 1)
        g.design = dict(DESIGN, planes=[{'name': '5v-pour', 'net': 0}])
        self.assertEqual([k for k, _ in g.zone_contacts(board.zones[0], B, pieces, True)], ['v2'])


def check_module():
    from pcbdc import check

    return check


class FillDependentNets(unittest.TestCase):
    def test_heat_spreader_nets_may_join_on_the_checked_side_only(self):
        check = check_module()
        compare_connectivity, fill_dependent_nets = check.compare_connectivity, check.fill_dependent_nets
        design = {'planes': [{'net': 1}], 'nets': [{'name': 'V:3V3'}, {'name': 'GND'}, {'name': 'SIG'}]}
        checked_planes = [{'name': 'heat:U_LDO3', 'net': 'V:3V3'}, {'name': 'gnd', 'net': 'GND'}]
        self.assertEqual(fill_dependent_nets(design, {'planes': checked_planes}), [1, 0])
        native = {
            'verified': True,
            'groups': [{'net': 0, 'pads': [0]}, {'net': 0, 'pads': [1]}, {'net': 2, 'pads': [2, 3]}],
        }
        checked = {'planes': checked_planes, 'groups': [{'net': 0, 'pads': [0, 1]}, {'net': 2, 'pads': [2, 3]}]}
        self.assertFalse(compare_connectivity(native, checked, [1])['agree'])
        self.assertTrue(compare_connectivity(native, checked, fill_dependent_nets(design, checked))['agree'])
        # A native claim the checked board does not make is still a disagreement.
        split = {
            'planes': checked_planes,
            'groups': [{'net': 0, 'pads': [0, 1]}, {'net': 2, 'pads': [2]}, {'net': 2, 'pads': [3]}],
        }
        self.assertFalse(compare_connectivity(native, split, fill_dependent_nets(design, split))['agree'])


SOURCE = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin
REGIONAL=True
EXPLICIT=True
def build():
 b=Board('trunk',outline=Outline(((0,0),(30,0),(30,20),(0,20))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints');v=b.net('V5');g=b.net('GND')
 for ref,xy,net in [('A1',(3,3),v),('A2',(27,17),v),('G1',(3,17),g),('G2',(27,3),g)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(*xy),'test').pins(**{'1':net})
 b.plane(v,layer='B.Cu',reserve_layer=False,connection='solid',name='v5-pour',**({'rect':(10,5,20,15)} if REGIONAL else {}))
 b.plane(g,layer='F.Cu',reserve_layer=False,rect=(10,5,20,15))
 b.route_net(v,width_mm=.25,require_explicit_copper=EXPLICIT)
 return b
"""


class CompilerTrunkFlag(unittest.TestCase):
    def compile(self, **flags):
        from pcbdc.compiler import compile_design

        os.environ.setdefault('KICAD10_3DMODEL_DIR', tempfile.gettempdir())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            assets = root / 'assets/footprints/Interop'
            assets.mkdir(parents=True)
            shutil.copy2(
                Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod',
                assets / 'Pad.kicad_mod',
            )
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            source = SOURCE
            for key, value in flags.items():
                source = source.replace('%s=True' % key, '%s=%s' % (key, value))
            (root / 'boards/trunk.py').write_text(source)
            result = compile_design('trunk', project=root)
            return result[0] if isinstance(result, tuple) else result

    def test_regional_pour_of_an_explicit_net_is_a_trunk(self):
        design = self.compile()
        planes = {p['name']: p.get('trunk', False) for p in design['planes']}
        self.assertEqual(planes['v5-pour'], True)
        self.assertEqual([v for k, v in planes.items() if k != 'v5-pour'], [False])  # other net's patch
        self.assertIn('physical-trunk-pours-v1', design['required_capabilities'])
        text = next(
            r['text']
            for r in __import__('json').loads(design['intent_json'])['requirements']
            if r['id'] == 'explicit-copper:V5'
        )
        self.assertIn('trunk pour(s) v5-pour', text)

    def test_whole_layer_or_non_explicit_pours_are_not_trunks(self):
        for flags in ({'REGIONAL': False}, {'EXPLICIT': False}):
            design = self.compile(**flags)
            self.assertFalse(any(p.get('trunk') for p in design['planes']), flags)
            self.assertNotIn('physical-trunk-pours-v1', design['required_capabilities'])


if __name__ == '__main__':
    unittest.main()
