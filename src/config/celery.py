import os

from celery import Celery
from celery.signals import task_postrun, worker_ready

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("yamtrack")

app.config_from_object("django.conf:settings", namespace="CELERY")

# Load task modules from all registered Django apps.
app.autodiscover_tasks()


@worker_ready.connect
def _restart_interrupted(_sender=None, **_kwargs):
    """After a restart, start again the jobs it cut off (see integrations.interrupted)."""
    from django.utils import timezone

    from integrations import interrupted

    try:
        interrupted.after_restart(timezone.now())
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Marking the jobs a restart cut off")
    try:
        from integrations import silo_collections

        silo_collections.release_sync_locks()
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Releasing the Silo sync locks")
    try:
        from integrations import memory_guard

        memory_guard.release_all()  # the jobs that held them were cut off
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Releasing the memory guard's slots")
    # A short wait, so the results of the jobs that were cut off are stored
    app.send_task("Jobs: restart interrupted", countdown=30)
    # Keys made before a scope existed (such as reading e-books) get a new one
    app.send_task("Silo: renew keys lacking scopes", countdown=120)


@task_postrun.connect
def _release_catalog(**_kwargs):
    """Give back the memory of the catalog file a job read (integrations.catalog_store)."""
    from integrations import catalog_store

    catalog_store.release()
