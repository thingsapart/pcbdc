# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Functions on pins (pcbdc/functions.py): part definition, wiring checks, capability, implied circuitry."""

import unittest

from pcbdc.board import At, Board, DesignError
from pcbdc.functions import I2C, IN, OUT, SPI, UART, USB2, Ground, Lines, Part, Supply


class Table:
    """Pads P0..P7: SPI instance pad // 4, role by pad % 4."""

    def allows(self, pad, kind, instance=None, role=None):
        n = int(pad[1:])
        return kind == 'gpio' or (kind == 'spi' and instance == n // 4 and role == ('rx', 'csn', 'sck', 'tx')[n % 4])


MCU = Part(
    'MCU',
    'X:MCU',
    ('VDD', 'GND', *(f'P{i}' for i in range(8))),
    functions=dict(supply=Supply(vdd='VDD', gnd='GND')),
    mux=Table(),
    mux_pads=[f'P{i}' for i in range(8)],
)
FLASH = Part(
    'FLASH',
    'X:SO8',
    range(1, 9),
    functions=dict(bus=SPI.peripheral(cs=1, miso=2, mosi=5, sck=6), supply=Supply(vdd=8, gnd=4)),
    nc=(3, 7),
)
SENSOR = Part('SENSOR', 'X:S', (1, 2, 3, 4), functions=dict(i2c=I2C(sda=1, scl=2), supply=Supply(vdd=3, gnd=4)))
RADIO = Part('RADIO', 'X:R', (1, 2, 3, 4), functions=dict(uart=UART(tx=1, rx=2), supply=Supply(vdd=3, gnd=4)))
R = Part('4.7k', 'X:R', (1, 2), kind='resistor', untyped=(1, 2))
RS = Part('33R', 'X:R', (1, 2), kind='resistor', untyped=(1, 2))
C = Part('100nF', 'X:C', (1, 2), kind='capacitor', untyped=(1, 2))


def board(*, swap_spi=False, pull=True, cap=True, spi_pads=('P0', 'P1', 'P2', 'P3'), uart_crossed=True):
    b = Board('t', 30, 30, 2, root='.')
    n = {k: b.net(k) for k in ('3V3', 'GND', 'SCK', 'SCK_F', 'MOSI', 'MISO', 'CS', 'SDA', 'SCL', 'TX', 'RX')}
    mcu = b.add(MCU, 'U1', At(5, 5), 'm').pins(
        VDD=n['3V3'],
        GND=n['GND'],
        P0=n['MISO'],
        P1=n['CS'],
        P2=n['SCK'],
        P3=n['MOSI'],
        P4=n['SDA'],
        P5=n['SCL'],
        P6=n['TX'],
        P7=n['RX'],
    )
    sck, mosi = ('MOSI', 'SCK_F') if swap_spi else ('SCK_F', 'MOSI')
    flash = b.add(FLASH, 'U2', At(15, 5), 'm').pins(
        **{'1': n['CS'], '2': n['MISO'], '3': None, '4': n['GND'], '5': n[mosi], '6': n[sck], '7': None, '8': n['3V3']}
    )
    b.add(RS, 'R1', At(10, 5), 'm').pins(**{'1': n['SCK'], '2': n['SCK_F']})
    b.series('R1')
    sensor = b.add(SENSOR, 'U3', At(15, 15), 'm').pins(**{'1': n['SDA'], '2': n['SCL'], '3': n['3V3'], '4': n['GND']})
    radio = b.add(RADIO, 'U4', At(5, 15), 'm')
    radio.supply.on(vdd=n['3V3'], gnd=n['GND'])
    radio.uart.on(**(dict(tx=n['RX'], rx=n['TX']) if uart_crossed else dict(tx=n['TX'], rx=n['RX'])))
    b.add(R, 'R2', At(20, 15), 'm').pins(**{'1': n['3V3'], '2': n['SDA']})
    if pull:
        b.add(R, 'R3', At(22, 15), 'm').pins(**{'1': n['3V3'], '2': n['SCL']})
    if cap:
        b.add(C, 'C1', At(20, 5), 'm').pins(**{'1': n['3V3'], '2': n['GND']})
    miso, cs, sck_pad, mosi_pad = spi_pads
    b.connect(
        'flash', mcu.use('spi', SPI.controller(miso=miso, cs=cs, sck=sck_pad, mosi=mosi_pad), instance=0), flash.bus
    )
    b.connect('sensor', mcu.use('i2c', I2C(sda='P4', scl='P5'), via='gpio'), sensor.i2c)
    b.connect('radio', mcu.use('uart', UART(tx='P6', rx='P7'), via='gpio'), radio.uart)
    return b, {r['id']: r for r in b.function_report()}


class Functions(unittest.TestCase):
    def test_part_definition_claims_every_pad_once(self):
        with self.assertRaises(DesignError):
            Part('X', 'X:X', (1, 2, 3), functions=dict(i2c=I2C(sda=1, scl=2)))  # pad 3 unclaimed
        with self.assertRaises(DesignError):
            Part('X', 'X:X', (1, 2), functions=dict(i2c=I2C(sda=1, scl=2), g=Ground(gnd=2)))  # pad 2 twice
        with self.assertRaises(DesignError):
            I2C(sda=1)  # required signal missing

    def test_clean_board_passes_and_serializes(self):
        b, rows = board()
        self.assertEqual(
            {k: r['status'] for k, r in rows.items() if r['status'] != 'pass'},
            {'function:part-data-review': 'unverified'},
        )
        self.assertEqual(len(rows['function:flash']['evidence']['met']), 4)  # sck met through the series resistor
        data = b.to_dict()
        self.assertEqual(data['design_intent']['functions']['links'][0]['ports'], ['U1.spi', 'U2.bus'])
        roles = {c['ref']: {k: p['role'] for k, p in c['pin_map'].items()} for c in data['components']}
        self.assertEqual(
            (roles['U2']['6'], roles['U2']['2'], roles['U1']['P2'], roles['U3']['1']),
            ('input', 'output', 'output', 'open_collector'),
        )
        self.assertEqual(roles['U1']['VDD'], 'passive')  # supply pads stay untyped in the IR
        ids = [r['id'] for r in data['design_intent']['requirements']]
        self.assertTrue(
            {'part:U1', 'function:flash', 'function:single-driver', 'function:part-data-review'} <= set(ids)
        )

    def test_swapped_signals_fail_with_a_hint(self):
        _, rows = board(swap_spi=True)
        self.assertEqual(rows['function:flash']['status'], 'fail')
        self.assertIn('it meets U2.bus.mosi', rows['function:flash']['reason'])

    def test_uart_must_cross(self):
        _, rows = board(uart_crossed=False)
        self.assertEqual(rows['function:radio']['status'], 'fail')
        self.assertEqual(rows['function:single-driver']['status'], 'fail')

    def test_pad_capability(self):
        _, rows = board(spi_pads=('P0', 'P1', 'P3', 'P2'))  # sck and mosi on each other's pads
        self.assertEqual(rows['part:U1']['status'], 'fail')
        self.assertIn('cannot be spi0 sck', rows['part:U1']['reason'])

    def test_implied_pull_up_and_decoupling(self):
        _, rows = board(pull=False)
        self.assertIn('no pull-up', rows['part:U3']['reason'])
        _, rows = board(cap=False)
        self.assertTrue(all('no capacitor' in rows[k]['reason'] for k in ('part:U1', 'part:U2', 'part:U3', 'part:U4')))

    def test_unwired_and_unused(self):
        b = Board('t', 30, 30, 2, root='.')
        n = {k: b.net(k) for k in ('3V3', 'GND')}
        s = b.add(SENSOR, 'U3', At(5, 5), 'm').pins(**{'1': None, '2': None, '3': n['3V3'], '4': n['GND']})
        b.add(C, 'C1', At(9, 5), 'm').pins(**{'1': n['3V3'], '2': n['GND']})
        self.assertIn('i2c: not wired and not declared unused', b.function_report()[0]['reason'])
        s.unused('i2c')
        self.assertEqual(b.function_report()[0]['status'], 'pass')

    def test_pads_of_one_signal_must_share_a_net(self):
        conn = Part(
            'USB', 'X:U', ('A6', 'B6', 'A7', 'B7'), functions=dict(usb=USB2.wire(dp=('A6', 'B6'), dm=('A7', 'B7')))
        )
        b = Board('t', 30, 30, 2, root='.')
        n = {k: b.net(k) for k in ('DP', 'DM', 'X')}
        b.add(conn, 'J1', At(5, 5), 'm').pins(A6=n['DP'], B6=n['X'], A7=n['DM'], B7=n['DM'])
        self.assertIn('on different nets', b.function_report()[0]['reason'])

    def test_connect_binds_unbound_mates_and_swap_members(self):
        b = Board('t', 30, 30, 2, root='.')
        n = {k: b.net(k) for k in ('SDA', 'SCL')}
        a = b.add(SENSOR, 'U1', At(5, 5), 'm')
        c = b.add(SENSOR, 'U2', At(15, 5), 'm')
        a.i2c.on(sda=n['SDA'], scl=n['SCL'])
        b.connect('bus', a.i2c, c.i2c)
        self.assertIs(c.component.connections['1'], n['SDA'])
        bank = Part('BANK', 'X:B', (1, 2, 3), functions=dict(keys=Lines(IN, swappable=True, k1=1, k2=2, k3=3)))
        self.assertEqual(b.add(bank, 'U5', At(5, 15), 'm').swap_members('keys'), ('U5', (1, 2, 3)))
        with self.assertRaises(DesignError):
            a.swap_members('i2c')

    def test_two_outputs_on_one_net(self):
        drv = Part('DRV', 'X:D', (1,), functions=dict(out=Lines(OUT, y=1)))
        b = Board('t', 30, 30, 2, root='.')
        net = b.net('N')
        b.add(drv, 'U1', At(5, 5), 'm').pins(**{'1': net})
        b.add(drv, 'U2', At(9, 5), 'm').pins(**{'1': net})
        rows = {r['id']: r for r in b.function_report()}
        self.assertEqual(rows['function:single-driver']['status'], 'fail')

    def test_receipts(self):
        from pcbdc.functions import collect, markdown

        b, _ = board(swap_spi=True)
        data = collect(b)
        self.assertEqual((data['summary']['errors'], data['summary']['links_checked']), (2, 3))
        flash = next(p for p in data['parts'] if p['ref'] == 'U2')
        sda = next(
            s
            for p in data['parts']
            if p['ref'] == 'U3'
            for f in p['functions']
            for s in f['signals']
            if s['signal'] == 'sda'
        )
        self.assertEqual([(t['ref'], t['pad'], t['signal']) for t in sda['targets']], [('U1', 'P4', 'i2c.sda')])
        self.assertEqual([(x['kind'], x['ohms']) for x in sda['support']], [('pull-up', 4700.0)])
        vdd = next(s for f in flash['functions'] for s in f['signals'] if s['signal'] == 'vdd')
        self.assertAlmostEqual(vdd['decoupling']['total_farads'], 100e-9)
        text = markdown(data)
        self.assertIn('| **ERROR** | `function:flash` |', text)
        self.assertIn('series R1 33R', text)


if __name__ == '__main__':
    unittest.main()
