# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Components (pcbdc/components.py): a definition, its integration on a board, nesting and the netlist check."""

import unittest

from pcbdc.board import At, Board, DesignError, InRegion
from pcbdc.components import component
from pcbdc.functions import IN, PWR, USB2, Ground, Lines, Part, Supply

SWITCH = Part(
    'SW',
    'X:SOT',
    range(1, 7),
    functions=dict(supply=Supply(vdd=1, gnd=2), enable=Lines(IN, en=3), output=Lines(PWR, out=6)),
    untyped=(4, 5),
)
SOCKET = Part(
    'USB',
    'X:USB',
    ('VBUS', 'DP', 'DM', 'GND'),
    functions=dict(usb=USB2.wire(dp='DP', dm='DM'), ground=Ground(gnd='GND')),
    untyped=('VBUS',),
)
MCU = Part(
    'MCU',
    'X:MCU',
    ('VDD', 'GND', 'DP', 'DM', 'P0', 'P1'),
    functions=dict(supply=Supply(vdd='VDD', gnd='GND'), usb=USB2.host(dp='DP', dm='DM')),
    mux=type('T', (), dict(allows=lambda *a, **k: True))(),
    mux_pads=('P0', 'P1'),
)
R = lambda value: Part(value, 'X:R', (1, 2), kind='resistor', untyped=(1, 2))
C = lambda value: Part(value, 'X:C', (1, 2), kind='capacitor', untyped=(1, 2))


@component(
    'limited switch',
    terminals=dict(vin='supply', gnd='ground', en='enable', out='output', fault='flag'),
    optional=('fault',),
)
def limited_switch(c, *, limit='51k'):
    """Load switch with its limit resistor, off by default."""
    n = c.nets
    c.add('U', SWITCH).pins(**{'1': n.vin, '2': n.gnd, '3': n.en, '4': n.get('fault'), '5': n.ILIM, '6': n.out})
    c.add('R_ILIM', R(limit)).pins(**{'1': n.ILIM, '2': n.gnd})
    c.add('R_EN_PD', R('100k')).pins(**{'1': n.en, '2': n.gnd})
    c.add('C_IN', C('100nF')).pins(**{'1': n.vin, '2': n.gnd})
    c.pulled('U.3', 'down', reason='off by default')


@component('host port', terminals=dict(v5='supply', gnd='ground', dp='D+', dm='D-', enable='VBUS enable'))
def host_port(c, *, limit='51k'):
    n = c.nets
    j = c.add('J', SOCKET).pins(VBUS=n.VBUS, DP=n.dp, DM=n.dm, GND=n.gnd)
    c.integrate(limited_switch(limit=limit), 'SW', connect=dict(vin='v5', gnd='gnd', en='enable', out='VBUS'))
    c.export('usb', j.usb)


@component('processor', terminals=dict(v3='supply', gnd='ground', dp='D+', dm='D-'))
def processor(c):
    n = c.nets
    c.add('U', MCU).pins(VDD=n.v3, GND=n.gnd, DP=n.dp, DM=n.dm)
    c.main('U')
    c.add('C_HF', C('100nF')).pins(**{'1': n.v3, '2': n.gnd})


def board(**host):
    b = Board('t', 40, 40, 2, root='.')
    n = {k: b.net('N:' + k) for k in ('5V', '3V3', 'GND', 'DP', 'DM', 'EN')}

    class Space(dict):
        def __missing__(self, name):
            self[name] = b.net('N:' + name)
            return self[name]

    space = Space(n)
    mcu = b.integrate(
        processor, 'CPU', space, connect=dict(v3='3V3', gnd='GND', dp='DP', dm='DM'), where=At(5, 5), module='cpu'
    )
    mcu.pins(P0=space['EN']).leave_open()
    mcu.use('enable', Lines('out', en='P0'))
    port = b.integrate(
        host_port(**host),
        'HOST',
        space,
        connect=dict(v5='5V', gnd='GND', dp='DP', dm='DM', enable='EN'),
        place={'J': At(30, 5), 'SW.U': At(20, 5)},
        where=InRegion((10, 10, 30, 30)),
        refs={'J': 'J_USB_HOST'},
        group='Host port with its switch',
    )
    b.route_net(space['DP'], layers=['F.Cu'], width_mm=0.2)
    b.route_net(space['DM'], layers=['F.Cu'], width_mm=0.2)
    b.diff_pair(space['DP'], space['DM'], gap_mm=0.2, max_skew_mm=1, max_uncoupled_mm=5, reason='pair')
    b.connect('usb', mcu.usb, port.usb, reason='host port')
    return b, space, mcu, port


