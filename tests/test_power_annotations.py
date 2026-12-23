# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Power forests derived from pin annotations and the netlist (pcbdc.annotations)."""

import unittest

from pcbdc.board import At, Board, DesignError, Pin
from pcbdc.physical import Outline, Stackup


def pins(*numbers):
    return {n: Pin(n) for n in numbers}


def board():
    b = Board('power_annotations', outline=Outline(((0, 0), (40, 0), (40, 30), (0, 30))), stackup=Stackup(4), root='.')
    n = {k: b.net(k) for k in ('VBUS', 'VBUS_F', 'SW', 'VSYS', 'V5', 'V3', 'VOUT', 'GND', 'EN')}
    b.part('J1', 'usb', 'X:J', pins('A4', 'A9', 'B4', 'B9', 'G'), At(1, 1), 'p').pins(
        A4=n['VBUS'], A9=n['VBUS'], B4=n['VBUS'], B9=n['VBUS'], G=n['GND']
    )
    b.part('F1', 'fuse', 'X:F', pins('1', '2'), At(5, 1), 'p').pins(**{'1': n['VBUS'], '2': n['VBUS_F']})
    b.part('C1', 'cap', 'X:C', pins('1', '2'), At(6, 1), 'p').pins(**{'1': n['VBUS_F'], '2': n['GND']})
    b.part('U1', 'buck', 'X:U', pins('1', '2', '3', '4'), At(8, 1), 'p').pins(
        **{'1': n['VBUS_F'], '2': n['VBUS_F'], '3': n['SW'], '4': n['GND']}
    )
    b.part('L1', 'ind', 'X:L', pins('1', '2'), At(10, 1), 'p').pins(**{'1': n['SW'], '2': n['VSYS']})
    b.part('U2', 'boost', 'X:U', pins('1', '2', '3'), At(12, 1), 'p').pins(
        **{'1': n['VSYS'], '2': n['V5'], '3': n['EN']}
    )
    b.part('U3', 'ldo', 'X:U', pins('1', '2'), At(14, 1), 'p').pins(**{'1': n['V5'], '2': n['V3']})
    b.part('U4', 'switch', 'X:U', pins('1', '2'), At(16, 1), 'p').pins(**{'1': n['V5'], '2': n['VOUT']})
    b.part('R1', 'pullup', 'X:R', pins('1', '2'), At(18, 1), 'p').pins(**{'1': n['V3'], '2': n['EN']})
    b.part('M1', 'module', 'X:M', pins('5V', '3V3'), At(20, 1), 'p').pins(**{'5V': n['V5'], '3V3': n['V3']})
    b.part('J2', 'out', 'X:J', pins('1', '2'), At(22, 1), 'p').pins(**{'1': n['VOUT'], '2': n['VOUT']})
    return b, n


def annotate(b, inductor_sources=None):
    b.power_source('J1.A4', volts=5, capacity_a=3, name='usb')
    b.power_series('F1')
    b.power_convert('U1', '1', '3', volts=3.8, efficiency=0.9)
    b.power_series('L1', sources=inductor_sources)
    b.power_convert('U2', '1', '2', volts=5.1, efficiency={'usb': 0.9, 'battery': 0.85})
    b.power_convert('U3', '1', '2', volts=3.3, linear=True)
    b.power_convert('U4', '1', '2')
    b.power_load('M1.5V', 0.15)
    b.power_load('M1.3V3', {'idle': 0.01, 'rated': (0.05, 0.2)})
    b.power_load('J2.1', 1.0)
    return b


class PowerAnnotations(unittest.TestCase):
    def test_derived_forest(self):
        b, _ = board()
        tree = annotate(b).power_tree()['trees']['usb']
        nodes = {x['id']: x for x in tree['nodes']}
        edges = {(e['from'], e['to']): e for e in tree['branches']}
        self.assertEqual(nodes['J1.A4']['kind'], 'source')
        for sibling in ('J1.A9', 'J1.B4', 'J1.B9'):
            self.assertIn(('J1.A4', sibling), edges)
        self.assertNotIn('C1.1', nodes)  # decoupling is not a current path
        self.assertNotIn('R1.1', nodes)
        self.assertNotIn('U2.3', nodes)  # unannotated pin of a converter
        self.assertIn(('U1.1', 'U1.2'), edges)  # paired IC pins
        self.assertEqual(edges[('F1.1', 'F1.2')]['kind'], 'converter')
        boost = edges[('U2.1', 'U2.2')]
        self.assertEqual((boost['input_v'], boost['output_v'], boost['efficiency']), (3.8, 5.1, 0.9))
        ldo = edges[('U3.1', 'U3.2')]
        self.assertAlmostEqual(ldo['efficiency'], 3.3 / 5.1)
        self.assertEqual(edges[('U4.1', 'U4.2')]['output_v'], 5.1)
        self.assertEqual(nodes['J2.1']['kind'], 'load')
        self.assertIn(('J2.1', 'J2.2'), edges)
        self.assertEqual(tree['modes'], ['idle', 'rated'])
        self.assertEqual(nodes['M1.5V']['loads']['idle'], dict(continuous_a=0.15, peak_a=0.15))  # mode-independent
        self.assertEqual(nodes['J2.1']['loads']['rated'], dict(continuous_a=1.0, peak_a=1.0))
        self.assertEqual(nodes['M1.3V3']['loads']['rated'], dict(continuous_a=0.05, peak_a=0.2))
        self.assertEqual(edges[('J1.A4', 'F1.1')]['layers'], ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'])

    def test_per_source_converters(self):
        b, n = board()
        b.part(
            'J3',
            'bat',
            'X:J',
            pins(
                '1',
            ),
            At(30, 1),
            'p',
        ).pins(**{'1': n['VSYS']})
        annotate(b, inductor_sources=('usb',))
        b.power_source('J3.1', volts=3.7, capacity_a=2, name='battery')
        trees = b.power_tree()['trees']
        battery = {x['id'] for x in trees['battery']['nodes']}
        self.assertIn('U2.2', battery)
        self.assertNotIn('L1.1', battery)
        boost = [e for e in trees['battery']['branches'] if e['from'] == 'U2.1']
        self.assertEqual([(e['input_v'], e['efficiency']) for e in boost], [(3.7, 0.85)])

    def test_errors(self):
        b, _ = board()
        annotate(b).power_load('J2.9', 1)
        with self.assertRaisesRegex(DesignError, 'unknown pin J2.9'):
            b.power_tree()
        b, _ = board()
        annotate(b)
        b.power_load('R1.2', 0.1)  # EN net: no source reaches it
        with self.assertRaisesRegex(DesignError, 'not reached'):
            b.power_tree()
        b, _ = board()
        annotate(b)
        b.power_convert('U4', '2', '1', sources=('usb',))  # loop back onto V5
        with self.assertRaises(DesignError):
            b.power_tree()
        with self.assertRaises(DesignError):
            board()[0].power_load('M1.5V', -1)
        b, _ = board()
        self.assertIsNone(b.power_tree())
        self.assertNotIn('power', b.intent)  # no annotations: manifest unchanged


if __name__ == '__main__':
    unittest.main()
