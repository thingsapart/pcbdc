# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Circuit devices, evidence and netlists (pcbdc/circuit: devices, kinds, netlist, testing; docs/circuit/internals.md
3, 4)."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcbdc.board import At, Board, DesignError, InRegion, Pin, PowerRail
from pcbdc.circuit import (
    Device,
    Evidence,
    Netlist,
    array,
    bjt,
    capacitor,
    claim,
    connector,
    diode,
    ic,
    link,
    nmos,
    pmos,
    port,
    resistor,
    switch,
)
from pcbdc.circuit.devices import dump, load
from pcbdc.circuit.graph import part
from pcbdc.circuit.testing import refit, remove, rewire, set_value, strip_evidence, swap_pads
from pcbdc.functions import IN, Lines, Part, Supply

FOOTPRINTS = Path(__file__).parent / 'project/designs/assets/fixture/footprints/Interop'

EV_NFET = Evidence(
    'Maker',
    '2N7002',
    'SOT-23',
    source='datasheet rev C: p.1 pinning, p.2 characteristics',
    reviewed='name 2026-11-23',
    checked=('pads', 'electrical'),
    lcsc=('C8545',),
)
EV_IMU = Evidence(
    'Maker',
    'IMU-16X',
    'LGA-14',
    source='datasheet rev 4',
    reviewed='name 2026-11-22',
    checked=('pads', 'electrical', 'mechanical'),
    lcsc=('C111',),
).also(
    'IMU-V',
    source='register drivers; own datasheet not obtained',
    reviewed='name 2026-11-23',
    checked=('pads',),
    open={'pads': (2, 3)},
    lcsc=('C17496470',),
)
NFET = nmos(
    g=1,
    s=2,
    d=3,
    vgs_th=(1.0, 2.5),
    vgs_on=4.5,
    rds_on=5.0,
    vgs_max=20,
    vds_max=60,
    height_mm=(1.0, 1.12),
    evidence=EV_NFET,
)
IMU = ic(
    {name: port(pad, 'input') for name, pad in (('sdo', 2), ('cs', 3), ('scl', 12), ('sda', 13), ('int', 14))},
    evidence=EV_IMU,
)
FIT_16X, FIT_V = dict(mpn='IMU-16X', lcsc='C111'), dict(mpn='IMU-V', lcsc='C17496470')

R = lambda value: Part(value, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2))
FET = Part('2N7002', 'Interop:Bus3', (1, 2, 3), untyped=(1, 2, 3), device=NFET)
LOAD = Part('LOAD', 'Interop:Bus3', (1, 2, 3), functions=dict(supply=Supply(vdd=1, gnd=2), enable=Lines(IN, en=3)))


def build(board=None):
    b = board or Board('circuit', 30, 30, 2, root='.')
    n = {k: b.net(k) for k in ('3V3', 'GND', 'CTRL', 'OUT', 'OUT_R')}
    b.add(FET, 'Q1', At(5, 5), 'm').pins(**{'1': n['CTRL'], '2': n['GND'], '3': n['OUT']})
    b.add(R('10k'), 'R1', At(10, 5), 'm').pins(**{'1': n['3V3'], '2': n['OUT']})
    b.add(R('33R'), 'R2', InRegion((12, 4, 16, 8)), 'm').pins(**{'1': n['OUT'], '2': n['OUT_R']})
    b.add(LOAD, 'U1', At(20, 5), 'm').pins(**{'1': n['3V3'], '2': n['GND'], '3': n['OUT_R']})
    b.part('D1', 'LED', 'Interop:Quad', {'A': Pin('1'), 'K': Pin('2')}, At(25, 5), 'm').pins(A=n['OUT'], K=None)
    b.series('R2')
    b.power_source('U1.1', volts=3.3, capacity_a=0.5)
    b.sourcing('Q1', manufacturer='Maker', mpn='2N7002')
    b.supplier('Q1', lcsc='C8545', jlc_class='Basic')
    return b


