# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Declared MCU pin needs (pcbdc/pin_plan.py): legal plan, prefer/fixed/within, derived contracts, pin map, replay."""

import csv
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import pin_plan
from pcbdc.board import At, Board, DesignError
from pcbdc.functions import I2C, IN, OUT, SDIO, SPI, SWD, Part, Supply

N = 20


class Table:
    """GPIO n on pad Pn. SPI instance n//4, role by n%4; I2C instance (n//2)%2; PWM slice n//2; ADC on 12-15."""

    NAME = 't'
    HEADER_GPIO = {f'P{n}': n for n in range(N)}

    def pwm_output(self, g):
        return g // 2, g % 2

    def adc_channel(self, g):
        return g - 12 if 12 <= g <= 15 else None

    def allows(self, g, kind, instance=None, role=None):
        def ok(real_i, real_r):
            return (instance is None or instance == real_i) and (role is None or role == real_r)

        if kind in ('gpio', 'pio'):
            return True
        if kind == 'spi':
            return ok(g // 4, ('rx', 'csn', 'sck', 'tx')[g % 4])
        if kind == 'i2c':
            return ok((g // 2) % 2, ('sda', 'scl')[g % 2])
        if kind == 'pwm':
            return True
        if kind == 'adc':
            return 12 <= g <= 15
        return False


TABLE = Table()


class PadTable:
    def allows(self, pad, kind, instance=None, role=None):
        return TABLE.allows(int(pad[1:]), kind, instance, role)


MCU = Part(
    'MCU',
    'X:MCU',
    ('VDD', 'GND', *TABLE.HEADER_GPIO),
    functions=dict(supply=Supply(vdd='VDD', gnd='GND')),
    mux=PadTable(),
    mux_pads=list(TABLE.HEADER_GPIO),
)
NAMES = ('SCK', 'MOSI', 'MISO', 'CS', 'SDA', 'SCL', 'IRQ', 'EN', 'BL1', 'BL2', 'VBAT')


def board(*, prefer=None, fixed=None, within=None, replay=None, extra=False, block=None):
    b = Board('t', 30, 30, 2, root='.')
    n = {k: b.net(k) for k in ('3V3', 'GND', *NAMES, 'NEW', 'D0', 'D1', 'D2', 'D3', 'CLK', 'CMD')}
    u = b.add(MCU, 'U1', At(5, 5), 'm').pins(VDD=n['3V3'], GND=n['GND'])
    if replay:
        b.replay_pin_map(replay)
    pins = b.mcu_pins(u, table=TABLE)
    pins.bus('link', SPI.controller, sck=n['SCK'], mosi=n['MOSI'], miso=n['MISO'], cs=n['CS'], prefer=prefer)
    pins.bus('i2c', I2C, sda=n['SDA'], scl=n['SCL'])
    pins.lines('flags', IN, irq=n['IRQ'], within=within)
    pins.lines('enable', OUT, en=n['EN'], fixed=fixed)
    pins.lines('backlight', OUT, kind='pwm', bl1=n['BL1'], bl2=n['BL2'])
    pins.adc('sense', vbat=n['VBAT'])
    if extra:
        pins.lines('more', OUT, new=n['NEW'])
    if block:
        pins.block('sd', SDIO.host, clk=n['CLK'], cmd=n['CMD'], dat=(n['D0'], n['D1'], n['D2'], n['D3']), **block)
    ports = pins.assign()
    return b, u, pins, ports


def compiled(b):
    """Minimal compiled-design form the planner and the pin-map writer read."""
    names = sorted(b.nets)
    index = {k: i for i, k in enumerate(names)}
    components, pads = [], []
    for ref, c in sorted(b.components.items()):
        first = len(pads)
        for pad in c.pin_map:
            net = c.connections.get(pad)
            pads.append(dict(number=pad, component=len(components), net=index[net.name] if net is not None else -1))
        components.append(dict(reference=ref, first_pad=first, pad_count=len(pads) - first))
    return dict(
        intent_json=json.dumps(b.intent, default=str),
        nets=[dict(name=k) for k in names],
        components=components,
        pads=pads,
        relationships=[],
        semantic_hash='h',
        provenance_json='{}',
    )


def tables(name):
    return TABLE


class DeclarationTest(unittest.TestCase):
    def legal(self, pins, ports):
        spec = pins.board.intent['placement_guidance']['mcu_pin_functions']['U1']['signals']
        self.assertEqual(set(spec), set(NAMES))
        for net, pad in pins.assignment.items():
            kind, label, role, _ = spec[net]
            number = ports[label].number if label else None
            self.assertTrue(TABLE.allows(int(pad[1:]), kind, number, role), (net, pad))
        pwm = [TABLE.pwm_output(int(pins.assignment[k][1:])) for k in ('BL1', 'BL2')]
        self.assertNotEqual(pwm[0], pwm[1])

    def test_complete_legal_plan_without_prefer_is_deterministic(self):
        b, u, pins, ports = board()
        self.legal(pins, ports)
        self.assertEqual(len(set(pins.assignment.values())), len(NAMES))
        self.assertEqual(board()[2].assignment, pins.assignment)
        self.assertEqual(
            {p: u.component.connections[p].name for p in pins.assignment.values()},
            {p: n for n, p in pins.assignment.items()},
        )

    def test_prefer_is_a_tie_break(self):
        prefer = dict(miso='P8', cs='P9', sck='P10', mosi='P11')
        b, u, pins, ports = board(prefer=prefer)
        self.assertEqual({k: pins.assignment[k.upper()] for k in ('miso', 'cs', 'sck', 'mosi')}, prefer)
        self.assertEqual(ports['link'].number, 2)
        # An illegal preference is not an error: the signal goes to a legal pad.
        b, u, pins, ports = board(prefer=dict(sck='P0'))
        self.legal(pins, ports)
        self.assertNotEqual(pins.assignment['SCK'], 'P0')

    def test_fixed_and_within(self):
        b, u, pins, ports = board(fixed='P13', within=['P5', 'P6'])
        self.assertEqual(pins.assignment['EN'], 'P13')
        self.assertIn(pins.assignment['IRQ'], ('P5', 'P6'))
        self.assertNotEqual(pins.assignment['VBAT'], 'P13')
        with self.assertRaises(DesignError):
            board(fixed='P13', within=['P13'])

    def test_contracts_are_derived_from_the_plan(self):
        b, u, pins, ports = board()
        link = ports['link']
        self.assertEqual(
            {s: bits[0][0] for s, bits in link.function.bits.items()},
            {s: pins.assignment[s.upper()] for s in ('sck', 'mosi', 'miso', 'cs')},
        )
        self.assertEqual(link.number, int(pins.assignment['SCK'][1:]) // 4)
        self.assertEqual(ports['backlight'].kind, 'pwm')
        self.assertEqual(ports['sense'].kind, 'adc')
        self.assertIs(u.ports['i2c'], ports['i2c'])

    def test_block_holds_consecutive_pins_and_needs_a_start(self):
        b, u, pins, ports = board(block=dict(fixed='P4'))
        self.assertEqual(
            [pins.assignment[k] for k in ('CLK', 'CMD', 'D0', 'D1', 'D2', 'D3')], ['P4', 'P5', 'P6', 'P7', 'P8', 'P9']
        )
        self.assertEqual(ports['sd'].kind, 'pio')
        with self.assertRaises(DesignError):
            board(block=dict(order='ascending'))

    def test_assign_is_required(self):
        b = Board('t', 30, 30, 2, root='.')
        u = b.add(MCU, 'U1', At(5, 5), 'm')
        b.mcu_pins(u, table=TABLE).lines('x', OUT, x=b.net('X'))
        with self.assertRaises(DesignError):
            b.to_dict()


class GapTest(unittest.TestCase):
    def fresh(self):
        b = Board('t', 30, 30, 2, root='.')
        n = {k: b.net(k) for k in ('3V3', 'GND', 'A', 'B', 'CK', 'DIO')}
        u = b.add(MCU, 'U1', At(5, 5), 'm').pins(VDD=n['3V3'], GND=n['GND'])
        return b, u, n, b.mcu_pins(u, table=TABLE)

    def test_swappable_lines_carry_the_flag(self):
        b, u, n, pins = self.fresh()
        pins.lines('rows', OUT, swappable=True, a=n['A'], b=n['B'])
        pins.assign()
        self.assertTrue(u.ports['rows'].function.interface.swappable)
        self.assertEqual(u.swap_members('rows')[0], 'U1')

    def test_swd_probe_as_movable_gpio_lines(self):
        b, u, n, pins = self.fresh()
        pins.lines('swd', function=SWD.probe, clk=n['CK'], dio=n['DIO'])
        pins.assign()
        port = u.ports['swd']
        self.assertIs(port.function.interface, SWD)
        self.assertEqual(port.function.role, 'probe')
        sig = b.intent['placement_guidance']['mcu_pin_functions']['U1']['signals']
        self.assertTrue(all(s[0] == 'gpio' and 'hold' not in s[3] for s in sig.values()))
        b2, u2, n2, p2 = self.fresh()
        with self.assertRaises(DesignError):
            p2.bus('swd', SWD.probe, clk=n2['CK'], dio=n2['DIO'])

    def test_assign_refuses_to_overwrite_old_mechanism_entry(self):
        b, u, n, pins = self.fresh()
        b.intent['placement_guidance'].setdefault('mcu_pin_functions', {})['U1'] = dict(table='t', signals={})
        pins.lines('x', OUT, x=n['A'])
        with self.assertRaisesRegex(DesignError, 'older pins'):
            pins.assign()


class PinMapTest(unittest.TestCase):
    def write(self, b, directory):
        return pin_plan.write(directory, compiled(b), board='t', seed=3, tables=tables)

    def test_csv_and_json_rows_are_identical_and_deterministic(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            self.write(board(prefer=dict(sck='P10'))[0], d1)
            self.write(board(prefer=dict(sck='P10'))[0], d2)
            for name in ('pin-map.csv', 'pin-map.json'):
                self.assertEqual(Path(d1, name).read_bytes(), Path(d2, name).read_bytes())
            text = Path(d1, 'pin-map.csv').read_text(encoding='utf-8')
            doc = json.loads(Path(d1, 'pin-map.json').read_text())
        self.assertEqual(doc['schema'], 'pcbdc.pin-map/1')
        self.assertEqual(doc['seed'], 3)
        table = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual(list(table[0]), list(pin_plan.COLUMNS))
        self.assertEqual(table, [{k: '' if v is None else str(v) for k, v in row.items()} for row in doc['pins']])
        self.assertEqual([r['gpio'] for r in doc['pins']], sorted(r['gpio'] for r in doc['pins']))
        sck = next(r for r in doc['pins'] if r['signal'] == 'SCK')
        self.assertEqual(
            (sck['pad'], sck['kind'], sck['instance'], sck['role'], sck['group'], sck['origin']),
            ('P10', 'spi', 2, 'sck', 'link', 'preferred'),
        )

    def test_replay_round_trip_and_stale_maps(self):
        with tempfile.TemporaryDirectory() as d:
            first = board(prefer=dict(miso='P8', cs='P9', sck='P10', mosi='P11'), fixed='P14')[2]
            self.write(first.board, d)
            path = Path(d, 'pin-map.json')
            replayed = board(replay=path)
            self.assertEqual(replayed[2].assignment, first.assignment)
            rows = pin_plan.rows(compiled(replayed[0]), tables)
            self.assertEqual({r['origin'] for r in rows}, {'fixed'})
            with self.assertRaisesRegex(DesignError, 'stale'):
                board(replay=path, extra=True)
            doc = json.loads(path.read_text())
            for row in doc['pins']:
                if row['signal'] == 'SCK':
                    row['pad'] = 'P0'  # a MISO-only position for SPI: illegal
            path.write_text(json.dumps(doc))
            with self.assertRaisesRegex(DesignError, 'illegal'):
                board(replay=path)


def planned(b, pulls):
    """Run the placement-aware planner: MCU pad Pn at x=n; each pulled net gets a far pad at (x, 50)."""
    c = b.components['U1']
    c.pins(**{p: None for p in c.pin_map if p not in c.connections})
    b.to_dict()  # records the function summary in the intent
    data = compiled(b)
    intent = json.loads(data['intent_json'])
    intent['permissions'] = dict(pin_swaps=True)
    data['intent_json'] = json.dumps(intent)
    xy = [(float(p['number'][1:]) if p['number'].startswith('P') else -10.0, 0.0) for p in data['pads']]
    names = [n['name'] for n in data['nets']]
    data['components'].append(dict(reference='J1', first_pad=len(data['pads']), pad_count=len(pulls)))
    for k, (net, x) in enumerate(sorted(pulls.items())):
        data['pads'].append(dict(number=str(k + 1), component=len(data['components']) - 1, net=names.index(net)))
        xy.append((float(x), 50.0))
    with mock.patch('pcbdc.pin_plan.load_table', return_value=TABLE):
        moves, report = pin_plan.plan(data, xy)
        pin_plan.apply(data, moves)
    at = {names[p['net']]: p['number'] for p in data['pads'][: data['components'][0]['pad_count']] if p['net'] >= 0}
    return data, report, at


class PlannerTest(unittest.TestCase):
    def test_nearer_legal_pad_beats_prefer_and_contract_follows(self):
        b = board(prefer=dict(miso='P8', cs='P9', sck='P10', mosi='P11'))[0]
        data, report, at = planned(b, dict(MISO=0, CS=1, SCK=2, MOSI=3))
        self.assertEqual([at[n] for n in ('MISO', 'CS', 'SCK', 'MOSI')], ['P0', 'P1', 'P2', 'P3'])
        self.assertEqual(report[0]['instances']['spi:link'], 0)
        link = json.loads(data['intent_json'])['functions']['parts']['U1']['ports']['link']
        self.assertEqual((link['instance'], link['pads']['sck']), (0, [['P2']]))
        rows = {r['signal']: r for r in pin_plan.rows(data, tables)}
        self.assertEqual(
            (rows['SCK']['instance'], rows['SCK']['origin'], rows['SCK']['preferred']), (0, 'planned', 'P10')
        )

    def test_held_signals_stay_and_are_not_costed(self):
        b = board(fixed='P13', within=['P5', 'P6'], block=dict(prefer='P14'))[0]
        data, report, at = planned(b, dict(EN=0, IRQ=0, CLK=0))
        fw = {r['net'] for r in report[0]['firmware_map']}
        self.assertFalse(fw & {'EN', 'CLK', 'CMD', 'D0'})
        self.assertEqual((at['EN'], at['CLK']), ('P13', 'P14'))
        self.assertIn(at['IRQ'], ('P5', 'P6'))


if __name__ == '__main__':
    unittest.main()