class Components(unittest.TestCase):
    def test_names_nets_and_placement_come_from_the_integration(self):
        b, n, mcu, port = board()
        self.assertEqual(port.ref('J'), 'J_USB_HOST')
        self.assertEqual(
            (port.ref('SW.U'), port.ref('SW.R_ILIM'), port.pin('SW.U.6')),
            ('U_HOST_SW', 'R_HOST_SW_ILIM', 'U_HOST_SW.6'),
        )
        self.assertEqual(mcu.ref('U'), 'U_CPU')
        self.assertEqual(port.net('VBUS').name, 'N:HOST_VBUS')
        self.assertEqual(port.children['SW'].net('ILIM').name, 'N:HOST_SW_ILIM')
        self.assertIs(b.components['U_HOST_SW'].connections['6'], port.net('VBUS'))  # child terminal = parent inner net
        self.assertEqual(b.components['U_HOST_SW'].placement, At(20, 5))
        self.assertIsInstance(b.components['R_HOST_SW_ILIM'].placement, InRegion)
        self.assertEqual(b.components['U_HOST_SW'].value, 'SW')
        self.assertIsNone(b.components['U_HOST_SW'].connections['4'])  # optional terminal left open
        self.assertIsNone(b.components['U_CPU'].connections['P1'])  # leave_open
        self.assertTrue(b.components['R_HOST_SW_ILIM'].source['path'].endswith('test_components.py'))
        self.assertEqual(
            sorted(port.refs()), ['C_HOST_SW_IN', 'J_USB_HOST', 'R_HOST_SW_EN_PD', 'R_HOST_SW_ILIM', 'U_HOST_SW']
        )
        self.assertEqual(b.intent['functional_groups'][0]['members'], port.refs())

    def test_checks_pass_and_are_recorded(self):
        b, *_ = board(limit='47k')
        rows = {r['id']: r for r in b.component_report()}
        self.assertEqual(
            {k: r['status'] for k, r in rows.items()},
            {'component:CPU': 'pass', 'component:HOST': 'pass', 'component:HOST_SW': 'pass'},
        )
        self.assertEqual({r['id']: r['status'] for r in b.function_report() if r['status'] == 'fail'}, {})
        data = b.to_dict()['design_intent']
        ids = {r['id'] for r in data['requirements']}
        self.assertTrue(
            {'component:CPU', 'component:HOST', 'component:HOST_SW', 'pulled-down:U_HOST_SW.3', 'function:usb'} <= ids
        )
        record = {c['name']: c for c in data['components']}
        self.assertEqual(record['HOST_SW']['parent'], 'HOST')
        self.assertEqual(record['HOST_SW']['params'], {'limit': '47k'})
        self.assertEqual(record['HOST_SW']['terminals']['out'], 'N:HOST_VBUS')
        self.assertEqual(record['HOST']['ports'], {'usb': 'J_USB_HOST.usb'})
        self.assertEqual(b.components['R_HOST_SW_ILIM'].value, '47k')
        self.assertEqual(b.documentation['functional_blocks']['U_HOST_SW'], 'host/sw')

    def test_inner_nets_stay_inside(self):
        b, n, mcu, port = board()
        b.add(R('1k'), 'R_TAP', At(35, 35), 'x').pins(**{'1': port.net('VBUS'), '2': n['GND']})
        rows = {r['id']: r for r in b.component_report()}
        self.assertEqual(rows['component:HOST']['status'], 'fail')
        self.assertIn('R_TAP.1', rows['component:HOST']['reason'])
        self.assertEqual(rows['component:HOST_SW']['status'], 'pass')

    def test_terminal_must_be_used_and_bound(self):
        @component('idle', terminals=dict(a='used', b='never used'))
        def idle(c):
            c.add('R', R('1k')).pins(**{'1': c.nets.a, '2': c.nets.X})
            c.add('R2', R('1k')).pins(**{'1': c.nets.X, '2': c.nets.a})

        b = Board('t', 20, 20, 2, root='.')
        with self.assertRaises(DesignError):
            b.integrate(idle, 'A', connect=dict(a='A'), where=At(1, 1))  # terminal b unconnected
        with self.assertRaises(DesignError):
            b.integrate(idle, 'A', connect=dict(a='A', b='B', c='C'), where=At(1, 1))  # unknown terminal
        b.integrate(idle, 'A', connect=dict(a='A', b='B'), where=At(1, 1))
        row = b.component_report()[0]
        self.assertEqual(row['status'], 'fail')
        self.assertIn('terminal b', row['reason'])

    def test_definition_errors(self):
        b = Board('t', 20, 20, 2, root='.')
        with self.assertRaises(DesignError):
            limited_switch(limt='1k')  # unknown parameter
        with self.assertRaises(DesignError):
            b.integrate(limited_switch, 'S', connect=dict(vin='V', gnd='G', en='E', out='O'))  # no placement
        b = Board('t', 20, 20, 2, root='.')
        b.integrate(limited_switch, 'S', connect=dict(vin='V', gnd='G', en='E', out='O'), where=At(1, 1))
        with self.assertRaises(DesignError):
            b.integrate(
                limited_switch, 'S', connect=dict(vin='V', gnd='G', en='E', out='O'), where=At(1, 1)
            )  # duplicate instance

    def test_cell_uses_local_names(self):
        b, n, mcu, port = board()
        port.children['SW'].cell(
            'U',
            {'R_ILIM': (1.0, 2.0, 90)},
            reason='limit resistor at its pin',
            tracks=[('ILIM', 0.2, [(0, 0), (1, 2)])],
            exits=('U.6',),
        )
        cell = b.intent['cells'][0]
        self.assertEqual(
            (cell['owner'], list(cell['slots']), cell['tracks'][0]['net'], cell['exits']),
            ('U_HOST_SW', ['R_HOST_SW_ILIM'], 'N:HOST_SW_ILIM', ['U_HOST_SW.6']),
        )


