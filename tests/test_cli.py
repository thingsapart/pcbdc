# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The `pcbdc` command (pcbdc/cli.py): the command table, help, pass-through of arguments, `pcbdc check`, summaries
by default and JSON with --json, and that light commands load neither the native library nor Pillow."""

import contextlib
import io
import json
import os
import tempfile
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from pcbdc import cli

ROOT = Path(__file__).resolve().parents[1]


class CommandTable(unittest.TestCase):
    def test_every_command_has_help_and_a_callable(self):
        names = [c.name for c in cli.commands()]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(names[:2], ['run', 'check'])
        for command in cli.commands():
            self.assertTrue(command.help.strip(), command.name)
            self.assertTrue(callable(command.run), command.name)
            self.assertTrue(command.options is None or callable(command.options), command.name)
        for name in ('compile', 'inspect', 'review', 'route', 'global', 'finish', 'benchmark', 'replay', 'build'):
            self.assertIn(name, names)
        for name in ('bridge', 'parts', 'cost', 'run', 'place', 'recipes', 'circuit', 'receipts', 'selftest'):
            self.assertIn(name, names)

    def test_help_lists_every_command(self):
        text = io.StringIO()
        with contextlib.redirect_stdout(text), self.assertRaises(SystemExit):
            cli.main(['--help'])
        for command in cli.commands():
            self.assertIn(command.name, text.getvalue())
        self.assertIn('full recipe', next(c.help for c in cli.commands() if c.name == 'finish'))

    def test_version(self):
        text = io.StringIO()
        with contextlib.redirect_stdout(text), self.assertRaises(SystemExit):
            cli.main(['--version'])
        self.assertTrue(text.getvalue().startswith('pcbdc '))


class PassThrough(unittest.TestCase):
    def test_leading_option_reaches_the_module(self):
        with mock.patch('pcbdc.jlc.cost_main', return_value=0) as cost:
            self.assertEqual(cli.main(['cost', '--order', 'A=b1,b2']), 0)
        cost.assert_called_once_with(['--order', 'A=b1,b2'])

    def test_help_is_forwarded(self):
        with mock.patch('pcbdc.jlc.parts_main', return_value=0) as parts:
            cli.main(['parts', '-h'])
        parts.assert_called_once_with(['-h'])

    def test_project_before_the_command(self):
        with mock.patch('pcbdc.flow.main', return_value=0) as run, mock.patch.dict(os.environ):
            cli.main(['--project', str(ROOT), 'run', 'core', '--seeds', '1', '2'])
            self.assertEqual(os.environ['PCBDC_PROJECT'], str(ROOT))
        run.assert_called_once_with(['run', 'core', '--seeds', '1', '2'])


def run_cli(argv):
    """(exit status, what it printed) of one pcbdc command line, with PCBDC_PROJECT restored afterwards."""
    text = io.StringIO()
    with mock.patch.dict(os.environ), contextlib.redirect_stdout(text):
        status = cli.main(argv)
    return status, text.getvalue()


class Check(unittest.TestCase):
    def test_findings_one_per_line_and_the_counts(self):
        status, out = run_cli(['--project', str(ROOT / 'tests/project'), 'check', 'routing_fixture', 'intent_fixture'])
        self.assertEqual(status, 1)
        lines = out.splitlines()
        self.assertEqual(lines[:2], ['routing_fixture: circuit coverage: nothing to cover',
                                     'routing_fixture: passed, 4 components, 2 nets'])  # fmt: skip
        self.assertTrue(lines[2].startswith('intent_fixture: '), lines)
        self.assertEqual(lines[-1], '2 boards checked: 1 passed, 1 failed, 1 problem')

    def test_passing_boards_exit_zero(self):
        status, out = run_cli(['--project', str(ROOT / 'tests/project'), 'check', 'routing_fixture'])
        self.assertEqual(status, 0)
        self.assertEqual(out.splitlines()[-1], '1 board checked: 1 passed, 0 failed, 0 problems')

    def test_hard_rows_that_do_not_pass_fail_the_board(self):
        rows = [
            dict(id='circuit:range:U1', status='fail', reason='VIN below\n the output'),
            dict(id='circuit:sim:x', status='unverified', reason='not simulated'),
        ]
        with mock.patch('pcbdc.cli.netlist_blocking', return_value=rows):
            status, out = run_cli(['--project', str(ROOT / 'tests/project'), 'check', 'routing_fixture'])
        self.assertEqual(status, 1)
        self.assertEqual(
            out.splitlines(),
            [
                'routing_fixture: fail circuit:range:U1: VIN below the output',
                'routing_fixture: unverified circuit:sim:x: not simulated',
                'routing_fixture: circuit coverage: nothing to cover',
                'routing_fixture: failed, 1 hard row failing, 1 unverified, 4 components, 2 nets',
                '1 board checked: 0 passed, 1 failed, 1 problem, 1 unverified',
            ],
        )

    def test_blocking_rows_as_the_compiler_forms_them(self):
        requirements = [
            dict(id='a', cls='hard', check='netlist'),
            dict(id='b', cls='soft', check='netlist'),
            dict(id='c', cls='hard', check='impedance'),
            dict(id='d', cls='hard', check='kicad'),
            dict(id='e', cls='hard', check='netlist'),
        ]
        rows = [dict(id='a', status='fail'), dict(id='b', status='fail'), dict(id='e', status='pass')]
        blocking = cli.blocking_rows(requirements, rows)
        self.assertEqual([(r['id'], r['status']) for r in blocking], [('a', 'fail'), ('c', 'unverified')])

    def test_the_board_check_decides_circuit_rows_without_a_simulator(self):
        project = ROOT / 'tests/project'
        with mock.patch('subprocess.run', side_effect=AssertionError('no child process')):
            status, out = run_cli(['--project', str(project), 'check', 'routing_fixture', 'circuit_families_fixture'])
        self.assertEqual(status, 0, out)


class Summaries(unittest.TestCase):
    REPORT = dict(
        board='b', components=2, pads=7, nets=4, layers=2, layout=[dict(id='cell:U1', severity='error', text='overlap')],
        compatibility=dict(issues=[dict(ref='R1', pad='3', feature='unbound physical pad', status='isolated obstacle')]),
    )  # fmt: skip

    def compile(self, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            intent = dict(
                requirements=[
                    dict(id='part:U1', cls='hard', check='netlist'),
                    dict(id='x', cls='soft', check='netlist'),
                ],
                annotation_findings=[dict(id='part:U1', status='fail', reason='pin 3 unbound')],
            )
            (Path(tmp) / 'design.json').write_text(json.dumps(dict(intent_json=json.dumps(intent))))
            with mock.patch('pcbdc.compiler.write_bundle', return_value=self.REPORT):
                return run_cli(['compile', 'b', '--output', tmp, *extra]), Path(tmp).resolve()

    def test_compile_prints_a_summary(self):
        (status, out), bundle = self.compile()
        self.assertEqual(status, 0)
        self.assertEqual(
            out.splitlines(),
            [
                'b: compiled, 2 components, 7 pads, 4 nets, 2 layers',
                f'bundle: {bundle}',
                'layout error: cell:U1: overlap',
                'compatibility: R1.3: unbound physical pad (isolated obstacle)',
                'blocking: part:U1: fail: pin 3 unbound',
            ],
        )

    def test_compile_json(self):
        (status, out), _ = self.compile('--json')
        self.assertEqual((status, json.loads(out)), (0, self.REPORT))

    def test_check_summary_lists_blocking_requirements(self):
        check = dict(status='checked-incomplete', missing_connection_records=1, physical_errors=0, warnings=2,
                     blocking_requirements=[dict(id='routing-complete', status='fail')])  # fmt: skip
        self.assertEqual(
            cli.check_summary(check),
            [
                'KiCad check: checked-incomplete, 1 opens, 0 DRC errors, 2 DRC warnings',
                'blocking: routing-complete: fail',
            ],
        )

    def test_finish_exit_status_follows_the_checked_outcome(self):
        done = dict(outcome='checked-routing-complete', iterations=[dict(check=dict(blocking_requirements=[]))])
        self.assertTrue(cli.case_finished(done))
        blocked = dict(done, iterations=[dict(check=dict(blocking_requirements=[dict(id='x', status='fail')]))])
        for report in (dict(outcome='placement-check-failed'), dict(done, outcome='checked-incomplete'), blocked):
            with self.subTest(outcome=report['outcome']):
                self.assertFalse(cli.case_finished(report))

    def test_report_commands_take_json(self):
        for name in ('compile', 'inspect', 'review', 'route', 'global', 'finish'):
            with self.subTest(command=name), contextlib.redirect_stdout(io.StringIO()) as text:
                with self.assertRaises(SystemExit):
                    cli.main([name, '--help'])
                self.assertIn('--json', text.getvalue())

    def test_circuit_and_receipts_name_themselves(self):
        for name in ('circuit', 'receipts'):
            with self.subTest(command=name), contextlib.redirect_stdout(io.StringIO()) as text:
                with self.assertRaises(SystemExit):
                    cli.main([name, '--help'])
                self.assertTrue(text.getvalue().startswith(f'usage: pcbdc {name} '), text.getvalue())


class LightCommands(unittest.TestCase):
    def test_parts_loads_neither_pillow_nor_the_engine(self):
        probe = (
            'import sys\n'
            'from unittest import mock\n'
            'from pcbdc import cli\n'
            "with mock.patch('pcbdc.jlc.parts_main', return_value=0):\n"
            "    cli.main(['parts', 'status'])\n"
            "print(sorted(m for m in ('PIL', 'pcbdc.engine', 'pcbdc.compiler', 'pcbdc.views') if m in sys.modules))\n"
        )
        env = dict(os.environ, PYTHONPATH=str(ROOT / 'python'))
        out = subprocess.run([sys.executable, '-c', probe], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), '[]')


if __name__ == '__main__':
    unittest.main()
