"""A TestCase that runs in Danish, like SiloTrack's server does."""

from django.test import TestCase, override_settings
from django.utils import translation


@override_settings(LANGUAGE_CODE="da")
class DanishTestCase(TestCase):
    """Requests without a browser language, and code outside requests, get Danish."""

    @classmethod
    def setUpClass(cls):
        """Switch to Danish for the whole class."""
        super().setUpClass()
        translation.activate("da")

    @classmethod
    def tearDownClass(cls):
        """Back to the default language."""
        translation.deactivate()
        super().tearDownClass()

    def setUp(self):
        """A request in an earlier test may have switched language."""
        translation.activate("da")
        super().setUp()
