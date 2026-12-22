from datetime import timedelta
from unittest.mock import MagicMock

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from django_celery_results.models import TaskResult

from integrations import interrupted

LOST = '{"exc_type": "WorkerLostError", "exc_message": ["Worker exited prematurely: signal 15 (SIGTERM)"]}'


def stored(task_id, name, result, args="(5,)", status="FAILURE"):
    """Store a task result as django-celery-results does."""
    return TaskResult.objects.create(
        task_id=task_id,
        task_name=name,
        status=status,
        result=result,
        task_args=args,
        task_kwargs="{}",
        date_done=timezone.now(),
    )


class InterruptedJobTests(TestCase):
    """Jobs cut off by a restart are told apart and started again."""

    def setUp(self):
        """Start with nothing remembered."""
        cache.clear()

    def test_only_safe_interrupted_jobs_are_started_again_once(self):
        """A cut-off import runs again; real failures and unsafe jobs do not."""
        stored("a", "Silo: import history", LOST, args="'(5,)'")
        stored("b", "Silo: import history", '{"exc_type": "ValueError"}')
        stored("c", "Send daily digest", LOST)
        app = MagicMock()

        self.assertEqual(interrupted.restart_interrupted(app), 1)
        app.send_task.assert_called_once_with(
            "Silo: import history", args=[5], kwargs={}
        )
        self.assertTrue(interrupted.was_retried("a"))

        # Not started a second time
        self.assertEqual(interrupted.restart_interrupted(app), 0)

    def test_is_interrupted(self):
        """Only the restart error counts."""
        self.assertTrue(interrupted.is_interrupted(MagicMock(result=LOST)))
        self.assertFalse(interrupted.is_interrupted(MagicMock(result="boom")))
        self.assertFalse(interrupted.is_interrupted(MagicMock(result=None)))

    def test_a_replaced_server_leaves_its_jobs_running_they_count_as_cut_off(self):
        """Jobs left "running" by the old server are stored as cut off, run again, and their marks go."""
        cache.set("trakt-refresh-running", 1)
        cache.set("tags-check-running", "1")
        old = stored("t", "Silo: Trakt related titles", "", args="()", status="STARTED")
        TaskResult.objects.filter(task_id="t").update(
            date_created=timezone.now() - timedelta(minutes=20)
        )
        stored(
            "u", "Silo: tag check", "", args="()", status="STARTED"
        )  # started by the new worker
        booted = timezone.now() - timedelta(minutes=1)
        TaskResult.objects.filter(task_id="u").update(date_created=timezone.now())

        self.assertEqual(interrupted.after_restart(booted), 1)
        old.refresh_from_db()
        self.assertEqual(old.status, "FAILURE")
        self.assertTrue(interrupted.is_interrupted(old))
        self.assertEqual(TaskResult.objects.get(task_id="u").status, "STARTED")
        self.assertIsNone(cache.get("trakt-refresh-running"))
        self.assertIsNone(cache.get("tags-check-running"))

        app = MagicMock()
        self.assertEqual(interrupted.restart_interrupted(app), 1)
        app.send_task.assert_called_once_with(
            "Silo: Trakt related titles", args=[], kwargs={}
        )

    def test_a_job_that_ran_again_since_is_not_started_once_more(self):
        """When its schedule came round after the cut-off, nothing more is started."""
        stored("a", "Silo: tag check", LOST, args="()")
        TaskResult.objects.filter(task_id="a").update(
            date_created=timezone.now() - timedelta(minutes=30)
        )
        stored("b", "Silo: tag check", '"done"', args="()", status="SUCCESS")
        app = MagicMock()
        self.assertEqual(interrupted.restart_interrupted(app), 0)