class Devices(unittest.TestCase):
    def test_constructors_state_roles_by_pad(self):
        self.assertEqual(
            (NFET.kind, NFET.roles, NFET.height_mm), ('nmos', dict(g=('1',), s=('2',), d=('3',)), (1.0, 1.12))
        )
        self.assertEqual(pmos(g=1, s=2, d=(5, 6, 7, 8)).roles['d'], ('5', '6', '7', '8'))
        self.assertEqual((bjt(b=1, c=3, e=2).kind, bjt('pnp', b=1, c=3, e=2).kind), ('npn', 'pnp'))
        self.assertEqual(resistor().pads(), ['1', '2'])
        self.assertEqual(connector((1, 2, 3)).props['order'], ['1', '2', '3'])
        self.assertEqual(connector({'1': 1, '2': 2, 'shell': ('S1', 'S2')}, order=(2, 1)).roles['shell'], ('S1', 'S2'))
        dual = array(NFET, q2=nmos(g=5, s=4, d=6))
        self.assertEqual(sorted(dual.roles), ['1.d', '1.g', '1.s', 'q2.d', 'q2.g', 'q2.s'])
        self.assertEqual(dual.members()['q2'].roles, dict(g=('5',), s=('4',), d=('6',)))
        for bad in (
            lambda: Device('valve', dict(a=1)),
            lambda: Device('nmos', dict(g=1, s=2)),
            lambda: diode(a=1, k=2, style='x'),
            lambda: nmos(g=1, s=2, d=3, height_mm=(2, 1)),
            lambda: array(a=array(NFET)),
            lambda: port(1, 'bidir'),
            lambda: ic(dict(a=port(1, 'input')), passes=[dict(a='a', b='z')]),
            lambda: connector((1, 2), order=(3,)),
            lambda: Evidence('M', 'X', 'P', source='s', checked=('pinout',)),
            lambda: Evidence('M', 'X', 'P', source='s', checked=('pads',), open={'electrical': ('vf',)}),
        ):
            with self.assertRaises(DesignError):
                bad()

    def test_json_round_trip(self):
        devices = dict(
            Q1=NFET,
            U5=IMU,
            D1=diode(a=2, k=1, style='tvs', vf=(0.6, 1.0), bidirectional=True),
            C1=capacitor(farads=1e-6, polarised=True),
            FB1=link(i_max=0.5),
            SW1=switch(a=(1, 2), b=(3, 4)),
            J1=connector((1, 2, 3), contact_side='top', rated_a=0.5),
            Q2=array(NFET, pmos(g=5, s=4, d=6)),
            U2=ic(
                dict(vin=port(1, 'supply'), out=port(5, 'analog'), en=port(3, 'input', vih=1.2, supply='vin')),
                passes=[dict(a='vin', b='out', control='en', ohms=0.1)],
            ),
        )
        text = json.dumps(dump(devices), sort_keys=True)
        back = load(json.loads(text))
        self.assertEqual(back, devices)
        self.assertEqual(json.dumps(dump(back), sort_keys=True), text)
        self.assertEqual(back['U5'].evidence.siblings[0].open, {'pads': ('2', '3')})
        self.assertEqual(Evidence.from_dict(EV_IMU.to_dict()), EV_IMU)

    def test_symmetric_two_terminal_devices_need_no_pads_claim(self):
        self.assertEqual(claim('R1', resistor(), None, 'pads')['status'], 'verified')  # rule 4: no identity needed
        for device in (link(), capacitor(), diode(a=1, k=2, bidirectional=True)):
            self.assertTrue(device.symmetric)
        for device in (
            capacitor(polarised=True),
            diode(a=1, k=2),
            switch(a=(1, 2), b=(3, 4)),
            NFET,
            array(resistor(), resistor(3, 4)),
        ):
            self.assertFalse(device.symmetric)
        self.assertEqual(
            claim('R1', resistor(i_max=0.1), dict(mpn='X'), 'electrical')['reason'],
            'R1: the device model has no evidence',
        )

    def test_fitted_identity_decides_which_evidence_applies(self):
        self.assertEqual(claim('D3', None, None, 'pads')['reason'], 'D3 has no device model')
        self.assertEqual(
            claim('Q7', NFET, None, 'pads'),
            dict(ref='Q7', claim='pads', status='unverified', reason='Q7: no fitted part declared'),
        )  # rule 1
        self.assertEqual(
            claim('Q7', nmos(g=1, s=2, d=3), dict(mpn='2N7002'), 'pads')['reason'],
            'Q7: the device model has no evidence',
        )
        other = claim('U5', IMU, dict(mpn='IMU-X', lcsc='C999'), 'pads')  # rule 2
        self.assertEqual(
            (other['status'], other['reason']),
            (
                'unverified',
                'U5: fitted IMU-X (C999); evidence is for IMU-16X, IMU-V: re-review pads, electrical, mechanical',
            ),
        )
        self.assertEqual(
            claim('Q1', NFET, dict(mpn='BSS138'), 'electrical')['reason'],
            'Q1: fitted BSS138; evidence is for 2N7002: re-review pads, electrical, mechanical',
        )
        self.assertEqual(claim('Q1', NFET, dict(lcsc='C8545'), 'pads')['status'], 'verified')  # by LCSC code
        self.assertEqual(claim('Q1', NFET, dict(mpn='2N7002'), 'pads')['reason'], '2N7002: name 2026-11-23')

    def test_claims_are_per_claim_and_per_pad(self):
        for name in ('pads', 'electrical', 'mechanical'):  # rule 3
            self.assertEqual(claim('U5', IMU, FIT_16X, name)['status'], 'verified')
        self.assertEqual(claim('U5', IMU, FIT_V, 'pads', ('12', '13', '14'))['status'], 'verified')
        self.assertEqual(
            claim('U5', IMU, FIT_V, 'pads', ('2', '12'))['reason'],
            'U5 pad 2: pad map open (register drivers; own datasheet not obtained)',
        )
        self.assertEqual(
            claim('U5', IMU, FIT_V, 'pads')['reason'],
            'U5 pads 2, 3: pad map open (register drivers; own datasheet not obtained)',
        )
        self.assertEqual(claim('U5', IMU, FIT_V, 'electrical')['reason'], 'U5: electrical not checked for IMU-V')
        self.assertEqual(
            claim('Q1', NFET, dict(mpn='2N7002'), 'mechanical')['reason'], 'Q1: mechanical not checked for 2N7002'
        )
        draft = Evidence('Maker', 'X1', 'SOT-23', source='datasheet', checked=('pads',))
        self.assertEqual(
            claim('Q1', nmos(g=1, s=2, d=3, evidence=draft), dict(mpn='X1'), 'pads')['reason'],
            'Q1: evidence for X1 is not reviewed',
        )
        limits = Evidence(
            'Maker',
            'X1',
            'SOT-23',
            source='datasheet',
            reviewed='name',
            checked=('electrical',),
            open={'electrical': ('vgs_th',)},
        )
        fet = nmos(g=1, s=2, d=3, evidence=limits)
        self.assertEqual(claim('Q1', fet, dict(mpn='X1'), 'electrical', ('rds_on',))['status'], 'verified')
        self.assertEqual(
            claim('Q1', fet, dict(mpn='X1'), 'electrical', ('vgs_th',))['reason'],
            'Q1 vgs_th: electrical data open (datasheet)',
        )

    def test_part_carries_its_device(self):
        self.assertIs(FET.device, NFET)
        with self.assertRaisesRegex(DesignError, "device pads \\['3'\\] are not pads of the part"):
            Part('X', 'X:X', (1, 2), untyped=(1, 2), device=NFET)
        plain = Part('BSS', 'X:SOT', (1, 2, 3), untyped=(1, 2, 3))
        fitted = plain.with_device(NFET)
        self.assertEqual((plain.device, fitted.device, fitted.value, fitted.pads), (None, NFET, 'BSS', plain.pads))
        with self.assertRaises(DesignError):
            R('1k').with_device(NFET)
        self.assertEqual(Part('X', 'X:X', (1, 2, 3), untyped=(1, 2, 3), reviewed=EV_NFET).reviewed, EV_NFET.source)
        self.assertIsNone(
            Part('X', 'X:X', (1, 2, 3), untyped=(1, 2, 3), reviewed=EV_IMU.siblings[0]).reviewed
        )  # pads 2, 3 open
        self.assertEqual(Part('X', 'X:X', (1,), untyped=(1,), reviewed='datasheet p.3').reviewed, 'datasheet p.3')


