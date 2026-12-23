# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""pcbdc.pick: quantities, conditions, assembly method, known footprints and the search over a small index."""

import csv
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from pcbdc import jlc
from pcbdc import pick as P

ATTR = '{"lossNumber":5,"leastPatchNumber":20,"minPurchaseNum":1}'
CATALOGUE = [
    # lcsc, mfr, manufacturer, package, category, subcategory, library_type, preferred, stock, joints, price, attributes,
    # attrition
    (
        6186,
        'AMS1117-3.3',
        'AMS',
        'SOT-223',
        'Power Management (PMIC)',
        P.LDO[0],
        'base',
        0,
        9000,
        4,
        '1-:0.2',
        '{"Output Voltage":"3.3V","Output Current":"1A","Voltage - Supply":"15V","Voltage Dropout":"1.1V@(800mA)"}',
        ATTR,
    ),
    (
        6187,
        'TINY-LDO-33',
        'X',
        'SOT-23-5',
        'Power Management (PMIC)',
        P.LDO[0],
        'expand',
        0,
        9000,
        5,
        '1-:0.05',
        '{"Output Voltage":"3.3V","Output Current":"300mA","Voltage - Supply":"2V~6V"}',
        ATTR,
    ),
    (
        6188,
        'ADJ-LDO',
        'X',
        'SOT-89-3',
        'Power Management (PMIC)',
        P.LDO[0],
        'expand',
        0,
        9000,
        3,
        '1-:0.1',
        '{"Output Voltage":"1.2V~5V","Output Current":"1.5A","Voltage - Supply":"18V"}',
        ATTR,
    ),
    (
        23186,
        '0603WAF5101T5E',
        'UNI',
        '0603',
        'Resistors',
        'Chip Resistor - Surface Mount',
        'base',
        0,
        99999,
        2,
        '1-:0.001',
        '{"Resistance":"5.1kΩ","Tolerance":"±1%"}',
        ATTR,
    ),
    (
        23187,
        'R-10K',
        'UNI',
        '0603',
        'Resistors',
        'Chip Resistor - Surface Mount',
        'base',
        0,
        99999,
        2,
        '1-:0.001',
        '{"Resistance":"10kΩ","Tolerance":"±1%"}',
        ATTR,
    ),
    (
        2337,
        'HDR-1x5',
        'X',
        '插件,P=2.54mm',
        'Connectors',
        'Pin Headers',
        'expand',
        0,
        5000,
        5,
        '1-:0.03',
        '{"Pitch":"2.54mm","Number of Pins":"5P","Pin Structure":"1x5P","Mounting Type":"Through Hole"}',
        ATTR,
    ),
    (
        165948,
        'TYPE-C-31-M-12',
        'HRO',
        'SMD',
        'Connectors',
        'USB Connectors',
        'expand',
        0,
        5000,
        16,
        '1-:0.19',
        '{"Connector Type":"Type-C","Number of Contacts":"16P"}',
        ATTR,
    ),
    (
        165949,
        'USB-A-X',
        'HRO',
        'SMD',
        'Connectors',
        'USB Connectors',
        'expand',
        0,
        5000,
        6,
        '1-:0.1',
        '{"Connector Type":"Type-A"}',
        ATTR,
    ),
]


