from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase

from events import tasks
from events.calendar import main


class ReloadCalendarLockTests(TestCase):
    """Only one full calendar reload runs at a time."""

    def setUp(self):
        """Start with no locks."""
        cache.clear()
        self.user = get_user_model().objects.create_user(username="u", password="x")  # noqa: S106

    @patch("events.tasks.fetch_releases", return_value="done")
    def test_second_full_reload_is_skipped(self, fetch):
        """While one reload for everyone runs, another one does nothing."""
        cache.set(tasks.FULL_RELOAD_LOCK, "other", 60)

        result = tasks.reload_calendar()

        self.assertIn("Skipped", result)
        fetch.assert_not_called()

    @patch("events.tasks.fetch_releases", return_value="done")
    def test_user_reload_is_skipped_during_full_reload(self, fetch):
        """The reload for everyone already covers the user."""
        cache.set(tasks.FULL_RELOAD_LOCK, "other", 60)

        self.assertIn("Skipped", tasks.reload_calendar(self.user))
        fetch.assert_not_called()

    @patch("events.tasks.fetch_releases", return_value="done")
    def test_lock_is_released_after_the_run(self, fetch):
        """A finished reload frees the lock for the next one."""
        self.assertEqual(tasks.reload_calendar(), "done")
        self.assertIsNone(cache.get(tasks.FULL_RELOAD_LOCK))
        self.assertEqual(tasks.reload_calendar(), "done")
        self.assertEqual(fetch.call_count, 2)

    @patch("events.tasks.fetch_releases", return_value="done")
    def test_single_items_are_not_locked(self, fetch):
        """Updating a few titles runs even during a full reload."""
        cache.set(tasks.FULL_RELOAD_LOCK, "other", 60)

        self.assertEqual(tasks.reload_calendar(items_to_process=["item"]), "done")
        fetch.assert_called_once()


class ChunkedReloadTests(TestCase):
    """A big reload saves its work chunk by chunk."""

    def test_saves_every_chunk(self):
        """Events are saved per chunk, and the lock is renewed per chunk."""
        items = [type("I", (), {"source": "tmdb", "__str__": lambda s: "x"})()]
        items *= main.CHUNK_SIZE * 2 + 1
        renewed = []
        with (
            patch.object(main, "process_items", return_value=[]) as process,
            patch.object(main, "save_events", return_value=set()) as save,
            patch.object(main, "cleanup_invalid_events"),
            patch.object(main, "format_items", return_value=""),
        ):
            main.fetch_releases(
                items_to_process=items,
                on_chunk=lambda: renewed.append(1),
            )

        self.assertEqual(process.call_count, 3)
        self.assertEqual(save.call_count, 3)
        self.assertEqual(len(renewed), 3)
