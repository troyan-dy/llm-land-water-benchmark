import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bench import collect, run_with_recovery
from codex_client import CodexClient, CodexError, CodexTimeout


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
