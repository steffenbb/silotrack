from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from integrations import catalog_store, tasks

LOCMEM = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "catalog-gap",
    }
}


@override_settings(CACHES=LOCMEM)
class CatalogGapTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        inline = mock.patch.object(catalog_store, "_inline", return_value=False)
        inline.start()
        self.addCleanup(inline.stop)
        self.task = mock.patch.object(tasks.silo_catalog_store, "apply_async")
        self.sent = self.task.start()
        self.addCleanup(self.task.stop)

    def built(self, minutes_ago):
        return mock.patch.multiple(
            catalog_store,
            info=mock.Mock(return_value={"at": "x"}),
            age=mock.Mock(return_value=minutes_ago * 60),
        )

    def test_a_routine_build_waits_for_the_gap(self):
        with self.built(20):
            catalog_store.request_build()
            catalog_store.request_build()  # one is enough
        self.assertEqual(self.sent.call_count, 1)
        self.assertEqual(
            self.sent.call_args.kwargs["countdown"], catalog_store.BUILD_GAP - 20 * 60
        )

    def test_an_old_file_is_built_at_once(self):
        with self.built(70):
            catalog_store.request_build()
        self.assertEqual(self.sent.call_args.kwargs["countdown"], 0)

    def test_an_urgent_build_does_not_wait(self):
        with self.built(5):
            catalog_store.request_build()
            catalog_store.request_build(urgent=True)
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(self.sent.call_args.kwargs, {"kwargs": {"urgent": True}})

    def test_a_routine_build_overtaken_by_an_urgent_one_waits_again(self):
        with self.built(10), mock.patch.object(catalog_store, "build") as build:
            result = tasks.silo_catalog_store.run(urgent=False)
        build.assert_not_called()
        self.assertEqual(result, "built a little while ago")
        self.assertEqual(
            self.sent.call_args.kwargs["countdown"], catalog_store.BUILD_GAP - 10 * 60
        )