class Netlists(unittest.TestCase):
    def test_source_netlist(self):
        n = Netlist.from_board(build())
        self.assertEqual((n.board, n.stage, n.variant, n.series), ('circuit', 'source', None, ['R2']))
        self.assertEqual(n.parts['Q1']['pads'], {'1': 'CTRL', '2': 'GND', '3': 'OUT'})
        self.assertEqual(n.parts['D1']['pads'], {'1': 'OUT', '2': None})  # by pad number; unbound is None
        self.assertEqual(
            n.parts['Q1']['fitted'], dict(manufacturer='Maker', mpn='2N7002', lcsc='C8545', origin='source')
        )
        self.assertIsNone(n.parts['R1']['fitted'])  # an MPN is never inferred
        self.assertEqual((n.parts['Q1']['box'], n.parts['R2']['box']), ((5, 5, 5, 5), (12, 4, 16, 8)))
        self.assertEqual(n.rails, {'3V3': 'supply', 'GND': 'ground'})  # from U1's supply function pads
        self.assertEqual({ref: d.kind for ref, d in n.devices.items()}, dict(Q1='nmos', R1='resistor', R2='resistor'))
        self.assertIs(n.devices['Q1'], NFET)
        self.assertNotIn('D1', n.devices)  # nothing inferred from value or footprint

    def test_declared_devices_come_first(self):
        led = diode(a=1, k=2, style='led')
        n = Netlist.from_board(build(), dict(D1=led, R1=resistor(tol=0.01)))
        self.assertEqual((n.devices['D1'], n.devices['R1'].props, n.devices['Q1']), (led, dict(tol=0.01), NFET))

    def test_rails_are_declared_never_matched_by_name(self):
        b = Board('rails', 30, 30, 2, root='.')
        n = {k: b.net(k) for k in ('VBUS', 'VSYS', 'AGND', 'SIG')}
        n['5V'] = b.net('5V', PowerRail(5, 4.75, 5.25, reference='AGND'))
        pins = lambda *names: {name: Pin(name) for name in names}
        b.part('J1', 'usb', 'X:J', pins('V', 'G'), At(1, 1), 'p').pins(V=n['VBUS'], G=n['AGND'])
        b.part('U1', 'buck', 'X:U', pins('1', '2', '3'), At(5, 1), 'p').pins(
            **{'1': n['VBUS'], '2': n['VSYS'], '3': n['SIG']}
        )
        self.assertEqual(
            Netlist.from_board(b).rails, {'5V': 'supply', 'AGND': 'ground'}
        )  # VBUS, VSYS: only names so far
        b.power_source('J1.V', volts=5, capacity_a=1)
        b.power_convert('U1', '1', '2', volts=3.8)
        b.rail(n['SIG'])
        self.assertEqual(
            Netlist.from_board(b).rails,
            {'5V': 'supply', 'AGND': 'ground', 'SIG': 'supply', 'VBUS': 'supply', 'VSYS': 'supply'},
        )

    def test_population_and_dnp(self):
        b = build()
        b.assemblies = ['A', 'B']
        b.components['R1'].population = 'A'
        plain, a, dnp = (
            Netlist.from_board(b),
            Netlist.from_board(b, variant='A'),
            Netlist.from_board(b, variant='A', dnp=('Q1',)),
        )
        self.assertEqual([n.parts['R1']['populated'] for n in (plain, a, dnp)], [False, True, True])
        self.assertEqual([n.parts['Q1']['populated'] for n in (plain, a, dnp)], [True, True, False])
        self.assertEqual((a.variants, dnp.dnp), (['A', 'B'], ['Q1']))
        self.assertEqual(len({plain.sha256, a.sha256, dnp.sha256}), 3)

    def test_selections_decide_the_fitted_identity_in_report_runs(self):
        selections = dict(
            schema_version=2,
            parts={
                'p1': dict(manufacturer='Other', mpn='BSS138', lcsc='C52895'),
                'p2': dict(manufacturer='Maker', mpn='2N7002', lcsc='C8545'),
            },
            assignments=dict(circuit={'Q1': dict(part='p1', board='circuit'), 'R1': dict(part='p2', board='circuit')}),
        )
        n = Netlist.from_board(build(), selections=selections)
        self.assertEqual(
            n.parts['Q1']['fitted'],
            dict(
                manufacturer='Other',
                mpn='BSS138',
                lcsc='C52895',
                origin='selections',
                source=dict(manufacturer='Maker', mpn='2N7002', lcsc='C8545'),
            ),
        )
        self.assertEqual(
            n.parts['R1']['fitted'], dict(manufacturer='Maker', mpn='2N7002', lcsc='C8545', origin='selections')
        )
        self.assertEqual(len(n.selections_sha256), 64)
        self.assertIsNone(Netlist.from_board(build()).selections_sha256)

    def test_mutations_change_a_copy(self):
        n = Netlist.from_board(build())
        before = n.sha256
        self.assertEqual(swap_pads('Q1', 2, 3)(n).parts['Q1']['pads'], {'1': 'CTRL', '2': 'OUT', '3': 'GND'})
        self.assertEqual(set_value('R1', '4k7')(n).parts['R1']['value'], '4k7')
        self.assertFalse(remove('R1')(n).parts['R1']['populated'])
        self.assertEqual(rewire('D1.2', 'GND')(n).parts['D1']['pads']['2'], 'GND')
        self.assertIsNone(rewire('Q1.1', None)(n).parts['Q1']['pads']['1'])
        self.assertEqual(
            (refit('Q1', mpn='OTHER')(n).parts['Q1']['fitted'], refit('Q1')(n).parts['Q1']['fitted']),
            (dict(mpn='OTHER'), None),
        )
        self.assertEqual((n.sha256, n.parts['Q1']['pads']['2'], n.parts['R1']['value']), (before, 'GND', '10k'))

    def test_refit_and_strip_evidence_downgrade_only_the_claims_named(self):
        n = Netlist(
            't',
            dict(
                Q1=part('2N7002', {1: 'G', 2: 'S', 3: 'D'}, fitted=dict(mpn='2N7002')),
                U5=part('IMU', {p: f'N{p}' for p in (2, 3, 12, 13, 14)}, fitted=FIT_16X),
            ),
            devices=dict(Q1=NFET, U5=IMU),
        )
        status = lambda net, ref, name, uses=None: claim(ref, net.devices[ref], net.parts[ref]['fitted'], name, uses)[
            'status'
        ]
        self.assertEqual(
            [status(n, 'Q1', c) for c in ('pads', 'electrical', 'mechanical')], ['verified', 'verified', 'unverified']
        )
        stripped = strip_evidence('Q1', 'electrical')(n)
        self.assertEqual([status(stripped, 'Q1', c) for c in ('pads', 'electrical')], ['verified', 'unverified'])
        self.assertEqual(status(stripped, 'U5', 'electrical'), 'verified')  # other parts untouched
        self.assertEqual(status(n, 'Q1', 'electrical'), 'verified')  # and so is the original
        bare = strip_evidence('Q1')(n)
        self.assertEqual((bare.devices['Q1'].evidence, bare.devices['Q1'].roles), (None, NFET.roles))
        sibling = refit('U5', **FIT_V)(n)  # borrowed data: pads 2, 3 open
        self.assertEqual(
            [status(sibling, 'U5', 'pads', pads) for pads in (('12', '13'), ('2',))], ['verified', 'unverified']
        )
        self.assertEqual([status(sibling, 'U5', c) for c in ('electrical', 'mechanical')], ['unverified', 'unverified'])
        self.assertEqual(status(sibling, 'Q1', 'pads'), 'verified')
        other = refit('U5', mpn='OTHER')(n)
        self.assertEqual([status(other, 'U5', c) for c in ('pads', 'electrical', 'mechanical')], ['unverified'] * 3)
        self.assertIn('re-review', claim('U5', IMU, other.parts['U5']['fitted'], 'pads', ('12',))['reason'])