@component('switch with its layout', terminals=dict(vin='supply', gnd='ground', en='enable', out='output'))
def laid_out_switch(c):
    n = c.nets
    c.add('U', SWITCH).pins(**{'1': n.vin, '2': n.gnd, '3': n.en, '4': None, '5': n.ILIM, '6': n.out})
    c.add('R_ILIM', R('51k')).pins(**{'1': n.ILIM, '2': n.gnd})
    c.add('C_IN', C('100nF')).pins(**{'1': n.vin, '2': n.gnd})
    c.reference_cell(
        'U',
        {'C_IN': (-3.0, 0.0, 270), 'R_ILIM': (1.0, 3.0, 90)},
        area=(-4, -2, 3, 4),
        reason='capacitor at the input pin',
    )
    c.reference_escape_room('U', sides=('E',), depth_mm=1.0, reason='output side')


class ReferenceCells(unittest.TestCase):
    def build(self, **options):
        b = Board('t', 40, 30, 2, root='.')
        x = b.integrate(
            laid_out_switch,
            'A',
            connect=dict(vin='5V', gnd='GND', en='EN', out='OUT'),
            place={'U': InRegion((10, 10, 30, 20), rotations=(0, 90))},
            where=InRegion((0, 0, 5, 5)),
            **options,
        )
        return b, x

    def test_recorded_but_not_applied_by_default(self):
        b, x = self.build()
        self.assertNotIn('cells', b.intent)
        self.assertEqual(b.components['C_A_IN'].placement.rect, (0, 0, 5, 5))
        self.assertNotIn('escape_room', b.intent)
        self.assertEqual(
            x.summary()['reference_layout'],
            dict(applied=False, escape_rooms=['U'], cells=[dict(owner='U', parts=['C_IN', 'R_ILIM'])]),
        )

    def test_applied_members_follow_the_owner(self):
        b, x = self.build(layout=True)
        (cell,) = b.intent['cells']
        self.assertEqual(
            (cell['owner'], cell['slots']), ('U_A', {'C_A_IN': [-3000000, 0, 270], 'R_A_ILIM': [1000000, 3000000, 90]})
        )
        member = b.components['C_A_IN'].placement
        self.assertEqual((member.rect, member.rotations), ((0, 0, 40, 30), (0, 90, 180, 270)))
        self.assertEqual(b.components['U_A'].placement.rect, (10, 10, 30, 20))
        self.assertTrue(any(e['reason'].startswith('cell:') and e['anchor'] == 'U_A' for e in b.physical['exclusions']))
        self.assertEqual(b.intent['escape_room']['U_A'], dict(depth_nm=1000000, sides=['E'], reason='output side'))

    def test_escape_room_arguments(self):
        b, _ = self.build()
        b.escape_room('U_A', reason='x')
        for bad in (dict(depth_mm=0), dict(sides=('up',)), dict(sides=())):
            with self.assertRaises(DesignError):
                b.escape_room('U_A', reason='x', **bad)
        with self.assertRaises(DesignError):
            b.escape_room('U_NONE', reason='x')