class QuantityTest(unittest.TestCase):
    def test_values_and_ranges(self):
        q = P.quantity
        self.assertEqual(q('800mA'), (0.8, 0.8))
        self.assertEqual(q('2.5V~6V'), (2.5, 6.0))
        self.assertEqual(q('5.1kΩ'), (5100, 5100))
        self.assertEqual(q('1.1V@(800mA)'), (1.1, 1.1))
        self.assertEqual(q('2.54mm'), (2.54, 2.54))  # 'mm' is not milli
        self.assertEqual(q('±20ppm'), (20, 20))
        self.assertAlmostEqual(q('4.7uF')[0], 4.7e-6)
        self.assertEqual(q('16MHz'), (16e6, 16e6))
        self.assertIsNone(q('ARM Cortex-M0+'))  # text, although it holds a digit

    def test_conditions(self):
        c = P.parse_condition
        self.assertEqual(c('iout>=800mA'), P.Condition('iout', '>=', '800mA'))
        self.assertTrue(P.holds('1A', c('i>=800mA')))
        self.assertFalse(P.holds('300mA', c('i>=800mA')))
        self.assertTrue(P.holds('2V~6V', c('vin=5V')))  # inside the range
        self.assertTrue(P.holds('2V~6V', c('vin>=5.5V')))  # a range's top
        self.assertFalse(P.holds('15V', c('vin=5V')))  # one number: equality
        self.assertTrue(P.holds('5.1kΩ', c('r=5.1k')))
        self.assertTrue(P.holds('Type-C', c('type~type-c')))
        self.assertTrue(P.holds('N-Channel', c('type=n-chan')))  # text '=' is a substring
        with self.assertRaises(ValueError):
            c('vout 3.3V')

    def test_values_of_several_figures(self):
        # Shapes from the catalogue: a figure per test condition, a list of options, one figure with two conditions.
        c, v = P.parse_condition, P.verdict
        rds = '47mΩ@10V, 60mΩ@4.5V, 85mΩ@2.5V'
        self.assertEqual(P.figures(rds), ['47mΩ@10V', '60mΩ@4.5V', '85mΩ@2.5V'])
        self.assertEqual(P.figures('10,000 cycles'), ['10,000 cycles'])
        self.assertEqual(P.figures('80mΩ@4.5V,4A'), ['80mΩ@4.5V,4A'])
        self.assertEqual(v(rds, c('rds<=100mOhm'))[0], 'pass')  # every figure holds
        self.assertEqual(v(rds, c('rds<=40mOhm'))[0], 'fail')  # none does
        status, why = v(rds, c('rds<=50mOhm'))  # the 10 V figure alone would pass: no longer read as the rating
        self.assertEqual(status, 'unverified')
        self.assertIn('give the test condition', why)
        self.assertEqual(v(rds, c('rds<=50mOhm@4.5V'))[0], 'fail')  # 60 mΩ at the gate drive asked for
        self.assertEqual(v(rds, c('rds<=70mOhm@4.5V'))[0], 'pass')
        self.assertEqual(v('12mΩ@10V', c('rds<=100mOhm@4.5V')), ('unverified', 'no figure at 4.5V'))
        # A bounded test condition: the figures measured at a gate drive no higher than 5 V (60 and 85 mΩ)
        self.assertEqual(v(rds, c('rds<=100mOhm@<=5V'))[0], 'pass')
        self.assertEqual(v(rds, c('rds<=70mOhm@<=5V'))[0], 'pass')  # 60 mΩ at 4.5 V proves it; 85 at 2.5 V is weaker
        self.assertEqual(v(rds, c('rds<=55mOhm@<=5V'))[0], 'unverified')  # nothing listed at 5 V itself
        self.assertEqual(v(rds, c('rds<=55mOhm@<=4.5V'))[0], 'fail')  # 60 mΩ at the bound: a failure
        self.assertEqual(v('12mΩ@10V', c('rds<=100mOhm@<=4.5V'))[0], 'unverified')  # 10 V says nothing at 4.5 V
        self.assertEqual(v('380mV@(200mA), 180mV@(80mA)', c('dropout<=400mV@>=150mA'))[0], 'pass')  # the 200 mA one
        self.assertEqual(v(rds, c('rds<=100mOhm@4.5A'))[0], 'unverified')  # the unit has to agree
        self.assertEqual(v('380mV@(200mA), 180mV@(80mA)', c('dropout<=400mV@200mA'))[0], 'pass')
        self.assertEqual(v('3.3V, 5V', c('vin=5V'))[0], 'pass')  # options: any figure
        self.assertEqual(v('1.9A, 2.7A', c('id>=2A'))[0], 'unverified')  # two devices: one is short
        self.assertFalse(P.holds(rds, c('rds<=50mOhm')))  # pick leaves out what it cannot decide
        self.assertTrue(P.holds('Surface Mount, Right Angle', c('mount~surface mount')))

    def test_an_alias_names_several_fields(self):
        fn = P.FUNCTIONS['mosfet']
        self.assertEqual(P.attribute_value({'Type': 'P-Channel', 'Number': '1 P-Channel'}, 'type', fn),
                         ('Type', 'P-Channel'))  # fmt: skip
        self.assertEqual(P.attribute_value({'Number': '1 P-Channel'}, 'type', fn), ('Number', '1 P-Channel'))

    def test_assembly_and_packages(self):
        self.assertEqual(P.assembly(dict(package='插件,P=2.54mm', attributes='{}')), 'THT')
        self.assertEqual(P.assembly(dict(package='SMD', attributes='{"Mounting Type":"Through Hole"}')), 'THT')
        self.assertEqual(P.assembly(dict(package='SOT-23', attributes='{}')), 'SMD')
        self.assertEqual(P.english_package('弯插,P=2.54mm'), 'THT right-angle,P=2.54mm')
        self.assertEqual(P.package_footprint('0603', 'R'), 'Resistor_SMD:R_0603_1608Metric')
        self.assertEqual(P.package_footprint('0805', 'LED'), 'LED_SMD:LED_0805_2012Metric')
        self.assertEqual(P.package_footprint('SOT-23-5L', ''), 'Package_TO_SOT_SMD:SOT-23-5')
        self.assertEqual(
            P.package_footprint('插件,P=2.54mm', 'HEADER', {'Pitch': '2.54mm', 'Pin Structure': '1x5P'}),
            'Connector_PinHeader_2.54mm:PinHeader_1x05_P2.54mm_Vertical',
        )
        self.assertIsNone(P.package_footprint('QFN-48', 'R'))

    def test_vocabulary(self):
        self.assertEqual(P.function('Step-Down')[0], 'buck')
        self.assertEqual(P.function('Hall Switches')[1].subcategories, ())  # free subcategory text
        self.assertTrue(all(fn.subcategories for fn in P.FUNCTIONS.values()))


class PickTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        full = self.dir / 'full.sqlite3'
        con = sqlite3.connect(full)
        con.execute(
            'CREATE TABLE jlc_components (lcsc INTEGER PRIMARY KEY, mfr, manufacturer, package, category, subcategory, '
            'library_type, preferred, stock, joints, price, attributes, attrition)'
        )
        con.executemany('INSERT INTO jlc_components VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', CATALOGUE)
        con.commit()
        con.close()
        econ = self.dir / 'economic-parts.csv'
        with econ.open('w', newline='', encoding='utf-8') as f:
            csv.DictWriter(f, ['code', 'library', 'deleted', 'firstSeen', 'lastSeen', 'pcbaMinQty']).writeheader()
        jlc.build_index(full, econ, self.dir / 'parts.sqlite3')
        self.con = jlc.connect(self.dir / 'parts.sqlite3')
        # A footprint folder holding KiCad-standard names and one connector by MPN.
        self.fp = self.dir / 'fp'
        for lib, name in [
            ('Resistor_SMD', 'R_0603_1608Metric'),
            ('Package_SO', 'SOIC-8_3.9x4.9mm_P1.27mm'),
            ('Package_TO_SOT_SMD', 'SOT-223-3_TabPin2'),
            ('Package_TO_SOT_SMD', 'SOT-23-5'),
            ('Connector_USB', 'USB_C_Receptacle_HRO_TYPE-C-31-M-12'),
        ]:
            (self.fp / f'{lib}.pretty').mkdir(parents=True, exist_ok=True)
            (self.fp / f'{lib}.pretty' / f'{name}.kicad_mod').write_text('(footprint "x")\n')
        self.env = dict(os.environ)
        os.environ['PCBDC_ASSET_PATH'] = str(self.fp)
        os.environ['PCBDC_PROJECT'] = str(self.dir / 'none')  # no project: the environment folder only
        P._library.cache_clear()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        P._library.cache_clear()

    def codes(self, *args, **kw):
        return [jlc.code(p.row) for p in P.pick(self.con, *args, **kw)]

    def test_function_and_conditions(self):
        self.assertEqual(
            self.codes('ldo', ['vout=3.3V']), ['C6186', 'C6187', 'C6188']
        )  # Basic first; 1.2V~5V holds 3.3V
        self.assertEqual(self.codes('ldo', ['vout=3.3V', 'iout>=800mA']), ['C6186', 'C6188'])
        self.assertEqual(self.codes('ldo', ['vout=3.3V', 'iout>=1.2A']), ['C6188'])
        self.assertEqual(self.codes('ldo', ['vout=3.3V', 'vin>=12V', 'iout<1.2A']), ['C6186'])
        self.assertEqual(self.codes('ldo', ['vout=3.3V'], cls='extended'), ['C6187', 'C6188'])
        self.assertEqual(self.codes('resistor', ['r=5.1k']), ['C23186'])
        self.assertEqual(self.codes('usb-c'), ['C165948'])  # the function's own condition drops Type-A
        self.assertEqual(self.codes('ldo,resistor', ['package=0603']), ['C23186', 'C23187'])
        self.assertEqual(self.codes('ldo', ['package=SOT-23-5']), ['C6187'])

    def test_price_assembly_and_footprints(self):
        self.assertEqual(self.codes('ldo', max_price=0.1), ['C6187', 'C6188'])
        self.assertEqual(self.codes('pin-header', assembly_method='smd'), [])
        found = {jlc.code(p.row): p for p in P.pick(self.con, 'ldo,usb-c,resistor,pin-header')}
        self.assertEqual(str(found['C6186'].footprint), 'kicad:SOT-223-3_TabPin2')
        self.assertEqual(found['C165948'].footprint.identity, 'Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12')
        self.assertEqual(found['C23186'].footprint.source, 'kicad')
        self.assertEqual(found['C2337'].assembly, 'THT')
        # The folder is not KiCad's whole library: a standard name it lacks stays unchecked, not unknown.
        self.assertEqual(found['C2337'].footprint.source, 'kicad?')
        self.assertEqual(found['C6188'].footprint.source, 'kicad?')
        self.assertEqual(self.codes('ldo', footprint='known'), ['C6186', 'C6187', 'C6188'])
        self.assertEqual(self.codes('usb', footprint='known'), ['C165948'])

    def test_command_line(self):
        os.environ['PCBDC_JLC_INDEX'] = str(self.dir)
        out = io.StringIO()
        with redirect_stdout(out):
            jlc.parts_main(['pick', 'ldo', 'vout=3.3V', 'iout>=800mA', '--class', 'basic'])
            jlc.parts_main(['functions'])
        text = out.getvalue()
        self.assertIn('C6186', text)
        self.assertIn('SOT-223-3_TabPin2', text)
        self.assertIn('usb-c', text)
        with self.assertRaises(SystemExit):
            jlc.parts_main(['easyeda', 'C165948'])  # refused without --personal-use


if __name__ == '__main__':
    unittest.main()
