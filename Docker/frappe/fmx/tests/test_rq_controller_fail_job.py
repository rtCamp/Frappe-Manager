"""
Tests for fail_current_job_for_worker_pid: the RQ-native way the no-drain kill
ladder (fmx/supervisor/stop_helpers.py) fails a job still running when the warm
shutdown grace period expires, instead of leaving it stuck in StartedJobRegistry.
"""

import unittest
from unittest.mock import MagicMock, patch

from fmx.rq_controller import fail_current_job_for_worker_pid


def _worker(pid, job_id=None):
    w = MagicMock()
    w.pid = pid
    w.get_current_job_id.return_value = job_id
    return w


class TestFailCurrentJobForWorkerPid(unittest.TestCase):
    def test_sends_stop_job_command_for_the_matching_worker(self):
        connection = MagicMock()
        worker = _worker(pid=4242, job_id='job-1')

        with (
            patch('fmx.rq_controller._require_redis_connection', return_value=connection),
            patch('fmx.rq_controller.Worker.all', return_value=[worker]),
            patch('fmx.rq_controller.send_stop_job_command') as mock_send,
        ):
            result = fail_current_job_for_worker_pid(4242)

        mock_send.assert_called_once_with(connection, 'job-1')
        self.assertTrue(result)

    def test_no_worker_matches_the_pid(self):
        worker = _worker(pid=9999, job_id='job-1')

        with (
            patch('fmx.rq_controller._require_redis_connection', return_value=MagicMock()),
            patch('fmx.rq_controller.Worker.all', return_value=[worker]),
            patch('fmx.rq_controller.send_stop_job_command') as mock_send,
        ):
            result = fail_current_job_for_worker_pid(4242)

        mock_send.assert_not_called()
        self.assertFalse(result)

    def test_matching_worker_is_idle(self):
        worker = _worker(pid=4242, job_id=None)

        with (
            patch('fmx.rq_controller._require_redis_connection', return_value=MagicMock()),
            patch('fmx.rq_controller.Worker.all', return_value=[worker]),
            patch('fmx.rq_controller.send_stop_job_command') as mock_send,
        ):
            result = fail_current_job_for_worker_pid(4242)

        mock_send.assert_not_called()
        self.assertFalse(result)

    def test_redis_unavailable_is_a_soft_failure(self):
        with patch('fmx.rq_controller._require_redis_connection', side_effect=RuntimeError("no redis")):
            result = fail_current_job_for_worker_pid(4242)

        self.assertFalse(result)


if __name__ == '__main__':
    unittest.main(verbosity=2)