SOURCE = """from tests.test_circuit_devices import build as parts
from pcbdc import Board, Fabrication, Outline, Stackup

def build():
    b = Board('circuit', outline=Outline(((0, 0), (30, 0), (30, 30), (0, 30))), stackup=Stackup(2), fabrication=Fabrication())
    b.footprints_from('footprints')
    return parts(b)
"""


def compiled(tmp):
    """(board, compiled design) of the fixture, built in a project under tmp with the fixture footprints."""
    from pcbdc.compiler import compile_design
    from pcbdc.project import Project

    root = Path(tmp)
    (root / 'boards').mkdir()
    shutil.copytree(FOOTPRINTS, root / 'assets/footprints/Interop')
    (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
    (root / 'boards/circuit.py').write_text(SOURCE)
    with mock.patch.dict(os.environ, {'KICAD10_3DMODEL_DIR': os.environ.get('KICAD10_3DMODEL_DIR', tmp)}):
        data, _ = compile_design('circuit', project=root)
        project = Project.open(root)
        with project.activate():
            board = project.module('circuit').build()
    return board, data


class CompiledNetlists(unittest.TestCase):
    def test_compiled_netlist_equals_the_source_netlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            board, data = compiled(tmp)
        source = Netlist.from_board(board)
        bare = Netlist.from_design(data, source.devices)  # compiled without the record
        self.assertEqual(
            (bare.stage, bare.parts['Q1']['pads'], bare.devices),
            ('compiled', source.parts['Q1']['pads'], source.devices),
        )
        self.assertEqual(
            (bare.rails, bare.parts['R2']['box'], bare.series), ({'3V3': 'supply'}, (12, 4, 16, 8), ['R2'])
        )  # power tree only
        intent = dict(json.loads(data['intent_json']), **json.loads(json.dumps(source.to_intent())))
        full = Netlist.from_design(dict(data, intent_json=json.dumps(intent)))
        self.assertEqual(full.to_dict(), source.to_dict())
        self.assertEqual((full.sha256, full.devices, full.variants), (source.sha256, source.devices, source.variants))
        self.assertEqual(
            {ref: p['box'] for ref, p in full.parts.items()}, {ref: p['box'] for ref, p in source.parts.items()}
        )

    def test_pin_swaps_move_nets_under_the_roles(self):
        from pcbdc import pin_plan

        with tempfile.TemporaryDirectory() as tmp:
            _, data = compiled(tmp)
        q1 = next(c for c in data['components'] if c['reference'] == 'Q1')
        pads = {data['pads'][i]['number']: i for i in range(q1['first_pad'], q1['first_pad'] + q1['pad_count'])}
        swapped = Netlist.from_design(pin_plan.apply(data, {pads['2']: pads['3'], pads['3']: pads['2']}))
        self.assertEqual(
            (swapped.stage, swapped.parts['Q1']['pads']), ('swapped', {'1': 'CTRL', '2': 'OUT', '3': 'GND'})
        )


if __name__ == '__main__':
    unittest.main()
