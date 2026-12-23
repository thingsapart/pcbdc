# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Pads and their planes (Annotations.plane_path, audits.audit_plane_paths): the declaration, the vias counted in the
pad, by track and by pour, what is not counted, and the verdict of the KiCad check. The first case is a real fault: a
processor whose only ground pad had one 0.1 mm track to one via and passed every check."""

import json
import unittest

from pcbdc.audits import audit_plane_paths
from pcbdc.board import At, Board, DesignError, Outline, Stackup
from pcbdc.check import requirement_verdicts
from pcbdc.functions import Part
from pcbdc.power_audit import strip_inside

MM = 1_000_000


def nm(*values):
    return [round(v * MM) for v in values]


def chip(**limits):
    """U1: ground pad 3 at (10, 10), 3.4 mm square; pad 1 unbound."""
    b = Board('plane-paths', outline=Outline(((0, 0), (20, 0), (20, 20), (0, 20))), stackup=Stackup(4), root='.')
    gnd = b.net('GND')
    b.add(Part('MCU', 'F:U', (1, 3), untyped=(1, 3)), 'U1', At(10, 10), 'x').pins(**{'3': gnd})
    if limits:
        b.plane_path('U1.3', reason='layout section', **limits)
    return b


def pad(size=3.4, drill=0, layers=(0,), id='ep', ref='U1', number='3', x=10, y=10):
    return dict(id=id, ref=ref, pad=number, at=nm(x, y), size=nm(size, size), drill=drill, layers=list(layers),
                box=nm(x - size / 2, y - size / 2, x + size / 2, y + size / 2))  # fmt: skip


def track(id, a, b, width):
    return dict(id=id, a=nm(*a), b=nm(*b), width=round(width * MM), layer=0)


def via(id, x, y):
    return dict(id=id, at=nm(x, y))


def pour(outline=((0, 0), (20, 0), (20, 20), (0, 20)), holes=(), spoke=0.5):
    """A GND pour on the pads' own layer with 0.2 mm thermal gaps (spoke None: solid)."""
    pieces = [([tuple(nm(*p)) for p in outline], [[tuple(nm(*p)) for p in hole] for hole in holes])]
    return dict(id='top', layer=0, pieces=pieces, gap_nm=0 if spoke is None else 200_000,
                spoke_nm=spoke and round(spoke * MM))  # fmt: skip


PLANE = dict(id='plane', layer=1, pieces=[], gap_nm=0, spoke_nm=None)


def audit(b, contacts, pads=None, tracks=(), vias=(), zones=(PLANE,)):
    """The row of the one plane_path; every via and plated pad is on the plane."""
    pads = pads or [pad()]
    joined = [[v['id'], 'plane'] for v in vias] + [[p['id'], 'plane'] for p in pads if p['drill']]
    net = dict(pads=pads, tracks=list(tracks), vias=list(vias), zones=list(zones), contacts=[*contacts, *joined])
    (row,) = audit_plane_paths(dict(intent_json=json.dumps(b.intent)), dict(nets=dict(GND=net)), strip_inside)
    return row


class Declaration(unittest.TestCase):
    def test_each_pin_gets_a_hard_row(self):
        b = chip(min_vias=4, min_width_mm=0.3)
        item, row = b.intent['plane_paths'][0], b.intent['requirements'][-1]
        self.assertEqual((item['net'], item['min_width_nm'], item['within_nm']), ('GND', 300_000, 2 * MM))
        self.assertEqual((row['id'], row['cls'], row['check']), ('plane-path:U1.3', 'hard', 'plane-path'))

    def test_what_is_refused(self):
        ok = dict(min_vias=1, min_width_mm=0.3, reason='t')
        for pins, limits, said in (
            ('U1.1', ok, 'on no net'),
            ('U1.9', ok, 'known REF.PIN'),
            ([], ok, 'at least one pin'),
            ('U1.3', dict(ok, min_vias=0), 'at least 1'),
            ('U1.3', dict(ok, min_vias=1.5), 'integer'),
            ('U1.3', dict(ok, min_width_mm=0), 'positive'),
        ):
            with self.subTest(said), self.assertRaisesRegex(DesignError, said):
                chip().plane_path(pins, **limits)


