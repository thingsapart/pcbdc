# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Signals measured end to end (Annotations.signal_path, audits.audit_signal_paths): the declaration through series
parts, the measurement on saved copper with its stubs, the verdict of the KiCad check, the summary table and the
coverage that asks for a path; and declared faults (Annotations.risk)."""

import json
import unittest

from pcbdc import circuit
from pcbdc.annotations import findings
from pcbdc.audits import audit_signal_paths, loose_ends
from pcbdc.board import At, Board, DesignError, Outline, Stackup
from pcbdc.check import requirement_verdicts
from pcbdc.circuit.report import coverage
from pcbdc.diagnose import critical_nets
from pcbdc.functions import Part

MM = 1_000_000
LAYERS = [dict(name=n) for n in ('F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu')]


def seg(x1, y1, x2, y2, width=0.2, layer=0):
    return (x1 * MM, y1 * MM, x2 * MM, y2 * MM, round(width * MM), layer)


def pad(ref, number, net, x, y, size=0.6):
    return dict(component=ref, number=number, net=net, x=x * MM, y=y * MM, w=size * MM, h=size * MM, copper=True)


def usb():
    """U1 (pads 1, 2) through R1 and R2 to the connector J1: DP - R1 - USB_DP, DM - R2 - USB_DM."""
    b = Board('paths', outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))), stackup=Stackup(4), root='.')
    n = {name: b.net(name) for name in ('DP', 'DM', 'USB_DP', 'USB_DM', 'SENSE', 'GND', '3V3')}
    chip = circuit.ic(dict(vdd=circuit.port(3, 'supply'), gnd=circuit.port(4, 'ground')))
    b.add(Part('MCU', 'F:U', (1, 2, 3, 4, 5), untyped=(1, 2, 3, 4, 5), device=chip), 'U1', At(5, 5), 'x').pins(
        **{'1': n['DP'], '2': n['DM'], '3': n['3V3'], '4': n['GND'], '5': n['SENSE']})  # fmt: skip
    header = circuit.connector((1, 2, 3, 4))
    b.add(Part('USB', 'F:J', (1, 2, 3, 4), untyped=(1, 2, 3, 4), device=header), 'J1', At(35, 5), 'x').pins(
        **{'1': n['USB_DP'], '2': n['USB_DM'], '3': n['GND'], '4': n['SENSE']})  # fmt: skip
    for ref, a, z in (('R1', 'DP', 'USB_DP'), ('R2', 'DM', 'USB_DM')):
        b.add(Part('27R', 'F:R', (1, 2), untyped=(1, 2), kind='resistor'), ref, At(10, 5), 'x').pins(
            **{'1': n[z], '2': n[a]})  # fmt: skip
    b.rail(n['3V3'], n['GND'])
    return b, n


def routed(via=False):
    """The copper of usb(): 5 mm + 20 mm per line; via: DM changes layer and back."""
    tracks = dict(DP=[seg(5, 5, 10, 5)], USB_DP=[seg(11, 5, 31, 5)], DM=[seg(5, 7, 10, 7)], USB_DM=[seg(11, 7, 31, 7)])
    pads = [pad(*p) for p in (
        ('U1', '1', 'DP', 5, 5), ('R1', '2', 'DP', 10, 5), ('R1', '1', 'USB_DP', 11, 5), ('J1', '1', 'USB_DP', 31, 5),
        ('U1', '2', 'DM', 5, 7), ('R2', '2', 'DM', 10, 7), ('R2', '1', 'USB_DM', 11, 7), ('J1', '2', 'USB_DM', 31, 7),
    )]  # fmt: skip
    vias = {}
    if via:
        tracks['USB_DM'] = [seg(11, 7, 15, 7), seg(15, 7, 25, 7, layer=3), seg(25, 7, 31, 7)]
        vias['USB_DM'] = [(15 * MM, 7 * MM), (25 * MM, 7 * MM)]
    return tracks, vias, pads


def audit(b, tracks, vias, pads, zones=()):
    design = dict(intent_json=json.dumps(b.intent), layers=LAYERS, components=[])
    return design, {r['name']: r for r in audit_signal_paths(design, tracks, vias, pads, zones)}


class Declaration(unittest.TestCase):
    def test_nets_joints_and_rows(self):
        b, _ = usb()
        b.signal_path('dp', 'U1.1', 'J1.1', through='R1', max_length_mm=30, max_vias=2, source_within_mm=3, reason='t')
        item = b.intent['signal_paths'][0]
        self.assertEqual((item['nets'], item['through']), (['DP', 'USB_DP'], ['R1']))
        near = b.intent['pin_proximity'][0]  # the end of the resistor on the driver's net, whatever its number
        self.assertEqual((near['id'], near['a'], near['b'], near['maximum_nm']),
                         ('signal-path:dp:source', 'U1.1', 'R1.2', 3 * MM))  # fmt: skip
        checks = {r['id']: (r['cls'], r['check']) for r in b.intent['requirements']}
        self.assertEqual(checks['signal-path:dp'], ('hard', 'signal-path'))
        self.assertEqual(checks['signal-path:dp:source'], ('hard', 'pin-proximity'))
        self.assertEqual(b.placement_intent['relationships'][-1]['kind'], 'terminates')
        b.signal_path('dp-in', 'J1.1', 'U1.1', through=['R1'], sink_within_mm=2, reason='t')
        near = b.intent['pin_proximity'][1]
        self.assertEqual((near['id'], near['a'], near['b']), ('signal-path:dp-in:sink', 'U1.1', 'R1.2'))

    def test_a_path_that_is_not_one_is_refused(self):
        b, _ = usb()
        ok = dict(through=['R1'], max_vias=2, reason='t')
        for name, a, z, kwargs, said in (
            ('x', 'U1.1', 'J1.1', dict(ok, through=[]), 'name every series part'),  # what diff_pair alone overlooks
            ('x', 'U1.1', 'J1.1', dict(ok, through=['R2']), 'R2 is on DM, USB_DM'),
            ('x', 'U1.1', 'J1.1', dict(ok, through=['J1']), 'a series part joins DP'),
            ('x', 'U1.1', 'J1.1', dict(ok, through=['R9']), 'unknown part R9'),
            ('x', 'U1.9', 'J1.1', ok, 'known REF.PIN'),
            ('x', 'U1.1', 'J1.1', dict(through=['R1'], reason='t'), 'at least one limit'),
            ('x', 'U1.1', 'J1.1', dict(ok, max_vias=1.5), 'integer'),
            ('x', 'U1.1', 'J1.1', dict(ok, pair='dm'), 'before the one that names it'),
            ('x', 'U1.1', 'J1.1', dict(ok, max_skew_mm=1), 'needs pair='),
            ('x', 'U1.5', 'J1.4', dict(max_vias=1, source_within_mm=1, reason='t'), 'a part of through='),
        ):
            with self.subTest(said), self.assertRaisesRegex(DesignError, said):
                b.signal_path(name, a, z, **kwargs)
        self.assertNotIn('signal_paths', b.intent)


class Measurement(unittest.TestCase):
    def paths(self, **limits):
        b, _ = usb()
        b.signal_path('dp', 'U1.1', 'J1.1', through='R1', max_length_mm=30, reason='t')
        b.signal_path('dm', 'U1.2', 'J1.2', through='R2', pair='dp', reason='t', **limits)
        return b

    def test_both_sides_of_the_resistor_count(self):
        _, rows = audit(self.paths(max_length_mm=30, max_skew_mm=1), *routed())
        self.assertEqual({n: r['status'] for n, r in rows.items()}, dict(dp='pass', dm='pass'))
        self.assertEqual((rows['dp']['length_nm'], [leg['length_nm'] for leg in rows['dp']['legs']]),
                         (25 * MM, [5 * MM, 20 * MM]))  # fmt: skip
        _, rows = audit(self.paths(max_length_mm=24), *routed())  # each net alone is within 24 mm
        self.assertEqual((rows['dm']['status'], rows['dm']['scope']), ('fail', 'length 25.00 mm > 24 mm'))

    def test_vias_against_the_pair_and_the_limit(self):
        _, rows = audit(self.paths(max_vias=1), *routed(via=True))
        self.assertEqual(rows['dm']['scope'], '2 vias > 1; 2 vias against 0 on dp')
        _, rows = audit(self.paths(layers=('F.Cu',)), *routed(via=True))
        self.assertIn('copper on B.Cu, outside F.Cu', rows['dm']['scope'])

    def test_skew_is_end_to_end(self):
        tracks, vias, pads = routed()
        tracks['DM'].append(seg(5, 7, 5, 11))
        pads.append(pad('TP1', '1', 'DM', 5, 11))
        _, rows = audit(self.paths(max_skew_mm=3), tracks, vias, pads)
        self.assertEqual((rows['dm']['status'], rows['dm']['scope']), ('fail', 'skew 4.00 mm > 3 mm'))

    def test_a_stub_fails_whatever_the_limits(self):
        tracks, vias, pads = routed()
        tracks['USB_DM'].append(seg(20, 7, 20, 7.6))
        _, rows = audit(self.paths(), tracks, vias, pads)
        self.assertEqual(rows['dp']['status'], 'pass')
        self.assertEqual((rows['dm']['status'], rows['dm']['scope']),
                         ('fail', 'a track of USB_DM ends on nothing at (20.00, 7.60) on F.Cu'))  # fmt: skip

    def test_what_is_not_measured_is_unverified(self):
        tracks, vias, pads = routed()
        zone = [dict(net='USB_DM', layer=0, filled_regions=1)]
        self.assertEqual(audit(self.paths(), tracks, vias, pads, zone)[1]['dm']['status'], 'unverified')
        del tracks['DM']
        row = audit(self.paths(), tracks, vias, pads)[1]['dm']
        self.assertEqual((row['status'], row['scope']), ('unverified', 'No saved tracks or vias on DM'))

    def test_loose_ends(self):
        p = [pad('R1', '1', 'N', 0, 0)]
        self.assertEqual(loose_ends([seg(0, 0, 5, 0)], [(5 * MM, 0)], p), [])
        self.assertEqual(loose_ends([seg(0, 0, 5, 0)], [], p), [(5 * MM, 0, 0)])
        self.assertEqual(loose_ends([seg(0, 0, 5, 0), seg(5, 0, 5, 3, layer=3)], [], p),
                         [(5 * MM, 0, 0), (5 * MM, 0, 3), (5 * MM, 3 * MM, 3)])  # fmt: skip
        # a T junction in the middle of a track, and a round end that only just overlaps the pad
        self.assertEqual(
            loose_ends([seg(-3, 0, 3, 0), seg(0, 0.35, 0, 3)], [(-3 * MM, 0), (3 * MM, 0), (0, 3 * MM)], p), []
        )


class Verdict(unittest.TestCase):
    def test_check_and_summary_take_the_row(self):
        b, _ = usb()
        b.signal_path('dp', 'U1.1', 'J1.1', through='R1', max_length_mm=20, reason='t')
        design, rows = audit(b, *routed())
        verdicts = requirement_verdicts(design, dict(signal_paths=list(rows.values())), 'x')
        row = next(r for r in verdicts if r['id'] == 'signal-path:dp')
        self.assertEqual(row['status'], 'fail')
        self.assertIn('dp: 25.00 mm and 0 vias end to end (DP 5.00 mm and 0 vias, USB_DP 20.00 mm', row['reason'])
        shown = critical_nets(dict(retained=dict(check=dict(requirements=verdicts))))
        self.assertEqual([(r['net'], r['kind'], r['text'], r['status']) for r in shown],
                         [('dp', 'path', '25.0 mm, 0 vias', 'fail')])  # fmt: skip
        missing = requirement_verdicts(design, {}, 'x')  # a check made before the audit existed
        self.assertEqual(next(r for r in missing if r['id'] == 'signal-path:dp')['status'], 'unverified')


class Coverage(unittest.TestCase):
    def areas(self, b):
        return {line['area']: line for line in coverage(b)}

    def test_a_pair_split_by_resistors_asks_for_its_paths(self):
        b, n = usb()
        self.assertEqual(self.areas(b)['signal_paths']['status'], 'none')
        b.diff_pair(n['USB_DP'], n['USB_DM'], gap_mm=0.2, max_skew_mm=2, max_uncoupled_mm=5, reason='t')
        line = self.areas(b)['signal_paths']
        self.assertEqual((line['status'], line['missing']), ('unchecked', ['USB_DP-R1-DP', 'USB_DM-R2-DM']))
        b.signal_path('dp', 'U1.1', 'J1.1', through='R1', max_vias=0, reason='t')
        self.assertEqual(self.areas(b)['signal_paths']['missing'], ['USB_DM-R2-DM'])

    def test_every_chip_pin_a_contact_reaches_is_exposed(self):
        b, n = usb()
        line = self.areas(b)['exposed']
        self.assertEqual(
            (line['covered'], line['total'], line['status']), (0, 3, 'unchecked')
        )  # two of them through R1, R2
        b.expect.levels(n['SENSE'], v_max=3.3)  # volts somebody typed in are no answer
        self.assertEqual(self.areas(b)['exposed']['status'], 'unchecked')


class Risk(unittest.TestCase):
    def verdict(self, severity, **kwargs):
        b, _ = usb()
        b.risk('fault', severity, 'USB feeds the pack', **kwargs)
        rule = next(r for r in b.intent['requirements'] if r['id'] == 'fault')
        row = next(r for r in findings(b, None) if r['id'] == 'fault')
        return rule['cls'], row['status'], row['reason']

    def test_an_open_major_fault_fails(self):
        for severity in ('critical', 'major'):
            cls, status, reason = self.verdict(severity, alternatives=['ideal diode: +1 part'])
            self.assertEqual((cls, status), ('hard', 'fail'))
            self.assertIn('change the design', reason)
            self.assertIn('ideal diode', reason)

    def test_what_is_accepted_or_small_is_listed_and_never_passes(self):
        cls, status, reason = self.verdict('major', accepted_by='Lena, 2026-12-21', basis='4.3 V, 2 mA into the ESC',
                                           alternatives=['ideal diode: no room'])  # fmt: skip
        self.assertEqual((cls, status), ('soft', 'unverified'))
        self.assertIn('accepted by Lena', reason)
        self.assertEqual(self.verdict('moderate', basis='20 mV of droop')[:2], ('soft', 'unverified'))
        self.assertEqual(self.verdict('minor')[:2], ('soft', 'unverified'))

    def test_what_cannot_be_waved_through(self):
        full = dict(basis='b', alternatives=['a'])
        for severity, kwargs, said in (
            ('severe', {}, 'severity is one of'),
            ('moderate', {}, 'takes a basis'),
            ('critical', dict(full, accepted_by='Lena'), 'designed out'),
            ('major', dict(full, accepted_by='agent 2026-12-21'), 'an agent does not accept'),
            ('major', dict(full, accepted_by='Claude Opus 5.6'), 'an agent does not accept'),
            ('major', dict(accepted_by='Lena', basis='b'), 'the alternatives'),
            ('major', dict(accepted_by='Lena', alternatives=['a']), 'takes a basis'),
        ):
            with self.subTest(said), self.assertRaisesRegex(DesignError, said):
                self.verdict(severity, **kwargs)
        self.assertEqual(self.verdict('major', accepted_by='Claude Shannon', **full)[1], 'unverified')  # a person


if __name__ == '__main__':
    unittest.main()
