import tempfile
from pathlib import Path

from fakeredis import FakeRedisConnection

from .settings import *  # noqa: F403

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,  # noqa: F405
        "TIMEOUT": 18000,  # 5 hours
        "OPTIONS": {
            "CONNECTION_POOL_KWARGS": {"connection_class": FakeRedisConnection},
        },
    },
}

CELERY_TASK_ALWAYS_EAGER = True

TESTING = True

# Steam API key for testing
STEAM_API_KEY = "test_steam_api_key"

# Upstream tests use users without a Silo connection
SILO_ONBOARDING = False

# Upstream tests expect every media type to be available
HIDDEN_MEDIA_TYPES = []

# The Silo catalog file (integrations.catalog_store) is built here in tests
CATALOG_DIR = Path(tempfile.mkdtemp(prefix="catalog-test-"))
