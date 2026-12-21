from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from integrations import silo_org


class FakeOrg:
    """The calls the groups page makes, recorded."""

    def __init__(self):
        self.moves = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def group(self, group_id):
        return {"id": group_id, "name": "Børn"} if group_id == "2" else None

    def set_profile_group(self, account_id, profile_id, group_id):
        self.moves.append((account_id, profile_id, group_id))


@override_settings(ROOT_URLCONF="app.tests.admin_urls")
class MoveSeveralTests(TestCase):
    def setUp(self):
        admin = get_user_model().objects.create_superuser("boss", password="x")  # noqa: S106
        self.client.force_login(admin)
        self.org = FakeOrg()
        patcher = mock.patch.object(silo_org, "OrgSession", return_value=self.org)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **data):
        return self.client.post(
            "/admin/silo/grupper/",
            {"action": "move_many", "group_id": "1", **data},
            follow=True,
        )

    def test_moves_every_chosen_profile(self):
        page = self.post(target_group_id="2", profiles=["10|100", "11|110"])
        self.assertEqual(self.org.moves, [("10", "100", "2"), ("11", "110", "2")])
        self.assertContains(page, "2 profiler flyttet til Børn.")

    def test_nothing_chosen_says_so(self):
        page = self.post(target_group_id="2")
        self.assertEqual(self.org.moves, [])
        self.assertContains(page, "Vælg mindst én profil")
