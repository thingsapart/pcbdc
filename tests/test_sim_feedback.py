# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Simulation results that act on the layout (pcbdc.sim.feedback, lowering.sim_boosts, flow.sim_rounds).

Without tools: slack for every kind of expectation, sensitivity and bisection against a closed form, budgets in
layout terms with and without the stackup's materials, the deck with unknown pad parasitics and current probes,
attribution ranking and words from canned copper, the bookkeeping of the feedback round with a stand-in pass, and
the power-load rows from a canned current. On the host (engine, KiCad, ngspice): a regulator stand-in U2 (its output: 50 mohm and 50 nH), a load
U1 and its decoupling capacitor C1, with an impedance target at U1's supply pin that holds with C1 next to U1 and
fails with it next to U2. (a) --budgets turns the target into a distance that separates the two; (b) a seed that
leaves C1 by the regulator fails on the routed board and the attribution names the C1-to-U1 copper; (c) a run
with sim_feedback moves C1 closer within its bounded rounds and the slack improves."""

import json
import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pcbdc import flow, lowering
from pcbdc.board import At, Board
from pcbdc.circuit import link
from pcbdc.functions import Part
from pcbdc.physical import Fabrication, Outline, Stackup
from pcbdc.sim import extract, feedback
from pcbdc.sim.feedback import Element, Measure, Slack
from tests.support import requires
from tests.test_sim_layout import FOUR, canned

ROOT = Path(__file__).resolve().parents[1]
DESIGNS = ROOT / 'tests' / 'project' / 'designs'
W = 2 * math.pi * 1e7  # 10 MHz


def two(value, kind):
    return Part(value, 'Interop:Quad', (1, 2), untyped=(1, 2), kind=kind)


def supply_board(stackup=None, near=None):
    """U2 (a regulator stand-in: its small-signal output, 50 mohm and 50 nH to ground), U1 (the load, a 1 Mohm stand-in for an
    IC's supply pins), C1 1 uF; ground at U1.2, 1 A injected at U1.1; target: at most 0.25 ohm at 10 MHz."""
    b = Board('supply', outline=Outline(((0, 0), (60, 0), (60, 24), (0, 24))),
              stackup=stackup or Stackup(4, **FOUR), fabrication=Fabrication(), root=DESIGNS)  # fmt: skip
    b.footprints_from('assets/fixture/footprints')
    n = {k: b.net(k) for k in ('VDD', 'GND')}
    b.plane(n['GND'], layer='In1.Cu')
    b.add(two('REG', None), 'U2', At(6, 12), 'f').pins(**{'1': n['VDD'], '2': n['GND']})
    b.device('U2', link(ohms=0.05, henries=50e-9))  # the regulator's output: 50 mohm and 50 nH to ground
    b.add(two('1M', 'resistor'), 'U1', At(54, 12), 'f').pins(**{'1': n['VDD'], '2': n['GND']})
    b.add(two('1uF', 'capacitor'), 'C1', near or At(30, 12), 'f').pins(**{'1': n['VDD'], '2': n['GND']})
    b.route_net(n['VDD'], layers=['F.Cu'], width_mm=0.3)
    b.decouple('U2.1', 'C1', maximum_mm=60, reason='the output capacitor of the regulator')
    m = b.circuit.mode('on', reason='supply pins').rail('U1.2', 0)
    z = b.circuit.ac('pdn', mode=m, inject=n['VDD'], at='U1.1', start_hz=1e5, stop_hz=1e8)
    z.expect.impedance(max_ohm=0.25, at_hz=1e7, reason='target impedance of the load')
    return b


class Slacks(unittest.TestCase):
    def check(self, expect, params, value, margin, limit, fraction):
        found = feedback.slack_of(expect, params, Measure(value, margin >= 0, margin, ''), 'nominal')
        self.assertAlmostEqual(found.margin, margin)
        self.assertEqual(found.limit, limit)
        if fraction is None:
            self.assertIsNone(found.fraction)
        else:
            self.assertAlmostEqual(found.fraction, fraction)

    def test_every_kind(self):
        self.check('below', dict(volts=3.45, after_s=0), 3.3, 0.15, 3.45, 0.15 / 3.45)
        self.check('above', dict(volts=3.0, after_s=0.1), 2.9, -0.1, 3.0, -0.1 / 3.0)
        self.check('reaches', dict(volts=3.0, within_s=0.01, after_s=0), 0.004, 0.006, 0.01, 0.6)
        self.check('settles', dict(band=[3.0, 4.2], by_s=0.1), 0.03, 0.07, 0.1, 0.7)
        self.check('value', dict(between=[3.0, 4.2], at_s=0.005), 3.33, 0.33, 3.0, 0.33 / 0.6)  # nearer end
        self.check('value', dict(between=[3.0, 4.2], at_s=0.005), 4.1, 0.1, 4.2, 0.1 / 0.6)
        self.check('corner', dict(within_hz=[950, 1050], drop_db=3), 1001, 49, 1050, 49 / 50)
        self.check('gain', dict(at_hz=1e4, min_db=-20.5, max_db=-19.5), -20.0, 0.5, -20.5, 1.0)
        self.check('gain', dict(at_hz=1e4, min_db=-3), -1.0, 2.0, -3, 2 / 3)
        self.check('phase', dict(at_hz=1e3, max_deg=0), -45, 45, 0, None)  # a limit of 0 has no fraction
        self.check('impedance', dict(at_hz=1e7, max_ohm=0.25), 0.1, 0.15, 0.25, 0.6)

    def test_never_reached_and_the_stored_record(self):
        found = feedback.slack_of('reaches', dict(volts=3, within_s=1, after_s=0), Measure(None, False, -math.inf, ''))
        self.assertEqual(found.fraction, -math.inf)
        table = [dict(corner='nominal at U1.1', value=0.1, slack=0.15), dict(corner='all high at U1.1', value=0.2,
                                                                            slack=0.05)]  # fmt: skip
        record = feedback.slack_record('impedance', dict(at_hz=1e7, max_ohm=0.25), table)
        self.assertEqual(record['corner'], 'all high at U1.1')
        self.assertAlmostEqual(record['fraction'], 0.2)
        none = feedback.slack_record('reaches', dict(volts=3, within_s=1, after_s=0), [dict(corner='n', slack=None)])
        self.assertIsNone(none['margin'])


def closed_form(batch):
    """|Z| = w (La + Lb) - 1 / (w C) + 0.02 against 0.25 ohm, with a net capacitance that helps: the stand-in."""
    out = []
    for values in batch:
        z = W * (values.get('L U1.1', 0) + values.get('L C1.1', 0)) + 0.02 - 1e-12 * values.get('C VDD', 0) * 1e10
        out.append({'z': Slack(0.25 - z, (0.25 - z) / 0.25, 0.25, 'ohm')})
    return out


class Sensitivity(unittest.TestCase):
    ELEMENTS = [Element('C VDD', 'C', 'VDD', 0.0, 10e-12), Element('L U1.1', 'L', 'VDD', 0.0, 1e-9),
                Element('L C1.1', 'L', 'VDD', 0.0, 1e-9)]  # fmt: skip

    def test_per_unit_and_ranking(self):
        base, found = feedback.sensitivities(closed_form, self.ELEMENTS)
        self.assertAlmostEqual(base['z'].margin, 0.23)
        self.assertEqual([s.element.key for s in found][-1], 'C VDD')  # it helps: no harm, ranked last
        self.assertEqual(found[-1].harm, 0.0)
        self.assertAlmostEqual(found[0].per_unit['z'], -W, delta=W * 1e-6)
        self.assertAlmostEqual(found[0].harm, W * 1e-9 / 0.25, delta=1e-6)

    def test_bisection_finds_the_closed_form(self):
        calls = []

        def counted(batch):
            calls.append(len(batch))
            return closed_form(batch)

        budget = feedback.bisect(counted, {}, self.ELEMENTS[1], ['z'])
        exact = 0.23 / W  # 3.66 nH
        self.assertEqual(budget.status, 'budget')
        self.assertLessEqual(budget.value, exact)
        self.assertGreater(budget.fails_at, exact)
        self.assertLess(budget.fails_at - budget.value, 0.011 * budget.fails_at)
        self.assertLessEqual(budget.runs, 1 + feedback.BOUNDS['doublings'] + feedback.BOUNDS['halvings'])
        self.assertEqual(sum(calls), budget.runs)
        held = feedback.bisect(counted, {'L C1.1': 1e-6}, self.ELEMENTS[1], ['z'])
        self.assertEqual(held.status, 'fails-at-nominal')
        never = feedback.bisect(closed_form, {}, self.ELEMENTS[0], ['z'])
        self.assertEqual(never.status, 'no-limit')

    def test_a_variation_ngspice_did_not_finish_is_skipped_and_said(self):
        def failing(batch):
            return [feedback.Failed('singular matrix') if 'L C1.1' in v else found
                    for v, found in zip(batch, closed_form(batch))]  # fmt: skip

        skipped = []
        base, found = feedback.sensitivities(failing, self.ELEMENTS, skipped=skipped)
        self.assertEqual([s.element.key for s in found], ['L U1.1', 'C VDD'])
        self.assertEqual(skipped, [dict(key='L C1.1', error='singular matrix')])
        budget = feedback.bisect(failing, {}, self.ELEMENTS[2], ['z'])
        self.assertEqual((budget.status, budget.value), ('skipped', None))
        self.assertIn('singular matrix', budget.error)
        with self.assertRaises(feedback.SimulationError):  # without the base nothing can be compared
            feedback.sensitivities(lambda batch: [feedback.Failed('no')] * len(batch), self.ELEMENTS)


class Budgets(unittest.TestCase):
    def facts(self, board):
        graph, _ = feedback.analyses_of(board)
        return feedback.Facts.of_board(board, graph)

    def test_unknowns_of_the_deck(self):
        board = supply_board()
        graph, analyses = feedback.analyses_of(board)
        plan = feedback.NetlistEvaluator(graph, analyses['pdn'], None).plan({'L U1.1': 2e-9})
        self.assertEqual(plan.gaps, [])
        keys = [e.key for e in feedback.unknowns(plan)]
        # the pads the sources sit at first, the reference net (GND) last: within the first pass's bound
        self.assertEqual(keys[:6], ['L U1.1', 'L U1.2', 'L C1.1', 'L U2.1', 'L C1.2', 'L U2.2'])
        self.assertIn('C VDD', keys)
        self.assertNotIn('C GND', keys)  # GND is the reference
        deck = plan.deck(plan.corners()[0])
        self.assertIn('L_VDD_U1_1 n_VDD_U1_1_l n_VDD 2e-09', deck)
        self.assertEqual(plan.probes('VDD'), [('U1.1', 'VDD~U1.1')])

    def test_the_reference_of_a_net_capacitance_is_always_written(self):
        """An ideal rail ends the walk, so its ground may not be reached; the capacitance to it still needs the
        ground's source, or the node floats and ngspice finds the matrix singular."""
        b = Board('ideal', outline=Outline(((0, 0), (40, 0), (40, 20), (0, 20))), stackup=Stackup(4, **FOUR),
                  fabrication=Fabrication(), root=DESIGNS)  # fmt: skip
        b.footprints_from('assets/fixture/footprints')
        n = {k: b.net(k) for k in ('VDD', 'GND')}
        b.add(two('100nF', 'capacitor'), 'C1', At(10, 10), 'f').pins(**{'1': n['VDD'], '2': n['GND']})
        m = b.circuit.mode('on').rail(n['VDD'], 3.3).rail(n['GND'], 0)
        b.circuit.ac('z', mode=m, inject=n['VDD'], at='C1.1', start_hz=1e5, stop_hz=1e8).expect.impedance(
            max_ohm=1, at_hz=1e6
        )
        graph, analyses = feedback.analyses_of(b)
        plan = feedback.NetlistEvaluator(graph, analyses['z'], None).plan({'C VDD': 1e-11})
        deck = plan.deck(plan.corners()[0])
        self.assertIn('C_VDD_ref n_VDD n_GND 1e-11', deck)
        self.assertIn('V_GND n_GND 0 DC 0', deck)

    def test_a_supply_pin_budget_answers_the_decoupling_distance(self):
        facts = self.facts(supply_board())
        facts.proximity[frozenset(('U1.1', 'C1.1'))] = dict(id='cap-2mm', a='U1.1', b='C1.1', maximum_mm=2.0)
        facts.proximity[frozenset(('U1.1', 'C2.1'))] = dict(id='cap-30mm', a='U1.1', b='C2.1', maximum_mm=30.0)
        row = dict(key='L U1.1', status='budget', value=4.2e-9, layout='within 13.0 mm of C1.1 at 0.3 mm on F.Cu',
                   proposal=dict(maximum_mm=13.0), reviewed=True)  # fmt: skip
        found = feedback.decoupling('U1.1', [row], facts)
        self.assertEqual([(d['id'], d['holds']) for d in found['declared']], [('cap-2mm', True), ('cap-30mm', False)])
        lines = feedback._decoupling_lines(found)
        self.assertIn('decoupling distance at U1.1: its capacitors may sit up to 13 mm away (4.2 nH', lines[0])
        self.assertEqual(lines[1], '    declared cap-2mm: C1.1 within 2 mm holds it')
        self.assertIn('wider than the simulation allows', lines[2])
        self.assertIsNone(feedback.decoupling(None, [row], facts))

    def test_inductance_becomes_a_decoupling_distance(self):
        board = supply_board()
        facts = self.facts(board)
        plan = SimpleNamespace(reference=lambda: 'GND', sources_at={'VDD': 'U1.1'})
        row = dict(kind='L', net='VDD', value=4.2e-9, pad='U1.1', id='circuit:sim:pdn:impedance:VDD')
        found = feedback.translate(row, facts, plan, 'C1.1')
        from pcbdc.transmission import line_on, stack_of

        line = line_on(stack_of(board.stackup.to_dict()), 0, None, 1, 0.3)
        mm = math.floor(4.2e-9 / (line.henries_per_m * 1e-3) * 10) / 10
        self.assertEqual(found['proposal']['maximum_mm'], mm)
        self.assertEqual(
            found['proposal']['annotation'],
            f"board.decouple('U1.1', 'C1', maximum_mm={mm:g}, reason='from sim budget circuit:sim:pdn:impedance:VDD')",
        )
        self.assertIn('on F.Cu over In1.Cu', found['layout'])
        tighter = feedback.translate(dict(row, pad='U2.1'), facts, plan, 'C1.1')  # the declared 60 mm pair
        self.assertIn('tighten the declared', tighter['proposal']['words'])

    def test_resistance_capacitance_and_ground(self):
        facts = self.facts(supply_board())
        plan = SimpleNamespace(reference=lambda: 'GND', sources_at={})
        width = feedback.translate(dict(kind='R', net='VDD', value=0.002, pad='U1.1', id='x', distance_mm=10.0),
                                   facts, plan, 'C1.1')  # fmt: skip
        needed = feedback.RHO_25C * 10e-3 / (35e-6 * 0.002) * 1e3  # 2.5 mm
        self.assertAlmostEqual(width['proposal']['width_mm'], round(needed, 2))
        self.assertIn("board.route_net(n['VDD'], width_mm=", width['proposal']['annotation'])
        length = feedback.translate(dict(kind='C', net='VDD', value=2e-12, pad=None, id='x'), facts, plan, None)
        self.assertEqual(length['proposal']['kind'], 'length')
        via = feedback.translate(dict(kind='L', net='GND', value=0.1e-9, pad='C1.2', id='x'), facts, plan, None)
        self.assertEqual(via['proposal']['kind'], 'via')
        self.assertIn('In1.Cu', via['layout'])

    def test_without_the_materials_the_missing_field_is_named(self):
        bare = Stackup(4, copper_oz=(1, 0.5, 0.5, 1), dielectric_mm=(0.2, 1.0, 0.2))
        facts = self.facts(supply_board(stackup=bare))
        plan = SimpleNamespace(reference=lambda: 'GND', sources_at={})
        found = feedback.translate(dict(kind='L', net='VDD', value=4e-9, pad='U1.1', id='x'), facts, plan, 'C1.1')
        self.assertNotIn('proposal', found)
        self.assertIn('dielectric_er', found['missing'])
        self.assertIn('set Stackup(dielectric_er=(...))', found['missing'])
        self.assertIn('an example only', found['missing'])

    def test_criticality_orders_the_nets(self):
        analyses = [dict(expectations=[dict(id='z', fraction=0.5, margin=0.125)], sensitivities=[
            dict(key='L U1.1', kind='L', net='VDD', per_unit={'z': -W}),
            dict(key='L U1.2', kind='L', net='GND', per_unit={'z': -W / 4}),
            dict(key='C VDD', kind='C', net='VDD', per_unit={'z': 1e9})])]  # fmt: skip
        found = feedback.criticality(analyses)
        self.assertEqual([c['net'] for c in found], ['VDD', 'GND'])
        self.assertAlmostEqual(found[0]['steps'], 0.5 / (W * 1e-9 / 0.25))


class Attribution(unittest.TestCase):
    def copper(self):
        return {'P': canned().net('P'), 'GND': canned().net('GND')}

    def test_ranking_shares(self):
        ranked = feedback.rank({'P~0': 0.6, 'GND~0': 0.2, 'GND~1': 0.2, 'P~1': -0.1})
        self.assertEqual([r['key'] for r in ranked][:1], ['P~0'])
        self.assertAlmostEqual(ranked[0]['share'], 0.6)
        self.assertNotIn('P~1', [r['key'] for r in ranked])  # its growth helps

    def test_words_and_ends_from_canned_copper(self):
        copper = self.copper()
        found = feedback.describe_branch(copper, 'P~0', capacitors={'C1'})
        self.assertEqual(sorted(p for end in found['ends'] for p in end), ['C1.1', 'U1.1'])
        self.assertEqual(found['layers'], ['F.Cu'])
        self.assertAlmostEqual(found['length_mm'], 28.0)
        self.assertRegex(
            found['words'], r'^(U1\.1 to C1\.1|C1\.1 to U1\.1): [\d.]+ nH over 28\.0 mm on F\.Cu at 0\.3 mm$'
        )
        ground = feedback.describe_branch(copper, 'GND~0')
        self.assertEqual(ground['vias'], 1)
        self.assertTrue(ground['estimate'])

    def test_actions(self):
        copper = self.copper()
        mine = Slack(-0.5, -2.0, 0.25, 'ohm')
        item = dict(id='circuit:sim:pdn:impedance:P')
        entry = dict(feedback.describe_branch(copper, 'P~0', capacitors={'C1'}), contribution=0.6, share=0.6)
        closer = feedback.action(entry, mine, 0.0, None, item)
        self.assertEqual(closer['action'], 'bring the parts closer')
        self.assertEqual(sorted(closer['pull']), ['C1.1', 'U1.1'])
        self.assertEqual(closer['maximum_mm'], round(28.0 * (1 - 0.5 / 0.6), 1))  # 0.5 ohm short of 0.6 it costs
        short = feedback.action(dict(entry, contribution=0.3), mine, 0.0, None, item)
        self.assertIn('alone cannot recover', short['proposal']['words'])
        via = feedback.action(dict(feedback.describe_branch(copper, 'GND~0'), contribution=0.2, share=0.2), mine, 0.0,
                              None, item)  # fmt: skip
        self.assertEqual(via['action'], 'add a via in parallel')
        wide = feedback.action(dict(entry, dominant='R'), mine, 0.0, None, item)
        self.assertEqual(wide['action'], 'widen the track')


DESIGN = dict(
    components=[dict(reference='U1'), dict(reference='C1')],
    pads=[dict(component=0, number='1'), dict(component=0, number='2'), dict(component=1, number='1')],
    intent_json=json.dumps(dict(pin_proximity=[dict(id='decouple:U1.1', a='U1.1', b='C1.1', maximum_nm=8_000_000)])),
)


def attribution(reviewed=True, estimate=False, action='bring the parts closer'):
    branch = dict(words='C1.1 to U1.1: 9 nH over 30 mm', share=0.7, action=action, estimate=estimate,
                  pull=['C1.1', 'U1.1'])  # fmt: skip
    return dict(id='z:layout:ab', reviewed=reviewed, not_reviewed='' if reviewed else 'Q1 model', branches=[branch],
                lines=['head', '  C1.1 to U1.1 accounts for 70 %'])  # fmt: skip


def a_pass(fraction, status='fail', opens=0, attributed=None):
    rows = [dict(id='z:layout:ab', cls='hard', status=status, evidence=dict(slack=dict(margin=fraction / 4,
                                                                                         fraction=fraction)))]  # fmt: skip
    return dict(retained={}, opens=opens, round=0, boosts=[], layout_simulation=dict(rows=rows),
                layout_attribution=attributed if attributed is not None else [attribution()])  # fmt: skip


class Round(unittest.TestCase):
    def test_pull_chosen_and_the_declared_limit_kept(self):
        found = lowering.sim_boosts(DESIGN, [attribution()], [(0, 1, 2.0)])
        self.assertEqual(
            [(a, b, round(f, 6)) for a, b, f in found['boosts']], [(0, 1, 2.0), (2, 0, 3.1)]
        )  # 1 + 3 x 0.7
        self.assertEqual(found['changed'][0]['declared']['maximum_mm'], 8.0)
        self.assertEqual(found['changed'][0]['declared']['kept'], 'the declared distance is not changed')
        again = lowering.sim_boosts(DESIGN, [attribution()], found['boosts'])
        self.assertAlmostEqual(dict(((a, b), f) for a, b, f in again['boosts'])[2, 0], 3.1 * 3.1)

    def test_skipped_for_unreviewed_models_estimates_and_other_actions(self):
        for given, words in [(attribution(reviewed=False), 'not reviewed'), (attribution(estimate=True), 'estimate'),
                             (attribution(action='widen the track'), 'no engine channel')]:  # fmt: skip
            found = lowering.sim_boosts(DESIGN, [given])
            self.assertEqual(found['changed'], [])
            self.assertIn(words, found['skipped'][0]['reason'])

    def rounds(self, first, trials, count=2):
        recipe = flow.Recipe(layout_sim=True, sim_feedback=count)
        with mock.patch.object(flow, 'run_case', side_effect=trials) as run:
            best = flow.sim_rounds(recipe, None, {}, Path('.'), 'b', 1, first, DESIGN)
        return best, run

    def test_better_pass_kept_and_recorded(self):
        best, run = self.rounds(a_pass(-1.0), [a_pass(0.3, status='pass')])
        self.assertEqual(run.call_count, 1)  # the second pass passes: no further round
        self.assertEqual([(a, b, round(f, 6)) for a, b, f in run.call_args.kwargs['boosts']], [(2, 0, 3.1)])
        record = best['sim_feedback_rounds'][0]
        self.assertTrue(record['kept'])
        self.assertEqual((record['slack_before'][0]['fraction'], record['slack_after'][0]['fraction']), (-1.0, 0.3))
        self.assertIn('kept', lowering.sim_round_text(record))
        self.assertEqual(best['layout_simulation']['rows'][0]['status'], 'pass')

    def test_bounded_and_the_worse_pass_dropped(self):
        best, run = self.rounds(a_pass(-1.0), [a_pass(-2.0), a_pass(-3.0), a_pass(-4.0)])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(best['layout_simulation']['rows'][0]['evidence']['slack']['fraction'], -1.0)
        self.assertEqual([r['kept'] for r in best['sim_feedback_rounds']], [False, False])

    def test_skipped_round_runs_nothing(self):
        best, run = self.rounds(a_pass(-1.0, attributed=[attribution(reviewed=False)]), [])
        self.assertEqual(run.call_count, 0)
        self.assertIn('skipped', best['sim_feedback_rounds'][0]['status'])

    def test_off_by_default_and_needs_layout_sim(self):
        self.assertEqual(flow.Recipe().sim_feedback, 0)
        with self.assertRaises(ValueError):
            flow.Recipe(sim_feedback=1).check()


class Loads(unittest.TestCase):
    def row(self, current, declared=dict(continuous_a=0.1, peak_a=0.2)):
        t = [k * 1e-4 for k in range(11)]
        plan = SimpleNamespace(deck=lambda corner: 'deck', corners=lambda: ['nominal'], saved=lambda: ['n_i'],
                               names=SimpleNamespace(node=lambda n: 'n_i'), current_node=lambda pad: 'I~U1.1')  # fmt: skip
        runner = SimpleNamespace(run=lambda texts, vectors: [dict(ok=True, scale=t, vectors={'n_i': current(t)})])
        evaluate = SimpleNamespace(plan=lambda currents: plan, runner=runner)
        return feedback._load_row('U1.1', 'U1.1', 'step', declared, evaluate, object())

    def test_confirms_warns_and_cannot_confirm(self):
        within = self.row(lambda t: [0.1] * len(t))
        self.assertEqual((within['status'], within['cls']), ('pass', 'soft'))
        self.assertAlmostEqual(within['evidence']['average_a'], 0.1)
        above = self.row(lambda t: [0.1 if k < 5 else 0.5 for k in range(len(t))])
        self.assertEqual(above['status'], 'fail')
        self.assertIn("power_load('U1.1', ...)", above['reason'])
        self.assertIn('500 mA at its peak', above['reason'])
        nothing = self.row(lambda t: [1e-9] * len(t))
        self.assertEqual(nothing['status'], 'unverified')


# ---- on the host: the engine, KiCad and ngspice ----

SOURCE = """from pcbdc import Board, Fabrication, Outline, Stackup
from pcbdc.board import At, InRegion
from pcbdc.circuit import link
from pcbdc.functions import Part


def two(value, kind):
    return Part(value, 'Interop:Quad', (1, 2), untyped=(1, 2), kind=kind)


def build():
    b = Board('simfb', outline=Outline(((0, 0), (60, 0), (60, 24), (0, 24))),
              stackup=Stackup(4, copper_oz=(1, 0.5, 0.5, 1), dielectric_mm=(0.2, 1.0, 0.2),
                              dielectric_er=(4.3, 4.5, 4.3)),
              fabrication=Fabrication())
    b.footprints_from('footprints')
    n = {k: b.net(k) for k in ('VDD', 'GND')}
    b.plane(n['GND'], layer='In1.Cu')
    b.add(two('REG', None), 'U2', At(6, 12), 'f').pins(**{'1': n['VDD'], '2': n['GND']})
    b.device('U2', link(ohms=0.05, henries=50e-9))  # the regulator's output: 50 mohm and 50 nH to ground
    b.add(two('1M', 'resistor'), 'U1', At(54, 12), 'f').pins(**{'1': n['VDD'], '2': n['GND']})
    b.add(two('1uF', 'capacitor'), 'C1', InRegion((4, 4, 56, 20), grid_mm=1, preferred=(10, 12)), 'f').pins(
        **{'1': n['VDD'], '2': n['GND']})
    b.route_net(n['VDD'], layers=['F.Cu'], width_mm=0.3)
    b.decouple('U2.1', 'C1', maximum_mm=60, reason='the output capacitor of the regulator')
    m = b.circuit.mode('on', reason='supply pins').rail('U1.2', 0)
    z = b.circuit.ac('pdn', mode=m, inject=n['VDD'], at='U1.1', start_hz=1e5, stop_hz=1e8)
    z.expect.impedance(max_ohm=0.25, at_hz=1e7, reason='target impedance of the load')
    return b
"""


def distance(pcb, a, b):
    """Footprint distance in mm between two parts of a saved board, read from its text."""
    import re

    text = Path(pcb).read_text()
    at = {}
    for m in re.finditer(r'\(footprint "[^"]*".*?\(at ([-\d.]+) ([-\d.]+)[^)]*\).*?\(property "Reference" "(\w+)"', text,
                         re.S):  # fmt: skip
        at[m.group(3)] = (float(m.group(1)), float(m.group(2)))
    return math.dist(at[a], at[b])


@requires('flatc', 'native', 'kicad', 'ngspice')
class Demonstration(unittest.TestCase):
    """The fixture of the module docstring, run once: budgets on the netlist, then a run with sim_feedback."""

    @classmethod
    def setUpClass(cls):
        from pcbdc.project import Project

        cls.tmp = tempfile.TemporaryDirectory()
        root = cls.root = Path(cls.tmp.name)
        cls.env = mock.patch.dict(os.environ, PCBDC_CACHE_DIR=str(root / 'cache'), PCBDC_PROJECT=str(root))
        cls.env.start()
        (root / 'boards').mkdir()
        (root / 'pcbdc.toml').write_text('[project]\nboards="boards"\n')
        assets = root / 'assets/footprints/Interop'
        assets.mkdir(parents=True)
        shutil.copy2(DESIGNS / 'assets/fixture/footprints/Interop/Quad.kicad_mod', assets / 'Quad.kicad_mod')
        (root / 'boards/simfb.py').write_text(SOURCE)
        project = Project.open(root)
        with project.activate():
            cls.board = project.module('simfb').build()
            cls.budgets = feedback.budgets(cls.board)
        print('\n' + '\n'.join(feedback.budget_lines(cls.budgets)))
        recipe = flow.load_recipe('small', dict(layout_sim=True, sim_feedback=3, workers=1))
        cls.report = flow.run_boards(['simfb'], [1, 2], recipe, root / 'run')
        rounds = [c for c in cls.report['cases'] if c.get('sim_feedback_rounds')]
        cls.case = (rounds or cls.report['cases'])[0]  # a seed whose first pass left C1 by the regulator

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.tmp.cleanup()

    def budget(self):
        rows = [b for a in self.budgets['analyses'] for b in a['budgets'] if b['kind'] == 'L' and b.get('proposal')]
        return min((b for b in rows if b['proposal']['kind'] == 'distance'), key=lambda b: b['proposal']['maximum_mm'])

    def test_a_budget_separates_near_from_far(self):
        analysis = self.budgets['analyses'][0]
        self.assertTrue(analysis['reviewed'])
        self.assertGreater(analysis['expectations'][0]['margin'], 0)  # the netlist holds
        b = self.budget()
        self.assertEqual(sorted([b['pad'], b['partner']]), ['C1.1', 'U1.1'])
        self.assertIn("board.decouple('U1.1', 'C1', maximum_mm=", b['proposal']['annotation'])
        mm = b['proposal']['maximum_mm']
        print(f'\n(a) {b["words"]}\n    -> {b["layout"]}')
        self.assertLess(3.0, mm)  # C1 3 mm from U1 holds ...
        self.assertLess(mm, 40.0)  # ... 40 mm away does not
        self.assertEqual(self.budgets['criticality'][0]['net'], 'VDD')

    def first_pass(self):
        rounds = self.case.get('sim_feedback_rounds') or []
        self.assertTrue(rounds, 'the first pass must leave the target failing for this fixture')
        return rounds[0]

    def test_b_far_placement_fails_and_the_attribution_names_the_copper(self):
        record = self.first_pass()
        self.assertEqual(record['slack_before'][0]['status'], 'fail')
        line = next(f for f in record['found'] if 'accounts for' in f)
        before = record['slack_before'][0]
        print(f'\n(b) slack {before["margin"]:.4g} {before["unit"]} ({before["fraction"]:.0%})\n    ' + '\n    '.join(
            record['found']))  # fmt: skip
        self.assertTrue('C1.1' in line and 'U1.1' in line, record['found'])
        self.assertEqual(sorted(record['changed'][0]['pull']), ['C1.1', 'U1.1'])

    def test_c_the_round_moves_the_capacitor_closer(self):
        rounds = self.case['sim_feedback_rounds']
        print('\n(c) ' + '\n    '.join(f'round {r["round"]}: {lowering.sim_round_text(r)}' for r in rounds))
        self.assertLessEqual(len(rounds), 3)
        before = rounds[0]['slack_before'][0]['fraction']
        after = max(r['slack_after'][0]['fraction'] for r in rounds if r.get('slack_after'))
        self.assertGreater(after, before)
        seed = self.root / f'run/simfb/seed-{self.case["seed"]}'
        first, last = (
            sorted((seed / d / 'final').glob('*.kicad_pcb'))[-1] for d in ('', f'round-{rounds[-1]["round"]}')
        )
        print(f'    C1 to U1: {distance(first, "C1", "U1"):.1f} mm, then {distance(last, "C1", "U1"):.1f} mm')
        self.assertLess(distance(last, 'C1', 'U1'), distance(first, 'C1', 'U1'))
        row = self.case['layout_simulation']['rows'][0]
        print(f'    kept pass: {row["status"]}: {row["reason"]}')


if __name__ == '__main__':
    unittest.main()