class EscapeBands(unittest.TestCase):
    """compiler.escape_rooms on a synthetic 12-pad quad package with a centre pad."""

    def bands(self, **spec):
        from pcbdc.intent import escape_rooms

        pads = []

        def pad(x, y, w, h, net=0):
            pads.append(
                dict(
                    kind='Smd',
                    angle_udeg=0,
                    size=dict(x=w, y=h),
                    local=dict(x=x, y=y),
                    copper_offset=dict(x=0, y=0),
                    net=net,
                )
            )

        for k in (-1, 0, 1):
            pad(k * 500_000, -1_500_000, 250_000, 800_000)  # N
            pad(k * 500_000, 1_500_000, 250_000, 800_000, net=-1 if k else 0)  # S: one connected pad
            pad(-1_500_000, k * 500_000, 800_000, 250_000)  # W
            pad(1_500_000, k * 500_000, 800_000, 250_000)  # E
        pad(0, 0, 1_600_000, 1_600_000)  # centre pad: no row
        part = dict(
            reference='U1',
            first_pad=0,
            pad_count=len(pads),
            pose=dict(bottom=False, x=0, y=0, angle_udeg=0),
            domain=dict(kind='Region'),
            courtyard=[],
        )
        declared = dict(U1=dict(dict(depth_nm=None, sides=None, reason='test'), **spec))
        return escape_rooms(declared, [part], pads, dict(track_width_nm=150_000, clearance_nm=150_000), 3)[0]

    def test_one_band_per_connected_row(self):
        bands = self.bands()
        self.assertEqual(len(bands), 4)
        north = next(b for b in bands if 'side N' in b['reason'])
        xs = [v['x'] for v in north['polygon']['vertices']]
        ys = [v['y'] for v in north['polygon']['vertices']]
        # three pads: two lanes of 0.3 mm = 0.6 mm deep, from the pads' outer end at y = -1.9 mm
        self.assertEqual((min(ys), max(ys)), (-2_500_000, -1_900_000))
        self.assertEqual((min(xs), max(xs)), (-925_000, 925_000))
        south = next(b for b in bands if 'side S' in b['reason'])
        self.assertIn('1 pads', south['reason'])
        self.assertTrue(
            all(b['reason'].startswith('escape: ') and b['anchor'] == 0 and b['side'] == 'F' for b in bands)
        )

    def test_sides_and_depth(self):
        (band,) = self.bands(sides=['E'], depth_nm=1_000_000)
        xs = [v['x'] for v in band['polygon']['vertices']]
        self.assertEqual((min(xs), max(xs)), (1_900_000, 2_900_000))
        with self.assertRaises(ValueError):
            from pcbdc.intent import escape_rooms

            escape_rooms(
                dict(U9=dict(depth_nm=None, sides=None, reason='x')), [], [], dict(track_width_nm=1, clearance_nm=1), 1
            )


