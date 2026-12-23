# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Terminal lifecycle, redirected output, and real isolated queue contracts."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
from pcbdc.bridge import bridge
from pcbdc.bridge.display import Monitor, clipped


class Terminal(io.StringIO):
    def isatty(self):
        return True


class MonitorContracts(unittest.TestCase):
    def test_redirected_lifecycle_is_quiet_and_keeps_stage_changes(self):
        output = io.StringIO()
        monitor = Monitor(output)
        monitor.start('job-one', dict(target='build', label='native'), Path('/queue/job-one'))
        levels = [dict(name='compile', step=1, total=2, started=1)]
        with patch('pcbdc.bridge.display.time.monotonic', side_effect=[0, 1, 61, 62]):
            monitor.progress('job-one', 'running', levels, 'elapsed 0s | 10%')
            monitor.progress('job-one', 'running', levels, 'elapsed 1s | 11%')
            monitor.progress('job-one', 'running', levels, 'elapsed 61s | 90%')
            monitor.progress('job-one', 'running', [dict(name='link', step=2, total=2)], 'elapsed 62s')
        monitor.finish('job-one', 'finished', '63s', 0, ['Native build succeeded.'])
        text = output.getvalue()
        self.assertNotIn('\x1b', text)
        self.assertNotIn('\r', text)
        self.assertNotIn('elapsed 1s', text)
        self.assertEqual(text.count('1/2 compile'), 2)  # initial and the one-minute heartbeat
        self.assertIn('elapsed 61s', text)
        self.assertLess(text.index('2/2 link'), text.index('Native build succeeded.'))
        self.assertIn('total 63s | exit 0', text)

    def test_a_run_with_some_seeds_routed_reads_as_mixed_not_failed(self):
        cases = [
            dict(board='b', seed=1, opens=None, error=dict(type='ValueError', message='no placement')),
            dict(board='b', seed=2, opens=3),
            dict(board='b', seed=3, opens=0),
        ]
        report = dict(cases=cases, summary_lines=['b s1: failed', 'b s2: 3 opens', 'b s3: 0 opens'])
        self.assertEqual(
            bridge.run_outcome(report), 'Mixed result: 1 of 3 seeds routed with 0 opens (s3); s1 failed, s2 3 opens'
        )
        self.assertEqual(bridge.run_outcome(dict(cases=cases[2:] * 2)), 'All 2 seeds routed with 0 opens')
        self.assertIsNone(bridge.run_outcome(dict(cases=cases[:1])))
        with tempfile.TemporaryDirectory() as root:
            run = Path(root) / 'sub' / 'runs' / 'x'  # a wrapper job: --project sub -- pcbdc run ... --output runs/x
            run.mkdir(parents=True)
            (run / 'report.json').write_text(json.dumps(report))
            job = dict(project=root, args=['--project', 'sub', '--', 'run', 'b', '--output', 'runs/x'])
            lines = bridge.result_summary(job, dict(state='failed', returncode=1, run_started_epoch=0), Path(root))
            self.assertIn(bridge.run_outcome(report), lines)
            self.assertIn('Exit 1: not every seed is finished', lines[-1])
            self.assertFalse(any('FAILED' in line or 'opens: s1' in line for line in lines))  # the summary lines say it
            output = Terminal()
            with patch.dict(os.environ, TERM='xterm', NO_COLOR='1'):
                monitor = Monitor(output)
                monitor.start('one', dict(target='run'), Path(root))
                monitor.finish('one', 'failed', '6m', 1, lines)
            self.assertIn('◐ Mixed', output.getvalue())
            self.assertNotIn('✗ Failed', output.getvalue())

    def test_terminal_concurrency_preserves_results_and_removes_finished_row(self):
        output = Terminal()
        with (
            patch.dict(os.environ, TERM='xterm', NO_COLOR='1'),
            patch('pcbdc.bridge.display.shutil.get_terminal_size', return_value=os.terminal_size((60, 24))),
        ):
            monitor = Monitor(output)
            for name in ('one', 'two'):
                monitor.start(name, dict(target='unittest'), Path('/queue') / name)
                monitor.progress(name, 'running', [], 'elapsed 1s | ' + 'detail ' * 30)
            monitor.finish('one', 'failed', '2s', 1, ['AssertionError: expected result'])
            completed = output.getvalue()
            self.assertIn('\x1b[8A', completed)
            self.assertIn('✗ Failed', completed)
            self.assertIn('#2 unittest', completed.split('✗ Failed')[1])
            offset = len(completed)
            monitor.progress('two', 'running', [], 'elapsed 3s')
            monitor.close('Monitor closed.')
        self.assertNotIn('#1', output.getvalue()[offset:])
        self.assertTrue(output.getvalue().endswith('Monitor closed.\n'))
        self.assertIn('...', completed)

    def test_dumb_terminal_and_control_characters(self):
        output = Terminal()
        with patch.dict(os.environ, TERM='dumb'):
            monitor = Monitor(output)
            monitor.start('one', dict(target='build', label='a\x1b[31mred\nlabel'), Path('/queue'))
            monitor.progress('one', 'running', [], 'log: text\rchanged\x1b[2J')
            monitor.close('Closed')
        self.assertNotIn('\x1b', output.getvalue())
        self.assertNotIn('\r', output.getvalue())
        self.assertIn('ared label', output.getvalue())
        self.assertLessEqual(len(clipped('x' * 100, 40)), 40)
        self.assertEqual(clipped('界' * 20, 5), '界...')

    def test_resize_does_not_erase_permanent_events(self):
        output = Terminal()
        with (
            patch.dict(os.environ, TERM='xterm', NO_COLOR='1'),
            patch('pcbdc.bridge.display.shutil.get_terminal_size') as size,
        ):
            size.return_value = os.terminal_size((100, 24))
            monitor = Monitor(output)
            monitor.progress('one', 'running', [], 'elapsed 1s')
            offset = len(output.getvalue())
            size.return_value = os.terminal_size((40, 24))
            monitor.progress('one', 'running', [], 'elapsed 2s')
            self.assertNotIn('\x1b[4A', output.getvalue()[offset:])

    def test_status_colors_unicode_and_no_color(self):
        for disabled in (False, True):
            output = Terminal()
            with patch.dict(os.environ, TERM='xterm'):
                os.environ.pop('NO_COLOR', None)
                if disabled:
                    os.environ['NO_COLOR'] = ''
                monitor = Monitor(output)
                monitor.start('one', dict(target='build'), Path('/queue'))
                monitor.progress('one', 'queued', [], 'queued | requires an exclusive slot')
                monitor.progress('one', 'running', [], 'running | elapsed 1s')
                monitor.finish('one', 'finished', '2s', 0)
                monitor.finish('two', 'failed', '1s', 1)
            text = output.getvalue()
            self.assertIn('╭─', text)
            for color in ('94', '33', '32', '31'):
                self.assertEqual('\x1b[' + color + 'm' in text, not disabled)
            self.assertNotIn('\x1b[?1049', text)  # never enter the alternate screen
            self.assertNotIn('\x1b[2J', text)

    def test_animation_changes_only_active_spinner_cells(self):
        output = Terminal()
        with (
            patch.dict(os.environ, TERM='xterm', NO_COLOR='1'),
            patch('pcbdc.bridge.display.shutil.get_terminal_size', return_value=os.terminal_size((80, 24))),
        ):
            monitor = Monitor(output)
            monitor.begin()
            monitor.progress('one', 'running', [], 'running | elapsed 1s')
            monitor.progress('two', 'queued', [], 'queued | waiting')
            monitor.end()
            rows = dict(monitor.rows)
            offset = len(output.getvalue())
            monitor.animate()
            monitor.animate()
            self.assertEqual(output.getvalue()[offset:], '\x1b[8A\x1b[71G⠙\x1b[8B\r\x1b[8A\x1b[71G⠹\x1b[8B\r')
            self.assertEqual(monitor.rows, rows)
            monitor.finish('one', 'finished', '2s', 0)
            offset = len(output.getvalue())
            monitor.animate()
            self.assertEqual(output.getvalue()[offset:], '')  # queued stays static

    def test_animation_pause_preserves_poll_interval_and_plain_output(self):
        for output in (Terminal(), io.StringIO()):
            with (
                patch.dict(os.environ, TERM='xterm'),
                patch('pcbdc.bridge.display.shutil.get_terminal_size', return_value=os.terminal_size((80, 24))),
            ):
                monitor = Monitor(output)
                monitor.progress('one', 'running', [], 'running | elapsed 1s')
                offset = len(output.getvalue())
                now = [0.0]

                def sleep(seconds):
                    now[0] += seconds

                with (
                    patch('pcbdc.bridge.display.time.monotonic', side_effect=lambda: now[0]),
                    patch('pcbdc.bridge.display.time.sleep', side_effect=sleep) as paused,
                ):
                    monitor.pause(0.35)
                self.assertAlmostEqual(now[0], 0.35)
                if output.isatty():
                    self.assertAlmostEqual(paused.call_args_list[0].args[0], 0.2)
                    self.assertTrue(all(call.args[0] <= 0.2 for call in paused.call_args_list))
                    self.assertIn('⠙', output.getvalue()[offset:])
                else:
                    paused.assert_called_once_with(0.35)
                    self.assertEqual(output.getvalue()[offset:], '')

    def test_animation_resizes_safely_and_stops_when_blocks_overflow(self):
        output = Terminal()
        with (
            patch.dict(os.environ, TERM='xterm', NO_COLOR='1'),
            patch('pcbdc.bridge.display.shutil.get_terminal_size') as size,
        ):
            size.return_value = os.terminal_size((80, 24))
            monitor = Monitor(output)
            monitor.progress('one', 'running', [], 'running | elapsed 1s')
            offset = len(output.getvalue())
            size.return_value = os.terminal_size((30, 5))
            monitor.animate()
            self.assertNotIn('\x1b[', output.getvalue()[offset:])
            offset = len(output.getvalue())
            monitor.animate()
            self.assertEqual(output.getvalue()[offset:], '')

    def test_overflow_appends_all_jobs_without_hiding_them(self):
        output = Terminal()
        with (
            patch.dict(os.environ, TERM='xterm', NO_COLOR='1'),
            patch('pcbdc.bridge.display.shutil.get_terminal_size', return_value=os.terminal_size((80, 10))),
        ):
            monitor = Monitor(output)
            monitor.begin()
            for job in ('one', 'two', 'three'):
                monitor.start(job, dict(target=job), Path('/queue'))
                monitor.progress(job, 'queued', [], 'queued | waiting for a worker slot')
            monitor.end()
            text = output.getvalue()
            self.assertIn('appending progress updates', text)
            for job in ('one', 'two', 'three'):
                self.assertIn(job + '   ◷ Queued', text)
            offset = len(text)
            monitor.progress('two', 'running', [], 'running | elapsed 1s')
            self.assertNotIn('\x1b[', output.getvalue()[offset:])

    def test_ascii_terminal_fallback(self):
        class ASCII(Terminal):
            @property
            def encoding(self):
                return 'ascii'

        output = ASCII()
        with patch.dict(os.environ, TERM='xterm', NO_COLOR='1'):
            monitor = Monitor(output)
            monitor.start('one', dict(target='café'), Path('/queue'))
            monitor.progress('one', 'running', [], 'elapsed 1s')
            monitor.finish('one', 'finished', '1s', 0)
        output.getvalue().encode('ascii')
        self.assertIn('+- #1 caf?', output.getvalue())

    def test_metrics_keep_missing_data_and_stale_reports_distinct(self):
        report = dict(
            cases=[
                dict(
                    board='a',
                    seed=1,
                    retained=dict(check=dict(missing_connection_records=0, physical_errors=2, warnings=3)),
                ),
                dict(board='b', seed=2, error='check failed'),
            ]
        )
        metrics = bridge.report_metrics(report)[0]
        self.assertIn('0 opens (1/2 cases measured)', metrics)
        self.assertIn('2 DRC errors (1/2 cases measured)', metrics)
        self.assertIn('DRC errors not reported', bridge.report_metrics(dict(opens=0))[0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / 'out'
            out.mkdir()
            path = out / 'report.json'
            path.write_text(json.dumps(report))
            job = dict(project=str(root), args=['--output', 'out'])
            status = dict(run_started_epoch=path.stat().st_mtime + 10, state='finished', returncode=0)
            self.assertFalse(
                any('Metrics:' in line or 'Report:' in line for line in bridge.result_summary(job, status, root))
            )
            status['run_started_epoch'] = 0
            self.assertIn(metrics, bridge.result_summary(job, status, root))

    def test_phase_measurements_and_observations_are_not_wall_time(self):
        report = dict(
            cases=[
                dict(
                    placement_s=2,
                    iterations=[
                        dict(operation=dict(global_call_s=3, native_call_s=4), check=dict(drc_s=5), export_s=1)
                    ],
                )
            ]
        )
        text = bridge.report_phase_times(report)[0]
        self.assertIn('Measured phase work (sum):', text)
        self.assertIn('route 4.0s', text)
        monitor = Monitor(io.StringIO())
        with patch('pcbdc.bridge.display.time.monotonic', side_effect=[10, 12, 15]):
            monitor.progress('one', 'running', [dict(name='route')], 'running | elapsed 0s | route')
            monitor.progress('one', 'running', [dict(name='check')], 'running | elapsed 2s | check')
            summary = monitor.phase_summary('one')
        self.assertEqual(summary, ['Observed phases (approx.): route ~2.0s | check ~3.0s'])

    def test_watch_includes_old_active_jobs_outside_history_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs, queue = root / 'jobs', root / 'queue'
            jobs.mkdir()
            queue.mkdir()
            for job_id, state in [('001-old', 'running'), ('002-new', 'finished')]:
                directory = jobs / job_id
                directory.mkdir()
                (directory / 'job.json').write_text(json.dumps(dict(target='build')))
                (directory / 'status.json').write_text(json.dumps(dict(state=state)))
            output = io.StringIO()
            with (
                patch.multiple(bridge, JOBS=jobs, QUEUE=queue, WORKER=root / 'worker.json'),
                patch('sys.stdout', output),
                patch('pcbdc.bridge.bridge.time.sleep', side_effect=KeyboardInterrupt),
            ):
                bridge.watch(type('Options', (), dict(limit=0, interval=1))())
            self.assertIn('001-old', output.getvalue())
            self.assertNotIn('002-new', output.getvalue())
            self.assertNotIn('\x1b', output.getvalue())

    def test_real_worker_wait_and_external_report_summary(self):
        with tempfile.TemporaryDirectory(prefix='pcbdc-monitor-') as tmp:
            root = Path(tmp)
            project = root / 'project'
            shutil.copytree(ROOT / 'tests/project', project)
            (project / 'tools').mkdir()
            (project / 'tools/probe.py').write_text(
                'from pathlib import Path\nimport json,sys,time\n'
                'from pcbdc.bridge import report\n'
                "report('prepare',step=1,total=2,fraction=.5)\n"
                "time.sleep(1.2)\nreport('export',step=2,total=2)\n"
                "out=Path(sys.argv[sys.argv.index('--output')+1]);out.mkdir()\n"
                "(out/'report.json').write_text(json.dumps({'summary_lines':['Fresh external result'],'opens':0,'physical_errors':2,'warnings':3}))\n"
                "sys.exit(1 if '--fail' in sys.argv else 0)\n"
            )
            env = dict(os.environ, PCBDC_BRIDGE_DIR=str(root / 'queue'), PYTHONPATH=str(ROOT / 'python'))
            env.pop('PCBDC_PROJECT', None)
            command = [sys.executable, '-m', 'pcbdc.bridge']
            ids = []
            for label in ('ok', 'fail'):
                result = subprocess.run(
                    [
                        *command,
                        'submit',
                        '--no-build',
                        '--project',
                        str(project),
                        '--label',
                        label,
                        'tools/probe.py',
                        '--output',
                        label,
                        *(['--fail'] if label == 'fail' else []),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                ids.append(result.stdout.strip())
            worker = subprocess.run(
                [
                    *command,
                    'serve',
                    '--allow-project',
                    str(project),
                    '--slots',
                    '2',
                    '--once',
                    '--no-notify',
                    '--min-free-gb',
                    '0',
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            self.assertNotIn('\x1b', worker.stdout)
            self.assertIn('Finished', worker.stdout)
            self.assertIn('Failed', worker.stdout)
            self.assertEqual(worker.stdout.count('Fresh external result'), 2)
            self.assertEqual(worker.stdout.count('0 opens | 2 DRC errors | 3 warnings'), 2)
            for job_id, expected in zip(ids, (0, 1)):
                waited = subprocess.run([*command, 'wait', job_id], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(waited.returncode, expected, waited.stderr)
                self.assertIn('Fresh external result', waited.stdout)
                state = json.loads((root / 'queue/jobs' / job_id / 'status.json').read_text())
                self.assertEqual(state['returncode'], expected)
                self.assertTrue(state['source_digest'])


if __name__ == '__main__':
    unittest.main()
