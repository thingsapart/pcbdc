# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The parts library (pcbdc/library.py; docs/library.md): each model is proved by the mistakes it catches on the
library fixture, the lookup describes what is there, and the documents show the same table."""

import unittest
from dataclasses import replace
from pathlib import Path

from pcbdc import circuit, library
from pcbdc.board import At, Board, DesignError
from pcbdc.circuit import Evidence
from pcbdc.circuit.testing import flips, refit, remove, rewire, set_value
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup
from pcbdc.project import Project

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Project.open(ROOT / 'tests' / 'project').module('library_fixture')
RP, AP = 'circuit:support:U1:', 'circuit:support:U2:'


def rows(board):
    return {row['id']: row for row in circuit.findings(board) if row['id'].startswith('circuit:support:')}


class Fixture(unittest.TestCase):
    def test_the_needs_arrive_with_the_parts_and_pass(self):
        found = rows(FIXTURE.build())
        names = {need['name'] for need in library.device('RP2350B').needs}
        self.assertEqual({k for k in found if k.startswith(RP) and '@' not in k}, {RP + name for name in names})
        self.assertEqual({k for k in found if k.startswith(AP)}, {AP + 'cin', AP + 'cout', AP + 'rlim'})
        unverified = {k for k, r in found.items() if r['status'] != 'pass'}
        self.assertEqual(unverified, {RP + 'vreg.cin', RP + 'vreg.cout'})  # the catalogue states no ESR or ESL
        self.assertTrue(all('esr_ohms is not stated' in found[k]['reason'] for k in unverified))

    def test_a_distance_the_board_chooses_becomes_a_layout_requirement(self):
        board = FIXTURE.build()
        item = next(i for i in board.intent['circuit_support'] if i['id'] == RP + 'vreg.cin')
        self.assertEqual(item['within_mm'], 3.0)
        self.assertIn('3 mm: fixture limit', item['source'])


class RP2350B(unittest.TestCase):
    def test_a_missing_or_small_filter_capacitor_fails(self):
        flips(
            self,
            FIXTURE.build,
            remove('C_FILT'),
            RP + 'vreg.cfilt',
            to='fail',
            says=('no capacitor of its own', 'U1.61'),
        )
        flips(self, FIXTURE.build, set_value('C_FILT', '100nF'), RP + 'vreg.cfilt', to='fail',
              says=('C_FILT is 100 nF', '3.76 uF..5.64 uF'))  # fmt: skip

    def test_the_far_dvdd_capacitor_is_its_own(self):
        # the output capacitor on the same rail serves the regulator, so it cannot stand in for the far DVDD pin
        flips(self, FIXTURE.build, remove('C_DVDD'), RP + 'dvdd.far', to='fail', says=('U1.32', 'C_OUT serves another need'),
              also=[RP + 'dvdd.near'])  # fmt: skip

    def test_a_wrong_filter_resistor_or_a_missing_inductor_fails(self):
        flips(
            self, FIXTURE.build, set_value('R_FILT', '100'), RP + 'vreg.rfilt', to='fail', says=('R_FILT is 100 ohm',)
        )
        flips(self, FIXTURE.build, remove('L1'), RP + 'vreg.lx', to='fail', says=('U1.63',))

    def test_an_external_core_supply_switches_the_regulator_needs_off(self):
        # figure 24: VREG_FB on ground; the strap, not a forgotten inductor, switches the needs off
        flips(self, FIXTURE.build, rewire('U1.65', 'GND'), RP + 'vreg.lx', to='pass', says=('does not apply', 'U1.65'),
              also=['circuit:part-evidence', RP + 'dvdd.far', RP + 'dvdd.near', RP + 'vreg.cout'])  # fmt: skip
        flips(self, FIXTURE.build, remove('L1'), RP + 'vreg.lx', to='fail', says=('U1.63',))

    def test_another_part_or_unreviewed_evidence_stays_unverified(self):
        flips(self, FIXTURE.build, refit('U1', mpn='RP2040'), RP + 'vreg.cfilt', to='unverified',
              says=('fitted RP2040', 'evidence is for RP2354B, RP2350B'), also=self._u1_rows('vreg.cfilt'))  # fmt: skip
        board = FIXTURE.build()
        bare = Evidence('Raspberry Pi', 'RP2350B', 'QFN-80', source='RP2350 Datasheet, not compared yet')
        board.device('U1', replace(library.device('RP2350B'), evidence=bare))
        found = rows(board)
        self.assertEqual(found[RP + 'vreg.cfilt']['status'], 'unverified')
        self.assertIn('not reviewed', found[RP + 'vreg.cfilt']['reason'])

    def _u1_rows(self, but):
        return sorted(
            ['circuit:part-evidence', *(k for k in rows(FIXTURE.build()) if k.startswith(RP) and k != RP + but)]
        )


class AP22653(unittest.TestCase):
    def test_a_wrong_limit_resistor_fails(self):
        flips(self, FIXTURE.build, set_value('R_LIM', '1k'), AP + 'rlim', to='fail', says=('ILIM', 'GND'))

    def test_the_input_capacitor_is_required(self):
        flips(self, FIXTURE.build, remove('C_SW_IN'), AP + 'cin', to='fail', says=('no capacitor', 'U2.1'))

    def test_reverse_current_is_blocked_only_while_disabled(self):
        # DS41186 p.5 and p.10: disabled it leaks 1 uA at most; enabled it only limits the reverse current
        board = FIXTURE.build()
        board.expect.no_path('VBUS', '5V', id='reverse', reason='back-feed, enable not stated')
        board.expect.no_path('VBUS', '5V', off=('U2',), id='reverse-off', reason='back-feed while disabled')
        found = {row['id']: row for row in circuit.findings(board)}
        self.assertEqual(found['reverse']['status'], 'fail')
        self.assertIn('U2 (pad 6 -> 1', found['reverse']['reason'])
        self.assertEqual(found['reverse-off']['status'], 'pass')

    def test_the_pins_that_need_a_pull_state_their_leakage(self):
        ports = library.device('AP22653W6-7').props['ports']
        self.assertEqual((ports['en']['leak_ua'], ports['fault']['leak_ua']), (2.0, 1.0))


class FUSB303B(unittest.TestCase):
    @staticmethod
    def build(pull='4.7k', connected=True):
        board = Board('fusb', outline=Outline(((0, 0), (20, 0), (20, 20), (0, 20))), stackup=Stackup(2),
                      fabrication=Fabrication(), root=ROOT)  # fmt: skip
        n = {name: board.net(name) for name in ('GND', '3V3', 'SDA', 'SCL')}
        u = library.part('FUSB303BTMX', footprint='Interop:Quad')
        wired = {'7': n['SDA'], '8': n['SCL'], '10': n['GND'], '12': n['3V3']}
        board.add(u, 'U1', At(5, 5), 'usb').pins(**{p: wired.get(p) for p in u.pads})
        board.sourcing('U1', manufacturer='onsemi', mpn='FUSB303BTMX')
        host = Part('HOST', 'Interop:Quad', (1, 2), untyped=(1, 2))
        board.add(host, 'U2', At(12, 5), 'usb').pins(**({'1': n['SDA'], '2': n['SCL']} if connected else {}))
        for i, net in enumerate(('SDA', 'SCL') if connected else ()):
            board.add(Part(pull, 'Interop:Quad', (1, 2), kind='resistor', untyped=(1, 2)), f'R{i}', At(5, 12 + 4 * i),
                      'usb').pins(**{'1': n[net], '2': n['3V3']})  # fmt: skip
        return board

    def test_a_pull_up_too_strong_for_the_open_drain_fails(self):
        flips(self, self.build, set_value('R0', '100'), 'circuit:support:U1:sda.pull', to='fail', says=('SDA',))

    def test_an_unused_bus_needs_nothing(self):
        found = rows(self.build(connected=False))
        self.assertEqual(found['circuit:support:U1:sda.pull']['status'], 'pass')
        self.assertIn('does not apply', found['circuit:support:U1:sda.pull']['reason'])

    def test_a_used_bus_without_pull_up_fails(self):
        flips(self, self.build, remove('R1'), 'circuit:support:U1:scl.pull', to='fail', says=('SCL',))


class Lookup(unittest.TestCase):
    def test_parts_describe_every_model(self):
        listed = {row['name']: row for row in library.parts()}
        self.assertEqual(set(listed), set(library.ENTRIES))
        rp = listed['RP2350B']
        self.assertEqual((rp['maker'], rp['mpn'], rp['package']), ('Raspberry Pi', 'RP2350B', 'QFN-80'))
        self.assertIn('vreg.cin (must): capacitance 4.7 uF or more', rp['needs'][0])
        self.assertIn('not signed off by a person', rp['review'])
        self.assertIn('v_rated 10 V', listed['CL05A475MP5NRNC']['limits'])

    def test_no_review_state_is_raised_and_no_distance_is_invented(self):
        for name, entry in library.ENTRIES.items():
            found = entry.device.evidence.entry({'mpn': name})
            self.assertIn('not signed off by a person', found.reviewed, name)
            self.assertTrue(all(need['within_mm'] is None for need in entry.device.needs), name)

    def test_mistakes_in_use_are_errors(self):
        with self.assertRaisesRegex(DesignError, 'no part'):
            library.part('RP2040')
        with self.assertRaisesRegex(DesignError, 'give footprint='):
            library.part('FUSB303BTMX')
        with self.assertRaisesRegex(DesignError, 'basis'):
            library.device('RP2350B', within={'vreg.cin': 2.0})
        with self.assertRaisesRegex(DesignError, 'vreg.cin'):
            library.device('RP2350B', within={'vreg.typo': 2.0}, basis='ours')

    def test_the_documents_show_the_library_as_it_is(self):
        review = 'checked by AI agent 2026-12-01, datasheet compared section by section; not signed off by a person'
        documented = library.table().replace(review, 'agent review¹')
        text = (ROOT / 'docs' / 'library.md').read_text()
        self.assertIn(documented, text)
        self.assertIn('not signed off by a', text)


if __name__ == '__main__':
    unittest.main()
