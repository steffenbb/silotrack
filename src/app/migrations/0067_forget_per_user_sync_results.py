"""Delete the stored results of the per-user Silo sync.

The bridge asks for that sync about once a minute per user, and each result
was kept for a week: over 60,000 rows, most of the database and enough to
push the nightly backup past what the Google Drive upload accepts. The task
no longer stores results when it succeeds; failures are still kept.
"""

from django.db import migrations

TASK = "Silo: sync recent history for user"


def forget(apps, schema_editor):  # noqa: ARG001
    TaskResult = apps.get_model("django_celery_results", "TaskResult")  # noqa: N806
    TaskResult.objects.filter(task_name=TASK).exclude(status="FAILURE").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("app", "0066_add_anilist_source"),
        ("django_celery_results", "0014_alter_taskresult_status"),
    ]

    operations = [migrations.RunPython(forget, migrations.RunPython.noop)]