class Measurement(unittest.TestCase):
    def test_one_thin_track_to_one_via_fails(self):
        for min_vias in (1, 4):
            row = audit(chip(min_vias=min_vias, min_width_mm=0.3), [['ep', 't'], ['t', 'v']],
                        tracks=[track('t', (10, 10), (11.97, 10), 0.1)], vias=[via('v', 11.97, 10)])  # fmt: skip
            self.assertEqual((row['status'], row['plane_vias'], row['narrow_nm']), ('fail', 0, [100_000]))
            self.assertIn('not counted: track of 0.10 mm', row['scope'])

    def test_vias_in_the_pad_count_at_any_width(self):
        vias = [via(f'v{x}{y}', 10 + x, 10 + y) for x in (-1, 0, 1) for y in (-1, 0, 1)]
        row = audit(chip(min_vias=9, min_width_mm=0.5), [['ep', v['id']] for v in vias], vias=vias)
        self.assertEqual((row['status'], row['ways']), ('pass', {'in the pad': 9}))

    def test_a_wide_track_counts_only_near_the_pad(self):
        for x, status in ((13, 'pass'), (14, 'fail')):  # the pad ends at 11.7
            row = audit(chip(min_vias=1, min_width_mm=0.3), [['ep', 't'], ['t', 'v']],
                        tracks=[track('t', (10, 10), (x, 10), 0.4)], vias=[via('v', x, 10)])  # fmt: skip
            self.assertEqual(row['status'], status)

    def test_a_via_that_misses_the_plane_does_not_count(self):
        b = chip(min_vias=1, min_width_mm=0.3)
        net = dict(pads=[pad()], tracks=[], vias=[via('v', 10, 10)], zones=[PLANE], contacts=[['ep', 'v']])
        (row,) = audit_plane_paths(dict(intent_json=json.dumps(b.intent)), dict(nets=dict(GND=net)), strip_inside)
        self.assertEqual((row['status'], row['plane_vias']), ('fail', 0))

    def test_a_pour_counts_where_a_strip_of_it_reaches_the_via(self):
        b, vias = chip(min_vias=1, min_width_mm=0.3), [via('v', 13, 10)]
        joined = [['ep', 'top'], ['v', 'top']]
        cut = ((12.4, 5), (12.6, 5), (12.6, 15), (12.4, 15))  # a foreign track between pad and via
        for zone, status in ((pour(), 'pass'), (pour(spoke=None), 'pass'), (pour(holes=[cut]), 'fail'),
                             (pour(spoke=0.2), 'fail')):  # fmt: skip
            row = audit(b, joined, vias=vias, zones=[PLANE, zone])
            self.assertEqual((row['status'], row['ways']), (status, {'by pour': 1} if status == 'pass' else {}))

    def test_a_plated_pad_is_its_own_way(self):
        b = chip(min_vias=1, min_width_mm=0.3)
        self.assertEqual(audit(b, [], pads=[pad(drill=MM, layers=(0, 1, 2, 3))])['status'], 'pass')

    def test_no_plane_or_no_pad_is_unverified(self):
        b = chip(min_vias=1, min_width_mm=0.3)
        self.assertEqual(audit(b, [], zones=[pour()])['status'], 'unverified')
        self.assertIn('not found', audit(b, [], pads=[pad(ref='U2')])['scope'])


class Verdict(unittest.TestCase):
    def test_the_row_of_the_check(self):
        b = chip(min_vias=2, min_width_mm=0.3)
        design = dict(intent_json=json.dumps(b.intent), components=[])
        row = audit(b, [['ep', 'v']], vias=[via('v', 10, 10)])
        found = {r['id']: r for r in requirement_verdicts(design, dict(plane_paths=[row], assembly_sides={}), 'x')}
        self.assertEqual(found['plane-path:U1.3']['status'], 'fail')
        self.assertIn('1 vias to the GND plane within 2 mm of U1.3', found['plane-path:U1.3']['reason'])
        self.assertEqual(
            {r['id']: r for r in requirement_verdicts(design, dict(assembly_sides={}), 'x')}['plane-path:U1.3'][
                'status'
            ],
            'unverified',
        )


if __name__ == '__main__':
    unittest.main()
