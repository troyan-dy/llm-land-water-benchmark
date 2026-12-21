import csv
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bench import collect, connect, pending_points, prepare, run_with_recovery, select_models
from codex_client import CodexClient, CodexError, CodexTimeout
from geography import Point, contains, inside_ring
from report import export


class RunRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.args = SimpleNamespace(wait_for_quota=False)
        self.client = CodexClient(timeout=0)

    def test_timeout_retries_the_same_run(self):
        with self.assertRaises(CodexTimeout) as error:
            self.client.receive(0, 'turn/completed')
        self.assertIn('turn/completed', str(error.exception))

        with patch('bench.run', side_effect=(error.exception, None)) as run, patch('bench.time.sleep') as sleep:
            run_with_recovery(self.args)
        self.assertEqual([call.args for call in run.call_args_list], [(self.args,), (self.args,)])
        sleep.assert_called_once_with(5)

    def test_repeated_timeouts_exhaust_the_retry_limit(self):
        with patch('bench.run', side_effect=CodexTimeout('turn/completed')) as run, patch('bench.time.sleep') as sleep:
            with self.assertRaises(CodexTimeout):
                run_with_recovery(self.args)
        self.assertEqual(run.call_count, 4)
        self.assertEqual([call.args for call in sleep.call_args_list], [(5,), (10,), (20,)])

    def test_tool_use_is_never_retried(self):
        with patch('bench.run', side_effect=CodexError('webSearch')) as run, patch('bench.time.sleep') as sleep:
            with self.assertRaisesRegex(CodexError, 'webSearch'):
                run_with_recovery(self.args)
        run.assert_called_once_with(self.args)
        sleep.assert_not_called()

    def test_inflight_tool_error_takes_precedence_over_timeout(self):
        def fail(_, job):
            raise job

        jobs = [CodexTimeout('turn/completed'), CodexError('webSearch')]
        with patch('bench.classify', side_effect=fail):
            with self.assertRaisesRegex(CodexError, 'webSearch'):
                collect(None, [object(), object()], jobs)


class GeographyTest(unittest.TestCase):
    def test_point_prompt_formats_hemispheres(self):
        ne = Point(col=0, row=0, lat=15.0, lon=30.0, expected='Land')
        sw = Point(col=1, row=1, lat=-45.5, lon=-120.5, expected='Water')
        self.assertTrue(ne.prompt().endswith('15.0° N, 30.0° E'))
        self.assertTrue(sw.prompt().endswith('45.5° S, 120.5° W'))

    def test_contains_respects_outer_ring_and_holes(self):
        outer = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0), (0.0, 0.0)]
        hole = [(3.0, 3.0), (7.0, 3.0), (7.0, 7.0), (3.0, 7.0), (3.0, 3.0)]
        polygons = [((0.0, 0.0, 10.0, 10.0), [outer, hole])]
        self.assertTrue(inside_ring(1.0, 1.0, outer))
        self.assertTrue(contains(1.0, 1.0, polygons))
        self.assertFalse(contains(5.0, 5.0, polygons))
        self.assertFalse(contains(12.0, 5.0, polygons))


class CodexClientStopTest(unittest.TestCase):
    def test_stop_kills_hung_process_and_closes_streams(self):
        client = CodexClient(timeout=5)
        process = MagicMock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired('codex', 5), 0]
        process.stdin.closed = False
        process.stdout.closed = False
        client.process = process

        client.stop()

        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        process.stdin.close.assert_called_once_with()
        process.stdout.close.assert_called_once_with()


class BenchSelectionAndStorageTest(unittest.TestCase):
    def setUp(self):
        self.catalog = {
            'gpt-6.2-sol': {
                'model': 'gpt-6.2-sol',
                'isDefault': True,
                'defaultReasoningEffort': 'medium',
                'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, {'reasoningEffort': 'medium'}],
            },
            'gpt-6.2-astra': {
                'model': 'gpt-6.2-astra',
                'isDefault': False,
                'defaultReasoningEffort': 'low',
                'supportedReasoningEfforts': [{'reasoningEffort': 'low'}],
            },
        }

    def test_select_models_defaults_and_deduplication(self):
        self.assertEqual(select_models(self.catalog, None), [('gpt-6.2-sol', 'medium')])
        self.assertEqual(
            select_models(self.catalog, ['gpt-6.2-sol:low', 'gpt-6.2-sol:low', 'gpt-6.2-astra']),
            [('gpt-6.2-sol', 'low'), ('gpt-6.2-astra', 'low')],
        )

    def test_select_models_rejects_unknown_model_or_effort(self):
        with self.assertRaisesRegex(ValueError, 'not in the catalog'):
            select_models(self.catalog, ['unknown-model'])
        with self.assertRaisesRegex(ValueError, 'supports these reasoning efforts'):
            select_models(self.catalog, ['gpt-6.2-astra:high'])

    def test_prepare_pending_points_and_report_export(self):
        sample_points = [
            Point(col=0, row=0, lat=75.0, lon=-165.0, expected='Water'),
            Point(col=1, row=0, lat=75.0, lon=-135.0, expected='Land'),
            Point(col=2, row=0, lat=75.0, lon=-105.0, expected='Land'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with closing(connect(out / 'run.sqlite3')) as db:
                with patch('bench.grid', return_value=sample_points):
                    prepare(db, step=30, seed=0)
                    with self.assertRaisesRegex(ValueError, '--step 30 and --seed 0'):
                        prepare(db, step=15, seed=0)

                series = [('model<x>', 'low')]
                self.assertEqual(len(pending_points(db, series, target=3)), 3)
                with db:
                    db.executemany(
                        'INSERT INTO answers VALUES (?, ?, ?, ?, ?, ?, ?)',
                        [
                            ('model<x>', 'low', 1, 'Water', 'Water', 1000, 'codex 1.0'),
                            ('model<x>', 'low', 2, None, 'Maybe', 2000, 'codex 1.0'),
                        ],
                    )
                remaining = pending_points(db, series, target=3)
                self.assertEqual([item[0] for item in remaining], [3])

                export(db, out)
                html = (out / 'index.html').read_text(encoding='utf-8')
                self.assertIn('model&lt;x&gt;', html)
                self.assertIn('50.0%', html)
                with (out / 'answers.csv').open(encoding='utf-8-sig') as handle:
                    rows = list(csv.DictReader(handle))
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]['predicted'], 'Water')
                self.assertEqual(rows[1]['predicted'], '')
