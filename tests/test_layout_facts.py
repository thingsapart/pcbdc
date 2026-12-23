# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Three layout faults a legal, connected board can have, each with the case it was found on: a feedback track that joins
the supply on its way to the output capacitor (sense_tap), a battery track under the motion sensor (keep_nets_out), and
open vias under the solder paste of an exposed pad (paste-vias). Then the capacity of a source by mode."""

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from pcbdc.annotations import PowerError, derive
from pcbdc.annotations import findings as netlist_findings
from pcbdc.audits import audit_net_keepouts, audit_sense_taps, open_vias_in_paste
from pcbdc.board import At, Board, DesignError, Outline, Stackup
from pcbdc.check import paste_rows, requirement_verdicts
from pcbdc.export import order_instructions
from pcbdc.functions import Part
from tests.support import requires

MM = 1_000_000
ROOT = Path(__file__).resolve().parents[1]


def nm(*values):
    return [round(v * MM) for v in values]


def board(**parts):
    """parts: {REF: {pad: net name}}, 10 mm apart."""
    b = Board('facts', outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))), stackup=Stackup(4), root='.')
    nets = {name: b.net(name) for name in sorted({n for pads in parts.values() for n in pads.values() if n})}
    for i, (ref, pads) in enumerate(parts.items()):
        numbers = tuple(int(p) for p in pads)
        b.add(Part('X', 'F:X', numbers, untyped=numbers), ref, At(5 + 10 * i, 10), 'x').pins(
            **{p: nets[n] if n else None for p, n in pads.items()}
        )
    return b, nets


def design(b, **more):
    return dict(intent_json=json.dumps(b.intent), components=[], **more)


# ---- sense taps ----


def pad(name, x, y, size=0.6):
    ref, _, number = name.partition('.')
    half = size / 2
    return dict(
        id=name, ref=ref, pad=number, at=nm(x, y), drill=0, layers=[0], box=nm(x - half, y - half, x + half, y + half)
    )


def track(id, *points, width=0.2, layer=0):
    return [dict(id=f'{id}{i}', a=nm(*a), b=nm(*b), width=round(width * MM), layer=layer)
            for i, (a, b) in enumerate(zip(points, points[1:]))]  # fmt: skip


def via(id, x, y):
    return dict(id=id, at=nm(x, y), drill=200_000, diameter=450_000, layers=[0, 1, 2, 3])


PADS = [pad('U1.5', 0, 0), pad('L1.2', 5, 0), pad('C1.1', 10, 0), pad('U2.1', 10, 5)]


def tapped(tracks, vias=(), zones=(), contacts=(), also=(), pads=PADS, within_mm=0.5):
    b, _ = board(U1={'5': 'VOUT'}, L1={'2': 'VOUT'}, C1={'1': 'VOUT'}, U2={'1': 'VOUT'}, R1={'1': 'VOUT'})
    b.sense_tap('U1.5', 'C1.1', also=also, within_mm=within_mm, reason='layout section')
    net = dict(pads=pads, tracks=tracks, vias=list(vias), zones=list(zones), contacts=list(contacts))
    (row,) = audit_sense_taps(design(b), dict(nets=dict(VOUT=net)))
    return row


POWER = [*track('p', (5, 0), (10, 0), width=1.0), *track('q', (10, 0), (10, 5), width=1.0)]


class SenseTap(unittest.TestCase):
    def test_a_track_of_its_own_to_the_capacitor(self):
        row = tapped([*POWER, *track('t', (0, 0), (0, -3), (10, -3), (10, 0))])
        self.assertEqual((row['status'], row['scope']), ('pass', 'U1.5 joins VOUT within 0.5 mm of C1.1'))

    def test_joining_at_the_inductor_or_on_the_way_fails(self):
        for tracks, met in ((track('s', (0, 0), (5, 0)), 'L1.2'), (track('s', (0, 0), (0, 2), (7, 2), (7, 0)), 'L1.2'),
                            (track('s', (0, 0), (0, 4), (10, 4)), 'U2.1')):  # fmt: skip
            row = tapped([*POWER, *tracks])
            self.assertEqual((row['status'], row['reaches']), ('fail', [met]))
        self.assertIn(
            'joins VOUT before C1.1: without the copper within 0.5 mm of that pad it still reaches U2.1', row['scope']
        )

    def test_a_pour_or_a_via_on_the_way_counts(self):
        pour = dict(id='z', layer=0, pieces=[([tuple(nm(*p)) for p in ((4, -4), (12, -4), (12, 6), (4, 6))], [])])
        touching = [['L1.2', 'z'], ['C1.1', 'z'], ['U2.1', 'z']]
        own = track('t', (0, 0), (0, -3), (10, -3), (10, 0))
        self.assertEqual(tapped(own, zones=[pour], contacts=touching)['reaches'], ['L1.2', 'U2.1'])
        below = [*track('a', (0, 0), (0, -3)), *track('b', (0, -3), (10, -3), layer=3), *track('c', (10, -3), (10, 0))]
        vias = [via('v', 0, -3), via('w', 10, -3)]
        self.assertEqual(tapped([*POWER, *below], vias)['status'], 'pass')
        bridge = track('d', (5, -3), (5, 0), layer=3)
        self.assertEqual(
            tapped([*POWER, *below, *bridge], [*vias, via('x', 5, 0)], contacts=[['L1.2', 'x']])['status'], 'fail'
        )

    def test_what_belongs_to_the_sense_line(self):
        pads = [*PADS, pad('R1.1', 0, -3)]
        own = track('t', (0, 0), (0, -3), (10, -3), (10, 0))
        self.assertEqual(tapped([*POWER, *own], pads=pads)['reaches'], ['R1.1'])
        self.assertEqual(tapped([*POWER, *own], pads=pads, also=['R1.1'])['status'], 'pass')

    def test_open_missing_and_refused(self):
        self.assertIn('not joined to C1.1', tapped(POWER)['scope'])
        self.assertEqual(tapped([], pads=PADS[1:])['status'], 'unverified')
        b, _ = board(U1={'5': 'VOUT', '6': 'GND'}, C1={'1': 'VOUT', '2': None})
        for pin, at, kw in (
            ('U1.5', 'U1.6', {}),
            ('U1.5', 'C1.2', {}),
            ('U1.5', 'U1.5', {}),
            ('U1.5', 'C1.1', dict(within_mm=0)),
        ):
            with self.assertRaises(DesignError):
                b.sense_tap(pin, at, reason='t', **kw)


# ---- nets kept out of a region ----


class NetKeepout(unittest.TestCase):
    REGION = dict(
        id='net-keepout:U1',
        points=[tuple(nm(*p)) for p in ((3, 8), (7, 8), (7, 12), (3, 12))],
        layers=[0, 1],
        filled={},
        pads=[],
    )

    def audit(self, tracks=(), vias=(), **region):
        b, _ = board(U1={'1': 'GND'}, J1={'1': 'VBAT', '2': 'SW'})
        b.keep_nets_out('U1', ['VBAT', 'SW'], margin_mm=1, reason='heat and noise')
        segments = {'VBAT': [(*nm(*a), *nm(*b), round(w * MM), layer) for a, b, w, layer in tracks]}
        holes = {'SW': [dict(at=nm(*at), diameter=600_000, drill=300_000) for at in vias]}
        (row,) = audit_net_keepouts(design(b), segments, holes, [dict(self.REGION, **region)])
        return row

    def test_a_track_across_beside_and_on_another_layer(self):
        self.assertEqual(
            self.audit([((0, 10), (10, 10), 1, 0)])['inside']['VBAT']['tracks'], 1
        )  # passes, no end inside
        self.assertIn('VBAT with 1 tracks', self.audit([((0, 7.8), (10, 7.8), 1, 0)])['scope'])  # its edge reaches in
        self.assertEqual(self.audit([((0, 7.5), (10, 7.5), 1, 0), ((0, 10), (10, 10), 1, 3)])['status'], 'pass')

    def test_vias_zones_and_pads(self):
        self.assertEqual(self.audit(vias=[(7.2, 10)])['inside'], {'SW': dict(tracks=0, vias=1, filled_mm2=0)})
        self.assertIn('SW with 2.50 mm2 of zone', self.audit(filled={'SW': 2.5})['scope'])
        self.assertIn('the pad J1.1', self.audit(pads=['J1.1'])['scope'])
        self.assertEqual(self.audit(points=[])['status'], 'unverified')

    def test_what_is_refused(self):
        b, n = board(U1={'1': 'GND'}, J1={'1': 'VBAT'})
        for where, nets, said in (('U1', [n['GND']], 'has pads on GND'), ('U9', ['VBAT'], 'unknown part'), ('U1', [], 'needs nets'),
                                  (((0, 0), (1, 1)), ['VBAT'], 'three points')):  # fmt: skip
            with self.subTest(said), self.assertRaisesRegex(DesignError, said):
                b.keep_nets_out(where, nets, reason='t')
        b.keep_nets_out('U1', ['VBAT'], reason='t').keep_nets_out(((0, 0), (5, 0), (0, 5)), ['VBAT'], reason='t')
        self.assertEqual([r['id'] for r in b.intent['net_keepouts']], ['net-keepout:U1', 'net-keepout:region-1'])


CROSSING = """from pcbdc import Board,Fabrication,Outline,Stackup
from pcbdc.board import At,Pin

