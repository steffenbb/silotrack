from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from integrations import memory_guard


class MemoryGuardTests(SimpleTestCase):
    def setUp(self):
        memory_guard.release_all()

    def tearDown(self):
        memory_guard.release_all()

    def test_a_heavy_job_waits_while_the_server_is_short_of_memory(self):
        ran = []
        job = memory_guard.heavy()(lambda: ran.append(1) or "done")
        with mock.patch.object(memory_guard, "available_mb", return_value=600):
            self.assertIn("skipped", job())
        self.assertEqual(ran, [])
        with mock.patch.object(memory_guard, "available_mb", return_value=4000):
            self.assertEqual(job(), "done")
        self.assertEqual(ran, [1])

    def test_builders_run_one_at_a_time_and_let_go_after(self):
        inner = memory_guard.heavy(build=True)(lambda: "inner")
        outer = memory_guard.heavy(build=True)(inner)
        with mock.patch.object(memory_guard, "available_mb", return_value=4000):
            self.assertIn("skipped", outer())  # the inner build finds the lock held
            self.assertEqual(inner(), "inner")  # and it is free again afterwards
        self.assertIsNone(cache.get(memory_guard.BUILD_LOCK_KEY))

    def test_a_builder_that_waited_longer_goes_first(self):
        ran = []
        with (
            mock.patch.object(memory_guard, "available_mb", return_value=4000),
            mock.patch.object(memory_guard, "current_task", None),
        ):
            cache.set(memory_guard.BUILD_LOCK_KEY, "busy")
            memory_guard._wait_in_line("plot neighbours")
            cache.delete(memory_guard.BUILD_LOCK_KEY)
            catalog = memory_guard.heavy(build=True)(lambda: ran.append("catalog"))
            self.assertIn(
                "skipped", catalog()
            )  # the slot is free, but it is not its turn
            memory_guard._leave_line("plot neighbours")
            catalog()
        self.assertEqual(ran, ["catalog"])

    def test_only_two_reading_jobs_at_once(self):
        third = memory_guard.heavy()(lambda: "third")
        second = memory_guard.heavy()(third)
        first = memory_guard.heavy()(second)
        with mock.patch.object(memory_guard, "available_mb", return_value=4000):
            self.assertIn("skipped", first())
            self.assertEqual(third(), "third")

    def test_the_server_memory_reads(self):
        self.assertTrue(
            memory_guard.available_mb() is None or memory_guard.available_mb() > 0
        )
