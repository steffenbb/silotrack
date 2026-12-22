"""/health/jobs/: the long jobs running now, for a deploy to wait on."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from django_celery_results.models import TaskResult


class HealthJobsTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            username="admin", password="x", is_staff=True
        )

    def started(self, name, minutes):
        result = TaskResult.objects.create(
            task_id=f"{name}-{minutes}", task_name=name, status="STARTED"
        )
        TaskResult.objects.filter(pk=result.pk).update(
            date_created=timezone.now() - timedelta(minutes=minutes)
        )

    def test_long_jobs_running_now(self):
        self.started("Silo: catalog file", 2)
        self.started("Silo: Til dig rows", 5)
        self.started("Silo: Til dig rows", 90)  # cut off by a restart long ago
        self.started("Push: Silo notifications", 1)  # short: no reason to wait
        self.client.force_login(self.staff)
        body = self.client.get("/health/jobs/").json()
        self.assertTrue(body["busy"])
        self.assertEqual(
            [j["name"] for j in body["running"]],
            ["Silo: Til dig rows", "Silo: catalog file"],
        )

    def test_quiet_and_staff_only(self):
        self.client.force_login(self.staff)
        self.assertEqual(
            self.client.get("/health/jobs/").json(), {"busy": False, "running": []}
        )
        self.client.force_login(
            get_user_model().objects.create_user(username="viewer", password="x")
        )
        self.assertEqual(self.client.get("/health/jobs/").status_code, 403)
