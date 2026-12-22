"""plots.tick: a small backlog goes to this server while Cloudflare is out."""

from unittest import mock

from django.test import SimpleTestCase

from integrations import local_embed, plots, workers_ai


class TickHereTests(SimpleTestCase):
    def _tick(self, waiting, ready=True):
        with (
            mock.patch.object(plots, "running", return_value=False),
            mock.patch.object(plots, "configured", return_value=True),
            mock.patch.object(
                plots, "status", return_value={"waiting": waiting, "finished": 0}
            ),
            mock.patch.object(plots, "_count_finished"),
            mock.patch.object(workers_ai, "probe"),
            mock.patch.object(workers_ai, "background_left", return_value=0.0),
            mock.patch.object(local_embed, "ready", return_value=ready),
            mock.patch.object(plots, "start", return_value=True) as start,
        ):
            return plots.tick(), start

    def test_small_backlog_starts_here(self):
        result, start = self._tick(835)
        self.assertEqual(result, "started here")
        self.assertEqual(start.call_args.kwargs["here"], local_embed.folder())

    def test_big_backlog_or_no_model_waits(self):
        for waiting, ready in ((50_000, True), (835, False), (0, True)):
            result, start = self._tick(waiting, ready)
            self.assertEqual(result, "waiting for tomorrow's allowance")
            start.assert_not_called()


class BrokenRunTests(SimpleTestCase):
    def test_a_run_that_broke_off_is_tried_again(self):
        import json
        import tempfile
        from pathlib import Path

        from django.core.cache import cache

        from integrations import silo_catalog

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(plots, "folder", return_value=Path(tmp)),
        ):
            (Path(tmp) / "last.json").write_text(
                json.dumps({"waiting": 0, "published": 0})
            )
            version = cache.get(silo_catalog.VERSION_KEY) or 0
            cache.set(plots.SEEN_KEY, version, None)
            self.addCleanup(cache.delete, plots.SEEN_KEY)
            with (
                mock.patch.object(plots, "running", return_value=False),
                mock.patch.object(plots, "configured", return_value=True),
                mock.patch.object(workers_ai, "probe"),
                mock.patch.object(workers_ai, "background_left", return_value=1e9),
                mock.patch.object(plots, "start", return_value=True) as start,
            ):
                self.assertEqual(plots.tick(), "nothing new")
                (Path(tmp) / "last.json.part").write_text("")  # the run after broke off
                self.assertTrue(plots.status()["failed"])
                self.assertEqual(plots.tick(), "started")
            start.assert_called_once()

    def test_a_published_file_behind_the_stored_vectors_starts_a_run(self):
        from django.core.cache import cache

        from integrations import plot_build, silo_catalog

        cache.set(plots.SEEN_KEY, cache.get(silo_catalog.VERSION_KEY) or 0, None)
        self.addCleanup(cache.delete, plots.SEEN_KEY)
        last = {"waiting": 0, "stored": 182169, "published": 0, "finished": 0}
        for published, expected in ((123324, "started"), (182169, "nothing new")):
            with (
                mock.patch.object(plots, "running", return_value=False),
                mock.patch.object(plots, "configured", return_value=True),
                mock.patch.object(plots, "status", return_value=last),
                mock.patch.object(plots, "_count_finished"),
                mock.patch.object(
                    plot_build, "_published_count", return_value=published
                ),
                mock.patch.object(workers_ai, "probe"),
                mock.patch.object(workers_ai, "background_left", return_value=1e9),
                mock.patch.object(plots, "start", return_value=True),
            ):
                self.assertEqual(plots.tick(), expected)
