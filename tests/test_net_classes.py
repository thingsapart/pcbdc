# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Critical net classes: the declaration (Annotations.net_class), the measurement on saved copper
(audits.audit_net_classes), the verdict in the KiCad check and the table in summary.md, without pcbnew."""

import json
import unittest

from pcbdc.annotations import NET_CLASS_KINDS
from pcbdc.audits import audit_net_classes
from pcbdc.board import DesignError
from pcbdc.check import requirement_verdicts
from pcbdc.diagnose import critical_net_lines, critical_nets
from tests.test_power_annotations import board

MM = 1_000_000
LAYERS = [dict(name=n) for n in ('F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu')]


def seg(x1, y1, x2, y2, width=0.25, layer=0):
    return (x1 * MM, y1 * MM, x2 * MM, y2 * MM, round(width * MM), layer)


def design_of(b):
    return dict(intent_json=json.dumps(b.intent), layers=LAYERS, components=[])


def declared(*calls):
    b, n = board()
    for call in calls:
        call(b, n)
    return b, n


class Declaration(unittest.TestCase):
    def test_records_limits_and_a_requirement(self):
        b, _ = declared(lambda b, n: b.net_class(
            n['SW'], 'switch_node', max_length_mm=6, max_area_mm2=4.5, max_vias=0, layers=('F.Cu',),
            away_from={n['EN']: 1.0}, reason='datasheet 9.1'))  # fmt: skip
        item = b.intent['critical_nets'][0]
        self.assertEqual(item['net'], 'SW')
        self.assertEqual((item['max_length_nm'], item['max_area_mm2'], item['max_vias']), (6 * MM, 4.5, 0))
        self.assertEqual((item['layers'], item['away_from_nm']), (['F.Cu'], {'EN': MM}))
        row = next(r for r in b.intent['requirements'] if r['id'] == 'net-class:SW')
        self.assertEqual((row['cls'], row['check']), ('hard', 'net-class'))
        self.assertIn('vias <= 0', row['text'])

    def test_rejects_what_it_cannot_check(self):
        cases = (
            dict(kind='wire'),  # unknown kind
            dict(kind='crystal'),  # no limit at all
            dict(kind='crystal', max_vias=-1),
            dict(kind='crystal', max_vias=1.5),
            dict(kind='crystal', max_length_mm=float('nan')),
            dict(kind='crystal', layers=('F.Cu', 'In9.Cu')),
            dict(kind='crystal', layers=()),
            dict(kind='crystal', away_from={'SW': 0}),
            dict(kind='crystal', away_from={'NOPE': 1}),
            dict(kind='crystal', pair='SW'),  # its own partner
        )
        for kwargs in cases:
            with self.subTest(kwargs), self.assertRaises(DesignError):
                b, n = board()
                b.net_class(n['SW'], reason='t', **kwargs)
        with self.assertRaises(DesignError):  # one class per net: a second needs its own id
            declared(lambda b, n: b.net_class(n['SW'], 'switch_node', max_vias=0, reason='t'),
                     lambda b, n: b.net_class(n['SW'], 'switch_node', max_vias=1, reason='t'))  # fmt: skip
        self.assertIn('switch_node', NET_CLASS_KINDS)


    def test_survives_the_compilers_routing_classes(self):
        # The compiler writes routing roles to intent['net_classes'] (compiler.classify_nets); the classes declared
        # here live under their own key, so a board with a clock or a pair keeps them.
        from types import SimpleNamespace

        from pcbdc.compiler import classify_nets

        b, n = declared(lambda b, n: b.net_class(n['SW'], 'switch_node', max_vias=0, reason='datasheet 9.1'))
        ctx = SimpleNamespace(policies={'EN': dict(role='clock')}, net_index={'EN': 0, 'SW': 1}, intent=b.intent)
        classify_nets(ctx)
        self.assertEqual(b.intent['net_classes'], {'EN': dict(role='clock')})
        rows = audit_net_classes(design_of(b), {'SW': [seg(0, 0, 4, 0)]}, {})
        self.assertEqual([(r['net'], r['status']) for r in rows], [('SW', 'pass')])


class Measurement(unittest.TestCase):
    def audit(self, tracks, vias=None, zones=(), **limits):
        b, n = declared(lambda b, n: b.net_class(n['SW'], 'switch_node', reason='t', **limits))
        return audit_net_classes(design_of(b), tracks, vias or {}, zones)[0]

    def test_pass_and_measures(self):
        row = self.audit({'SW': [seg(0, 0, 3, 0, 0.5), seg(3, 0, 3, 1, 0.5)]}, max_length_mm=6, max_vias=0)
        self.assertEqual(row['status'], 'pass')
        self.assertEqual((row['length_nm'], row['vias'], row['used_layers']), (4 * MM, 0, ['F.Cu']))
        self.assertAlmostEqual(row['area_mm2'], 2.0)

    def test_each_limit_fails(self):
        tracks = {'SW': [seg(0, 0, 10, 0, 0.6), seg(10, 0, 12, 0, 0.6, layer=3)], 'EN': [seg(0, 0.8, 5, 0.8, 0.2)]}
        vias = {'SW': [(10 * MM, 0)]}
        for limits, said in (
            (dict(max_length_mm=6), 'length 12.00 mm > 6 mm'),
            (dict(max_area_mm2=5), 'area 7.20 mm2 > 5 mm2'),
            (dict(max_vias=0), '1 vias > 0'),
            (dict(layers=('F.Cu',)), 'copper on B.Cu, outside F.Cu'),
            (dict(away_from={'EN': 1.0}), '0.40 mm from EN < 1 mm'),
            (dict(pair='VOUT'), '1 vias against 0 on VOUT'),
        ):
            with self.subTest(limits):
                row = self.audit(tracks, vias, **limits)
                self.assertEqual(row['status'], 'fail')
                self.assertEqual(row['scope'], said)

    def test_unmeasured_copper_is_unverified_unless_it_already_fails(self):
        zone = [dict(net='SW', layer=0, filled_regions=1)]
        self.assertEqual(self.audit({}, max_vias=0)['status'], 'unverified')  # nothing saved on the net
        row = self.audit({'SW': [seg(0, 0, 1, 0)]}, zones=zone, max_length_mm=6)
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('Filled zone', row['scope'])
        self.assertEqual(self.audit({'SW': [seg(0, 0, 9, 0)]}, zones=zone, max_length_mm=6)['status'], 'fail')
        empty = [dict(net='SW', layer=0, filled_regions=0)]  # a zone that filled nothing holds no copper
        self.assertEqual(self.audit({'SW': [seg(0, 0, 1, 0)]}, zones=empty, max_length_mm=6)['status'], 'pass')
        poured_b = [dict(net='SW', layer=3, filled_regions=2)]  # pour on a layer the class forbids
        row = self.audit({'SW': [seg(0, 0, 1, 0)]}, zones=poured_b, layers=('F.Cu',))
        self.assertEqual((row['status'], row['used_layers']), ('fail', ['F.Cu', 'B.Cu']))


class Verdict(unittest.TestCase):
    def test_check_takes_the_measured_row(self):
        b, n = declared(lambda b, n: b.net_class(n['SW'], 'switch_node', max_vias=0, reason='t'))
        design = design_of(b)
        rows = audit_net_classes(design, {'SW': [seg(0, 0, 4, 0)]}, {'SW': [(0, 0), (4 * MM, 0)]})
        verdicts = requirement_verdicts(design, dict(critical_nets=rows), 'x')
        verdict = next(r for r in verdicts if r['id'] == 'net-class:SW')
        self.assertEqual(verdict['status'], 'fail')
        self.assertIn('2 vias > 0', verdict['reason'])
        self.assertIn('SW: 4.00 mm of track, 1.00 mm2, 2 vias, on F.Cu', verdict['reason'])
        missing = requirement_verdicts(design, {}, 'x')  # a check made before the audit existed
        self.assertEqual(next(r for r in missing if r['id'] == 'net-class:SW')['status'], 'unverified')

    def test_summary_table(self):
        b, n = declared(lambda b, n: b.net_class(n['SW'], 'switch_node', max_vias=0, reason='t'))
        design = design_of(b)
        seeds = []
        for seed, vias in ((1, []), (2, [(0, 0)])):
            rows = audit_net_classes(design, {'SW': [seg(0, 0, 4, 0)]}, {'SW': vias})
            checked = requirement_verdicts(design, dict(critical_nets=rows), 'x')
            case = dict(retained=dict(check=dict(requirements=checked)))
            seeds.append(dict(seed=seed, critical_nets=critical_nets(case)))
        lines = critical_net_lines(seeds)
        self.assertEqual(lines[1], '| Net | Kind | s1 | s2 |')
        self.assertEqual(lines[3], '| SW | switch_node | 4.0 mm, 0 vias: pass | 4.0 mm, 1 vias: fail |')
        self.assertEqual(critical_net_lines([dict(seed=1, critical_nets=[])]), [])


if __name__ == '__main__':
    unittest.main()