class CellChecks(unittest.TestCase):
    """intent.cells on synthetic parts: 2 x 2 mm owner, 1 x 0.5 mm passives, a fixed neighbour."""

    RULES = dict(track_width_nm=150_000, clearance_nm=150_000)
    OUTLINE = dict(
        vertices=[dict(x=0, y=0), dict(x=40_000_000, y=0), dict(x=40_000_000, y=30_000_000), dict(x=0, y=30_000_000)]
    )

    @staticmethod
    def part(ref, w, h, at=None, rot=0):
        box = [
            dict(x=-w // 2, y=-h // 2),
            dict(x=w // 2, y=-h // 2),
            dict(x=w // 2, y=h // 2),
            dict(x=-w // 2, y=h // 2),
        ]
        return dict(
            reference=ref,
            first_pad=0,
            pad_count=0,
            courtyard=[dict(vertices=box)],
            pose=dict(x=at[0] if at else 0, y=at[1] if at else 0, angle_udeg=rot * 1_000_000, bottom=False),
            domain=dict(kind='Fixed' if at else 'Region'),
        )

    def run_cells(self, cell, owner_at=None, rot=0, extra=()):
        from pcbdc.intent import cells

        parts = [
            self.part('U1', 2_000_000, 2_000_000, owner_at, rot),
            self.part('C1', 1_000_000, 500_000),
            self.part('C2', 1_000_000, 500_000),
            *extra,
        ]
        return cells([cell], parts, [], [], self.RULES, self.OUTLINE)

    def test_auto_area_covers_parts_and_copper(self):
        cell = dict(
            owner='U1',
            area='auto',
            slots={'C1': [2_000_000, 0, 90], 'C2': [0, -2_000_000, 0]},
            tracks=[dict(width_nm=400_000, points=[[0, 1_000_000], [0, 3_000_000]])],
            vias=[dict(at=[0, 3_000_000], diameter_nm=600_000)],
        )
        (area, lane, hole), findings = self.run_cells(cell)
        box = lambda e: (
            min(v['x'] for v in e['polygon']['vertices']),
            min(v['y'] for v in e['polygon']['vertices']),
            max(v['x'] for v in e['polygon']['vertices']),
            max(v['y'] for v in e['polygon']['vertices']),
        )
        # bodies: C1 turned by 90 reaches x = 2.25, C2 reaches y = -2.25, the owner y = 1
        self.assertEqual(box(area), (-1_000_000, -2_250_000, 2_250_000, 1_000_000))
        # the track leaves the bodies' box: a lane for it and one for the via at its end
        self.assertEqual(box(lane), (-350_000, 650_000, 350_000, 3_350_000))  # copper plus 0.15 mm clearance
        self.assertEqual(box(hole), (-450_000, 2_550_000, 450_000, 3_450_000))
        self.assertIn('copper lane', lane['reason'])
        self.assertTrue(area['reason'].startswith('cell:') and area['anchor'] == 0)
        self.assertTrue(all(type(v[k]) is int for v in area['polygon']['vertices'] for k in 'xy'))
        self.assertEqual(findings, [])

    def test_overlapping_slots_are_reported(self):
        _, findings = self.run_cells(dict(owner='U1', slots={'C1': [2_000_000, 0, 0], 'C2': [2_400_000, 0, 0]}))
        self.assertEqual([f['text'] for f in findings], ['C1 and C2 overlap at their slots in the U1 cell'])
        _, findings = self.run_cells(dict(owner='U1', slots={'C1': [1_200_000, 0, 0]}))
        self.assertIn('U1 and C1 overlap', findings[0]['text'])

    def test_fixed_cell_meets_a_fixed_neighbour_or_the_edge(self):
        cell = dict(owner='U1', slots={'C1': [0, -2_000_000, 0]})
        neighbour = self.part('U2', 4_000_000, 4_000_000, at=(12_500_000, 10_000_000))
        # owner turned by 270: the slot at (0, -2) lands at (+2, 0) from the owner, inside U2's courtyard
        _, findings = self.run_cells(cell, owner_at=(8_500_000, 10_000_000), rot=270, extra=[neighbour])
        self.assertEqual(
            [f['text'] for f in findings], ['C1 at its slot in the fixed U1 cell overlaps the courtyard of fixed U2']
        )
        _, findings = self.run_cells(cell, owner_at=(8_500_000, 10_000_000), rot=0, extra=[neighbour])
        self.assertEqual(findings, [])
        _, findings = self.run_cells(cell, owner_at=(8_500_000, 1_500_000))
        self.assertEqual([f['text'] for f in findings], ['C1 at its slot in the fixed U1 cell leaves the board'])

    def test_copper_outside_the_reserved_area(self):
        from pcbdc.intent import cells

        cell = dict(
            owner='U1',
            slots={'C1': [2_000_000, 0, 0]},
            tracks=[dict(width_nm=200_000, points=[[0, 0], [0, 5_000_000]])],
            vias=[],
        )
        parts = [self.part('U1', 2_000_000, 2_000_000), self.part('C1', 1_000_000, 500_000)]
        area = lambda y2: dict(
            kind='component',
            anchor=0,
            reason='cell: area of the U1 cell',
            polygon=dict(
                vertices=[
                    dict(x=-2_000_000, y=-2_000_000),
                    dict(x=3_000_000, y=-2_000_000),
                    dict(x=3_000_000, y=y2),
                    dict(x=-2_000_000, y=y2),
                ]
            ),
        )
        _, findings = cells([cell], parts, [], [area(2_000_000)], self.RULES, self.OUTLINE)
        self.assertEqual(len(findings), 1)
        self.assertIn('track of the U1 cell', findings[0]['text'])
        lane = dict(
            kind='component',
            anchor=0,
            polygon=dict(
                vertices=[
                    dict(x=-500_000, y=1_500_000),
                    dict(x=500_000, y=1_500_000),
                    dict(x=500_000, y=5_500_000),
                    dict(x=-500_000, y=5_500_000),
                ]
            ),
        )
        _, findings = cells([cell], parts, [], [area(2_000_000), lane], self.RULES, self.OUTLINE)
        self.assertEqual(findings, [])

    def test_a_keepout_closed_to_the_owners_parts_is_named(self):
        """A part keep-out anchored to the owner but not the cell's own (board.exclude(..., anchor=owner)) refuses
        a member its slot in the placer: the compiler names the member, the keep-out and how deep it lies."""
        from pcbdc.intent import cells

        cell = dict(owner='U1', slots={'C1': [2_000_000, 0, 0]})
        parts = [self.part('U1', 2_000_000, 2_000_000), self.part('C1', 1_000_000, 500_000)]
        keep = lambda reason: dict(kind='component', anchor=0, reason=reason, polygon=dict(vertices=[
            dict(x=2_200_000, y=-1_000_000), dict(x=4_000_000, y=-1_000_000), dict(x=4_000_000, y=1_000_000),
            dict(x=2_200_000, y=1_000_000)]))  # fmt: skip
        _, findings = cells([cell], parts, [], [keep('antenna clearance')], self.RULES, self.OUTLINE)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'warning')
        self.assertIn(
            'C1 at its slot in the U1 cell lies 0.30 mm inside the keep-out "antenna clearance"', findings[0]['text']
        )
        _, findings = cells([cell], parts, [], [keep('cell: copper lane of the U1 cell')], self.RULES, self.OUTLINE)
        self.assertEqual(findings, [])

    def test_cell_keepouts_are_open_to_the_members(self):
        from pcbdc.board import At, Board
        from pcbdc.physical import Fabrication, Outline, Stackup

        b = Board('k', outline=Outline(((0, 0), (20, 0), (20, 20), (0, 20))), stackup=Stackup(2),
                  fabrication=Fabrication())  # fmt: skip
        from pcbdc.board import Pin

        b.part('U1', 'X', 'Interop:Quad', {'1': Pin('1')}, At(10, 10), 'main')
        b.part('C1', 'X', 'Interop:Quad', {'1': Pin('1')}, At(12, 10), 'main')
        b.cell('U1', {'C1': (2, 0, 0)}, reason='test', keepouts=[(1.5, -0.5, 2.5, 0.5)])
        lane = b.physical['exclusions'][-1]
        self.assertTrue(lane['reason'].startswith('cell:'), lane['reason'])  # the placer admits the owner's parts


class DefaultEscapeRooms(EscapeBands):
    def test_default_applies_by_pad_count_and_fanout_deepens(self):
        from pcbdc.intent import escape_rooms

        self.bands()  # builds nothing persistent; shape reused below
        pads = []
        for k in (-1, 0, 1):
            for x, y, w, h in (
                (k * 500_000, -1_500_000, 250_000, 800_000),
                (k * 500_000, 1_500_000, 250_000, 800_000),
                (-1_500_000, k * 500_000, 800_000, 250_000),
                (1_500_000, k * 500_000, 800_000, 250_000),
            ):
                pads.append(
                    dict(
                        kind='Smd',
                        angle_udeg=0,
                        size=dict(x=w, y=h),
                        local=dict(x=x, y=y),
                        copper_offset=dict(x=0, y=0),
                        net=0,
                    )
                )
        base = dict(
            first_pad=0, pad_count=12, pose=dict(bottom=False, x=20_000_000, y=1_000_000, angle_udeg=0), courtyard=[]
        )
        free = dict(base, reference='U1', domain=dict(kind='Region'), fanout=dict(rings=2, ring_pitch_nm=800_000))
        edge = dict(base, reference='J1', domain=dict(kind='Fixed'))
        rules = dict(track_width_nm=150_000, clearance_nm=150_000)
        outline = CellChecks.OUTLINE
        rooms, findings = escape_rooms(
            {}, [free, edge], pads, rules, 3, dict(min_pads=8, reason='default', exclude=[]), outline
        )
        self.assertEqual(sum(r['anchor'] == 0 for r in rooms), 4)
        self.assertTrue(all('1.6 mm' in r['reason'] for r in rooms if r['anchor'] == 0))  # the fanout's ring zone
        # the fixed part 1 mm from the edge keeps three rows; its outward row is dropped and listed
        self.assertEqual(sum(r['anchor'] == 1 for r in rooms), 3)
        self.assertEqual(
            [f['text'] for f in findings],
            ['no default escape room on side N of fixed J1: the band meets the board edge'],
        )
        rooms, _ = escape_rooms(
            {}, [free, edge], pads, rules, 3, dict(min_pads=16, reason='default', exclude=[]), outline
        )
        self.assertEqual(rooms, [])
        rooms, _ = escape_rooms(
            {}, [free, edge], pads, rules, 3, dict(min_pads=8, reason='default', exclude=['U1', 'J1']), outline
        )
        self.assertEqual(rooms, [])


if __name__ == '__main__':
    unittest.main()
