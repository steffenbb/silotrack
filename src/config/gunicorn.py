import gc
import os

bind = "localhost:23847"
preload_app = True

# Threads, so one page's many small requests (Home loads a dozen rows at
# once) and slow calls to Silo run side by side instead of in a queue.
# Workers still come from WEB_CONCURRENCY (default 1); threads share the
# worker's memory, so this adds almost none.
worker_class = "gthread"
# One worker on purpose: each process keeps its own catalog and users' scores,
# so a second one would work out every user's scores twice. More threads and
# more catalog query slots (integrations.catalog_store) use the cores instead.
threads = int(os.environ.get("GUNICORN_THREADS", "12"))
timeout = 200
max_requests = int(os.environ.get("GUNICORN_MAX_REQUESTS", "10000"))
max_requests_jitter = int(os.environ.get("GUNICORN_MAX_REQUESTS_JITTER", "1000"))

accesslog = "-"
errorlog = "-"


def pre_fork(server, worker):  # noqa: ARG001
    """Freeze preloaded objects so the forked worker keeps sharing their memory."""
    gc.freeze()


def post_fork(server, worker):  # noqa: ARG001
    """In the web process a slow catalog query gives up instead of holding every thread."""
    from integrations import catalog_store  # noqa: PLC0415

    catalog_store.SLOT_WAIT = float(os.environ.get("CATALOG_SLOT_WAIT", "15"))
    catalog_store.QUERY_LIMIT = float(os.environ.get("CATALOG_QUERY_LIMIT", "40"))
    # A new catalog file is opened as soon as it is built, not by the next visitor
    catalog_store.keep_warm()
