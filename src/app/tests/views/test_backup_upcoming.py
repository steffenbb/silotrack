import gzip
import sqlite3
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from app import upcoming
from app.models import TV, Item, MediaTypes, Season, Sources, Status
from app.tests.danish import DanishTestCase
from events.models import Event


class BackupTests(DanishTestCase):
    """The admin-only database backup."""

    def setUp(self):
        """A small SQLite file stands in for the database."""
        self.dir = tempfile.mkdtemp()
        self.db = Path(self.dir) / "db.sqlite3"
        with sqlite3.connect(self.db) as connection:
            connection.execute("create table t (x text)")
            connection.execute("insert into t values ('hygge')")
        patcher = patch.dict(
            settings.DATABASES["default"],
            {"ENGINE": "django.db.backends.sqlite3", "NAME": str(self.db)},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = get_user_model().objects.create_user(
            username="boss",
            password="x",
            is_staff=True,
        )
        self.user = get_user_model().objects.create_user(username="u", password="x")

    def test_admin_gets_a_gzip_copy(self):
        """The backup is a gzip of a working copy of the database."""
        response = self.client.get(
            reverse("api_backup"),
            HTTP_AUTHORIZATION=f"Bearer {self.admin.token}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("silotrack-", response["Content-Disposition"])
        data = gzip.decompress(b"".join(response.streaming_content))
        copy = Path(self.dir) / "copy.sqlite3"
        copy.write_bytes(data)
        with sqlite3.connect(copy) as connection:
            self.assertEqual(
                connection.execute("select x from t").fetchone(), ("hygge",)
            )

    def test_core_backup_leaves_out_what_is_built_again(self):
        """?scope=core empties Silo's catalog and the task log, and keeps the rest."""
        with sqlite3.connect(self.db) as connection:
            connection.execute(
                "create table users_silotitle (content_id text, overview text)"
            )
            connection.executemany(
                "insert into users_silotitle values (?, ?)",
                [(f"m{n}", "x" * 500) for n in range(200)],
            )
        response = self.client.get(
            reverse("api_backup") + "?scope=core",
            HTTP_AUTHORIZATION=f"Bearer {self.admin.token}",
        )
        self.assertEqual(response["X-Backup-Scope"], "core")
        copy = Path(self.dir) / "core.sqlite3"
        copy.write_bytes(gzip.decompress(b"".join(response.streaming_content)))
        with sqlite3.connect(copy) as connection:
            self.assertEqual(
                connection.execute("select x from t").fetchone(), ("hygge",)
            )
            self.assertEqual(
                connection.execute("select count(*) from users_silotitle").fetchone(),
                (0,),
            )
        with sqlite3.connect(self.db) as connection:  # the database itself is untouched
            self.assertEqual(
                connection.execute("select count(*) from users_silotitle").fetchone(),
                (200,),
            )

    def test_backup_key_works_without_a_user(self):
        """The dedicated backup key downloads the backup; a wrong one does not."""
        with self.settings(BACKUP_TOKEN="k" * 40):
            ok = self.client.get(reverse("api_backup"), HTTP_X_BACKUP_TOKEN="k" * 40)
            bad = self.client.get(reverse("api_backup"), HTTP_X_BACKUP_TOKEN="nope")
        self.assertEqual(ok.status_code, 200)
        b"".join(ok.streaming_content)
        self.assertIn(bad.status_code, (401, 403))

    def test_empty_backup_key_is_off(self):
        """With no key configured, an empty header does not get in."""
        with self.settings(BACKUP_TOKEN=""):
            response = self.client.get(reverse("api_backup"), HTTP_X_BACKUP_TOKEN="")
        self.assertIn(response.status_code, (401, 403))

    def test_others_are_refused(self):
        """Users who are not staff cannot download the database."""
        response = self.client.get(
            reverse("api_backup"),
            HTTP_AUTHORIZATION=f"Bearer {self.user.token}",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get(reverse("api_backup")).status_code, 401)


class UpcomingTests(DanishTestCase):
    """Home's Kommende afsnit row."""

    def test_next_episode_of_a_followed_series(self):
        """An episode of a series in progress airing soon is shown, with its day."""
        user = get_user_model().objects.create_user(username="v", password="x")
        tv_item = Item.objects.create(
            media_id="95396",
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            title="Severance",
            image="img",
        )
        season_item = Item.objects.create(
            media_id="95396",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            season_number=2,
            title="Severance",
            image="img",
        )
        tv = TV.objects.create(item=tv_item, user=user, status=Status.IN_PROGRESS.value)
        Season.objects.filter(item=season_item, user=user).delete()
        Season.objects.get_or_create(
            item=season_item,
            user=user,
            related_tv=tv,
            defaults={"status": Status.IN_PROGRESS.value},
        )
        Event.objects.create(
            item=season_item,
            content_number=5,
            datetime=timezone.now() + timedelta(days=1),
        )

        cards = upcoming.upcoming(user)

        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["title"], "Severance")
        self.assertEqual(cards[0]["episode"], 5)
        self.assertEqual(cards[0]["day"], "I morgen")

        self.client.force_login(user)
        page = self.client.get(reverse("home_upcoming"))
        self.assertContains(page, "Kommende afsnit")
        self.assertContains(page, "I morgen")