def build():
 b=Board('crossing',outline=Outline(((0,0),(30,0),(30,20),(0,20))),stackup=Stackup(2),fabrication=Fabrication())
 b.footprints_from('footprints');n={x:b.net(x) for x in 'ABC'}
 for ref,net,x,y in [('J1','A',1,10),('J2','A',29,10),('J3','B',15,2),('J4','B',15,18),('U1','C',22,10)]:
  b.part(ref,'pad','Interop:Pad',{'1':Pin('1')},At(x,y),'test').pins(**{'1':n[net]})
 KEEP
 return b
"""


@requires('native', 'flatc', 'kicad')
class RoutedAround(unittest.TestCase):
    def route(self, keep, forget=False):
        """The crossing routed and checked. forget: the router is not given the region, only the check is."""
        from pcbdc.check import check_kicad, export_kicad
        from pcbdc.compiler import write_bundle
        from pcbdc.engine import Database
        from pcbdc.project import canonical

        def without(data):
            data = dict(data, exclusions=[dict(e, nets=[2]) for e in data['exclusions']])  # net C, routed nowhere
            data['semantic_hash'] = ''
            return dict(data, semantic_hash=hashlib.sha256(canonical(data).encode()).hexdigest())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'boards').mkdir()
            pads = root / 'assets/footprints/Interop'
            pads.mkdir(parents=True)
            shutil.copy2(ROOT / 'tests/project/designs/assets/fixture/footprints/Interop/Pad.kicad_mod', pads)
            (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
            (root / 'boards/crossing.py').write_text(CROSSING.replace('KEEP', keep))
            write_bundle('crossing', root / 'bundle', project=root, transform=without if forget else None)
            with Database(root / 'bundle') as db, db.candidate() as c:
                result = c.route(seconds=5, expansions=250000, predicates=5000000, seed=1)
                self.assertEqual(result['outcome'], 'complete')
                export_kicad(c, root / 'bundle/crossing.kicad_pcb')
            checked = check_kicad(root / 'bundle/crossing.kicad_pcb')
            return {r['id']: r for r in checked['requirements']}, checked

    def test_one_net_goes_around_and_the_other_across(self):
        rows, checked = self.route("b.keep_nets_out(((12,6),(18,6),(18,14),(12,14)),['A'],reason='t')")
        self.assertEqual((rows['net-keepout:region-1']['status'], checked['missing_connection_records']), ('pass', 0))
        self.assertEqual(checked['physical_errors'], 0)

    def test_around_a_part_and_what_happens_when_the_router_does_not_know(self):
        keep = "b.keep_nets_out('U1',['A'],margin_mm=1,reason='t')"
        self.assertEqual(self.route(keep)[0]['net-keepout:U1']['status'], 'pass')
        row = self.route(keep, forget=True)[0]['net-keepout:U1']
        self.assertEqual(row['status'], 'fail')
        self.assertIn('In the region around U1: A with', row['reason'])


# ---- vias under solder paste ----


class PasteVias(unittest.TestCase):
    def rows(self, offsets, treatment=None):
        """Nine 0.91 mm apertures 1.13 mm apart, as in a QFN-80's exposed pad, and a via at each offset."""
        b, _ = board(U1={'81': 'GND'})
        b.allow_via_in_pad('U1', [81], treatment=treatment)
        square = lambda x, y: [tuple(nm(x + i * 0.455, y + j * 0.455)) for i, j in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        apertures = [dict(ref='U1', points=square(x, y)) for x in (-1.13, 0, 1.13) for y in (-1.13, 0, 1.13)]
        vias = [dict(at=nm(x, y), drill=200_000) for x in offsets for y in offsets]
        found = open_vias_in_paste(design(b), vias, apertures)
        return found, paste_rows(found), b

    def test_vias_at_the_centres_fail_and_between_them_do_not(self):
        found, (row,), _ = self.rows((-1.1, 0, 1.1))
        self.assertEqual((len(found), row['status'], row['cls']), (9, 'fail', 'soft'))
        self.assertIn('9 in the paste of U1; 9 drain solder from the joint', row['reason'])
        self.assertEqual(self.rows((-0.565, 0.565))[:2], ([], []))

    def test_a_stated_treatment_passes_and_goes_into_the_order(self):
        _, (row,), b = self.rows((-1.1, 0, 1.1), 'filled-capped')
        self.assertEqual(row['status'], 'pass')
        self.assertIn(
            'filled and capped (via-in-pad process, IPC-4761 type VII): U1 pad 81', order_instructions(design(b))[0]
        )
        self.assertEqual(order_instructions(design(self.rows((0,))[2])), [])
        with self.assertRaisesRegex(DesignError, 'filled-capped'):
            b.allow_via_in_pad('U1', [81], treatment='tented')

    def test_verdicts_take_the_rows(self):
        found, _, b = self.rows((0,))
        rows = requirement_verdicts(design(b), dict(paste_vias=found, assembly_sides={}), 'x')
        self.assertEqual([r['id'] for r in rows], ['paste-vias'])
        self.assertEqual(paste_rows(None), [])


# ---- the capacity of a source by mode ----


class CapacityByMode(unittest.TestCase):
    def margins(self, capacity, *loads):
        b, _ = board(J1={'1': '5V'}, U1={'1': '5V'}, U2={'1': '5V'})
        b.power_source('J1.1', volts=5, capacity_a=capacity, name='usb')
        for i, amps in enumerate(loads):
            b.power_load(f'U{i + 1}.1', amps)
        b.power_capacity_margin(10, reason='USB port')
        row = next(r for r in netlist_findings(b, derive(b)) if 'capacity' in r['id'])
        return row['status'], {c['mode']: c['margin_percent'] for c in row['evidence']['cases']}, b

    def test_a_board_that_draws_too_much_before_enumeration(self):
        usb = {'before': 0.1, 'enumerated': 0.5}
        self.assertEqual(
            self.margins(usb, {'before': 0.2, 'enumerated': 0.2})[:2], ('fail', {'before': -100.0, 'enumerated': 60.0})
        )
        self.assertEqual(self.margins(0.5, {'before': 0.2, 'enumerated': 0.2})[0], 'pass')  # what one figure hid
        self.assertEqual(self.margins(usb, 0.2)[1], {'before': -100.0, 'enumerated': 60.0})  # loads that name no mode

    def test_modes_have_to_agree(self):
        with self.assertRaisesRegex(PowerError, 'capacity_a is given for before, enumerated, but its loads name run'):
            self.margins({'before': 0.1, 'enumerated': 0.5}, {'run': 0.1})
        for capacity in ({}, {'a': 0}):
            with self.assertRaises(DesignError):
                self.margins(capacity, 0.1)

    def test_one_figure_compiles_as_before(self):
        source = self.margins(0.5, 0.1)[2].intent['power']['sources'][0]
        self.assertEqual(source, dict(pin='J1.1', volts=5.0, capacity_a=0.5, name='usb'))


if __name__ == '__main__':
    unittest.main()
