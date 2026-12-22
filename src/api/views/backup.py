"""A compressed copy of SiloTrack's database, for the nightly backup."""

import gzip
import hmac
import os
import shutil
import sqlite3
import tempfile

from django.conf import settings
from django.http import StreamingHttpResponse
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import views as drf_views
from rest_framework.permissions import BasePermission, IsAdminUser
from rest_framework.response import Response

CHUNK = 1024 * 1024
# ?scope=core leaves out what the server builds again by itself: Silo's catalog
# (titles with TMDB, Trakt and MovieLens data; synced from Silo and looked up anew),
# who sees which titles, the calendar's coming episodes (fetched again for what users
# follow), sign-in sessions and Celery's task log. Users, what they watched and rated,
# lists, friends and settings all stay. The whole file grew past 100 MB with the
# catalog; this one fits where the nightly copy goes.
REBUILT_TABLES = (
    "users_silotitle",
    "users_silovisible",
    "events_event",
    "django_session",
    "django_celery_results_taskresult",
    "django_celery_results_groupresult",
    "django_celery_results_chordcounter",
)


def _drop_rebuilt(path):
    """Empty the tables the server fills again by itself, then make the file small."""
    copy = sqlite3.connect(path)
    try:
        present = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in REBUILT_TABLES:
            if table in present:
                copy.execute(f'DELETE FROM "{table}"')  # noqa: S608 - our own names
        copy.commit()
        copy.execute("VACUUM")
    finally:
        copy.close()


def _stream_and_delete(path, workdir):
    try:
        with open(path, "rb") as backup:  # noqa: PTH123
            while chunk := backup.read(CHUNK):
                yield chunk
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _has_backup_token(request):
    """Whether the request carries the dedicated backup key (BACKUP_TOKEN)."""
    if request is None:
        return False
    expected = settings.BACKUP_TOKEN
    given = request.headers.get("X-Backup-Token", "")
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


class BackupTokenOrAdmin(BasePermission):
    """The nightly backup's own key, or an admin's API token."""

    def has_permission(self, request, view):  # noqa: ARG002
        """Allow the backup key or a staff user."""
        return _has_backup_token(request) or IsAdminUser().has_permission(request, view)


@extend_schema(exclude=True)
class BackupView(drf_views.APIView):
    """GET a gzip of the SQLite database (admins only).

    SQLite's VACUUM INTO makes a consistent, compact copy while the app keeps
    running; the copy is compressed, streamed and then deleted.
    """

    permission_classes = [BackupTokenOrAdmin]
    # The backup key is not a user; requests with it skip user authentication

    def get_authenticators(self):
        """Use the normal API authentication unless the backup key is sent."""
        if _has_backup_token(self.request):
            return []
        return super().get_authenticators()

    def get(self, request):
        """Return the database as silotrack-YYYY-MM-DD.sqlite3.gz (?scope=core: without
        the tables the server builds again, REBUILT_TABLES)."""
        core = request.query_params.get("scope") == "core"
        database = settings.DATABASES["default"]
        if "sqlite3" not in database["ENGINE"]:
            return Response({"detail": "Only SQLite databases are backed up here."}, status=501)

        workdir = tempfile.mkdtemp(prefix="th-backup-")
        copy_path = os.path.join(workdir, "db.sqlite3")  # noqa: PTH118
        gz_path = os.path.join(workdir, "db.sqlite3.gz")  # noqa: PTH118
        try:
            # VACUUM INTO writes a consistent, compact copy: space freed by
            # deleted rows is left out, so the backup stays small
            source = sqlite3.connect(str(database["NAME"]))
            try:
                source.execute("VACUUM INTO ?", (copy_path,))
            finally:
                source.close()
            if core:
                _drop_rebuilt(copy_path)
            with open(copy_path, "rb") as raw, gzip.open(gz_path, "wb", 6) as packed:  # noqa: PTH123
                shutil.copyfileobj(raw, packed, CHUNK)
            os.remove(copy_path)  # noqa: PTH107
        except Exception:
            shutil.rmtree(workdir, ignore_errors=True)
            raise

        name = f"silotrack-{timezone.localtime():%Y-%m-%d}.sqlite3.gz"
        response = StreamingHttpResponse(
            _stream_and_delete(gz_path, workdir),
            content_type="application/gzip",
        )
        response["Content-Disposition"] = f'attachment; filename="{name}"'
        response["Content-Length"] = str(os.path.getsize(gz_path))  # noqa: PTH202
        response["Cache-Control"] = "no-store"
        response["X-Backup-Scope"] = "core" if core else "full"
        from integrations import silo_health  # noqa: PLC0415

        silo_health.record_backup(
            os.path.getsize(gz_path),  # noqa: PTH202
            "backup-nøgle" if _has_backup_token(request) else request.user.username,
        )
        return response
