"""Django settings for Yamtrack project."""

import json
import sys
import warnings
import zoneinfo
from pathlib import Path
from urllib.parse import urljoin, urlparse

from celery.schedules import crontab
from decouple import (
    Config,
    Csv,
    RepositorySecret,
    Undefined,
    UndefinedValueError,
    config,
    undefined,
)
from django.core.cache import CacheKeyWarning
from django.core.exceptions import ImproperlyConfigured

BASE_URL = config("BASE_URL", default=None)
if BASE_URL:
    FORCE_SCRIPT_NAME = BASE_URL

REDIS_PREFIX = config("REDIS_PREFIX", default=None)

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


def secret(key, default=undefined, **kwargs):
    """Try to read a config value from a secret file.

    If only the filename is given, try to read from /run/secrets/<key>.
    If an absolute path is specified, try to read from this path.
    """
    has_default = not isinstance(default, Undefined)
    file_default = default if has_default else None

    file = config(key, file_default, **kwargs)

    if file is None:
        return default if has_default else undefined
    if file == file_default:
        return file_default

    path = Path(file)
    try:
        if path.is_absolute():
            secret_value = Config(RepositorySecret(path.parent))(
                path.stem,
                default,
                **kwargs,
            )
        else:
            secret_value = Config(RepositorySecret())(file, default, **kwargs)
    except (
        FileNotFoundError,
        IsADirectoryError,
        UndefinedValueError,
    ) as err:
        msg = f"File from {key} not found. Please check the path and filename."
        raise UndefinedValueError(msg) from err
    else:
        if isinstance(secret_value, str):
            return secret_value.strip()
        return secret_value


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/stable/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
_DEFAULT_SECRET_KEY = "ifx7bdUWo5EwC2NQNihjRjOrW00Cdv5Y"  # noqa: S105
SECRET_KEY = config(
    "SECRET",
    default=secret("SECRET_FILE", default=_DEFAULT_SECRET_KEY),
)


# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config("DEBUG", default=False, cast=bool)

INTERNAL_IPS = ["127.0.0.1"]

ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="*", cast=Csv())

if ALLOWED_HOSTS != ["*"]:
    if "localhost" not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append("localhost")
    if "127.0.0.1" not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append("127.0.0.1")


CSRF_TRUSTED_ORIGINS = config("CSRF", default="", cast=Csv())

URLS = config("URLS", default="", cast=Csv())

for url in URLS:
    CSRF_TRUSTED_ORIGINS.append(url)
    ALLOWED_HOSTS.append(urlparse(url).hostname)

if BASE_URL:
    CSRF_COOKIE_PATH = BASE_URL + "/"

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Application definition

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.admin",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "api",
    "app",
    "events",
    "integrations",
    "lists",
    "users",
    "friends",
    "django_celery_beat",
    "django_celery_results",
    "django_select2",
    "simple_history",
    "widget_tweaks",
    "health_check",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "django.contrib.humanize",
    "rest_framework",
    "drf_spectacular",
]

REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "api.authentication.BearerAuthentication",
        "api.authentication.APIKeyAuthentication",
    ],
    "DEFAULT_SCHEMA_CLASS": "api.schemas.ApiAutoSchema",
    "DEFAULT_RENDERER_CLASSES": ("rest_framework.renderers.JSONRenderer",),
    "EXCEPTION_HANDLER": "api.exceptions.api_exception_handler",
}

APPEND_SLASH = True

MIDDLEWARE = [
    # How long each page takes on the server, for the admin health page
    "app.timing.TimingMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "app.middleware.UserLanguageMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.contrib.auth.middleware.LoginRequiredMiddleware",
    "simple_history.middleware.HistoryRequestMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "app.middleware.ProviderAPIErrorMiddleware",
    # A slow catalog gives up on a row; the row asks again shortly
    "app.middleware.CatalogBusyMiddleware",
    "app.opdag_snapshot.OpdagSnapshotMiddleware",
    # Convert HTML 404s for API requests into JSON responses
    "api.middleware.ApiJsonErrorMiddleware",
]

if DEBUG:
    INSTALLED_APPS.append("debug_toolbar")
    MIDDLEWARE.insert(0, "debug_toolbar.middleware.DebugToolbarMiddleware")

YAMTRACK_AUTO_LOGIN_USERNAME = config("YAMTRACK_AUTO_LOGIN_USERNAME", default=None)
if YAMTRACK_AUTO_LOGIN_USERNAME:
    _index = MIDDLEWARE.index("django.contrib.auth.middleware.AuthenticationMiddleware")
    # This allows auto-login if the user is not already authenticated.
    MIDDLEWARE.insert(_index + 1, "app.middleware.AutoLoginMiddleware")

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.template.context_processors.i18n",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "django.template.context_processors.media",
                "app.context_processors.export_vars",
                "app.context_processors.media_enums",
                "app.context_processors.persistent_messages",
            ],
        },
    },
]

AUTHENTICATION_BACKENDS = [
    # First: accounts set up from a Silo login sign in with the Silo password
    "users.silo_auth.SiloPasswordBackend",
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

WSGI_APPLICATION = "config.wsgi.application"

# Database
# https://docs.djangoproject.com/en/stable/ref/settings/#databases

# create db folder if it doesn't exist
Path(BASE_DIR / "db").mkdir(parents=True, exist_ok=True)

if config("DB_HOST", default=None):
    DB_POOL_MIN_SIZE = config("DB_POOL_MIN_SIZE", default=1, cast=int)
    DB_POOL_MAX_SIZE = config("DB_POOL_MAX_SIZE", default=4, cast=int)

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "HOST": config("DB_HOST"),
            "NAME": config("DB_NAME", default=secret("DB_NAME_FILE")),
            "USER": config("DB_USER", default=secret("DB_USER_FILE", default=None)),
            "PASSWORD": config(
                "DB_PASSWORD",
                default=secret("DB_PASSWORD_FILE", default=None),
            ),
            "PORT": config("DB_PORT", default=""),
            "OPTIONS": {
                "pool": {
                    "min_size": DB_POOL_MIN_SIZE,
                    "max_size": DB_POOL_MAX_SIZE,
                },
            },
        },
    }

    sslmode = config("DB_SSL_MODE", default=None)
    if sslmode:
        DATABASES["default"]["OPTIONS"]["sslmode"] = sslmode

    sslcertmode = config("DB_SSL_CERT_MODE", default=None)
    if sslcertmode:
        DATABASES["default"]["OPTIONS"]["sslcertmode"] = sslcertmode

else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db" / "db.sqlite3",
            "OPTIONS": {
                "timeout": 10,
                "transaction_mode": "IMMEDIATE",
                "init_command": (
                    "PRAGMA journal_mode=WAL;"
                    "PRAGMA synchronous=NORMAL;"
                    "PRAGMA mmap_size=134217728;"
                    "PRAGMA journal_size_limit=27103364;"
                    "PRAGMA cache_size=2000;"
                ),
            },
        },
    }

# Cache
# https://docs.djangoproject.com/en/stable/topics/cache/
CACHE_TIMEOUT = 86400  # 24 hours
REDIS_URL = config("REDIS_URL", default="redis://localhost:6379")
KEY_PREFIX = f"{REDIS_PREFIX}" if REDIS_PREFIX else ""
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "TIMEOUT": CACHE_TIMEOUT,
        "VERSION": 20,
        "KEY_PREFIX": KEY_PREFIX,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
        },
    },
}

# not using Memcached, ignore CacheKeyWarning
# https://docs.djangoproject.com/en/stable/topics/cache/#cache-key-warnings
warnings.simplefilter("ignore", CacheKeyWarning)


# Password validation
# https://docs.djangoproject.com/en/stable/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
]

# Logging
# https://docs.djangoproject.com/en/stable/topics/logging/
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "loggers": {
        "requests_ratelimiter.requests_ratelimiter": {
            "level": "WARNING",
        },
        "psycopg": {
            "level": "DEBUG" if DEBUG else "WARNING",
        },
        "urllib3": {
            "level": "WARNING",
        },
        "celery.utils.functional": {
            "level": "WARNING",
        },
        "fakeredis": {
            "level": "WARNING",
        },
    },
    "formatters": {
        "verbose": {
            # format consistent with gunicorn's
            "format": "[{asctime}] [{process}] [{levelname}] {message}",
            "datefmt": "%Y-%m-%d %H:%M:%S %z",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
            "level": "DEBUG" if DEBUG else "INFO",
        },
    },
    "root": {"handlers": ["console"], "level": "DEBUG" if DEBUG else "INFO"},
}

# Internationalization
# https://docs.djangoproject.com/en/stable/topics/i18n/

LANGUAGE_CODE = config("LANGUAGE_CODE", default="en")

LANGUAGES = [
    ("da", "Dansk"),
    ("en", "English"),
    ("it-it", "Italiano"),
]

LOCALE_PATHS = [
    BASE_DIR / "locale",
]

TIME_ZONE = config("TZ", default="UTC")

USE_I18N = True

USE_TZ = True

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/stable/howto/static-files/

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

STATICFILES_DIRS = [BASE_DIR / "static"]

if BASE_URL:
    STATIC_URL = f"{BASE_URL}/static/"

# Default primary key field type
# https://docs.djangoproject.com/en/stable/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Auth settings

LOGIN_URL = "account_login"

LOGIN_REDIRECT_URL = "home"

AUTH_USER_MODEL = "users.User"

# Yamtrack settings

# For CSV imports and the Trakt export archive
FILE_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024  # 50 MB

VERSION = config("VERSION", default="dev")

ADMIN_ENABLED = config("ADMIN_ENABLED", default=False, cast=bool)

# Accounts given admin access at startup (comma-separated usernames)
ADMIN_USERNAMES = config("ADMIN_USERNAMES", default="", cast=Csv())

TRACK_TIME = config("TRACK_TIME", default=True, cast=bool)

# SiloTrack settings

# Name shown in the UI, page titles and the web app manifest
APP_NAME = config("APP_NAME", default="SiloTrack")
# Display name of the connected Silo server (used in FAQ/templates)
SERVER_NAME = config("SERVER_NAME", default="Silo")

# Media types hidden for everyone: left out of the sidebar, search,
# preferences and statistics, whatever a user's own setting says
HIDDEN_MEDIA_TYPES = config(
    "HIDDEN_MEDIA_TYPES",
    default="manga,game,comic,boardgame",
    cast=Csv(),
)

# Key for the nightly database backup (/api/v1/backup/, header X-Backup-Token).
# It only allows downloading the backup; empty turns the key off.
BACKUP_TOKEN = config("BACKUP_TOKEN", default="")

# The Silo server users connect to from the Integrations page
SILO_URL = config("SILO_URL", default="").rstrip("/")
# Optional comma-separated Silo library IDs that should include a Danish row in the default preset
SILO_DANISH_LIBRARIES = [
    int(item)
    for item in config("SILO_DANISH_LIBRARIES", default="", cast=Csv())
    if item.strip().isdigit()
]
# SiloBooks: Silo's audiobooks and e-books, same login (welcome mail, Home card)
BOOKS_URL = config("BOOKS_URL", default="").rstrip("/")
# The address Jellyfin apps (Infuse, Moonfin...) connect to; empty uses what Silo reports
SILO_JELLYFIN_URL = config("SILO_JELLYFIN_URL", default="").rstrip("/")

# Mail through Resend. Without a key, mails are logged and marked failed.
RESEND_API_KEY = config("RESEND_API_KEY", default="")
RESEND_WEBHOOK_SECRET = config("RESEND_WEBHOOK_SECRET", default="")
MAIL_FROM = config("MAIL_FROM", default="SiloTrack <noreply@example.com>")
MAIL_REPLY_TO = config("MAIL_REPLY_TO", default="")
# The address links in mails point to
SITE_URL = config(
    "SITE_URL",
    default=(URLS[0] if URLS else "http://localhost:8000"),
).rstrip("/")
# Store links for Silo's own app, shown on welcome pages when set
SILO_APP_STORE_URL = config(
    "SILO_APP_STORE_URL",
    default="https://apps.apple.com/us/app/silo-media-player/id6784878771",
)
SILO_PLAY_STORE_URL = config(
    "SILO_PLAY_STORE_URL",
    default="https://play.google.com/store/apps/details?id=org.siloserver.silo",
)

# Let anyone with a working Silo API key create an account, even while
# REGISTRATION is off
SILO_SIGNUP = config("SILO_SIGNUP", default=True, cast=bool)

# Send users without a Silo connection from Home to the setup guide
SILO_ONBOARDING = config("SILO_ONBOARDING", default=True, cast=bool)

# The bridge's status page (its GET /), read by the admin's "watching now"
# page; empty to leave the bridge column out
SILO_BRIDGE_STATUS_URL = config("SILO_BRIDGE_STATUS_URL", default="")

# Shared secret the Silo bridge sends to read connected users. The bridge
# endpoints answer 404 while it is empty.
SILO_BRIDGE_SECRET = config(
    "SILO_BRIDGE_SECRET",
    default=secret("SILO_BRIDGE_SECRET_FILE", default=""),
)

# Shared secret SiloBooks sends with audiobook progress. The endpoint
# answers 404 while it is empty.
SILOTRACK_BOOK_SECRET = config(
    "SILOTRACK_BOOK_SECRET",
    default=secret("SILOTRACK_BOOK_SECRET_FILE", default=""),
)

SPECTACULAR_ENABLE_SERVE = config(
    "SPECTACULAR_ENABLE_SERVE",
    default=DEBUG,
    cast=bool,
)

SPECTACULAR_LOCAL_SERVER = {
    "url": "http://localhost:8000/",
    "description": "Local development server",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "SiloTrack API",
    "DESCRIPTION": "OpenAPI schema for SiloTrack's API (based on Yamtrack)",
    "VERSION": "0.1.2",
    "LICENSE": {
        "name": "GNU AFFERO GENERAL PUBLIC LICENSE v3.0",
        "url": "https://github.com/FuzzyGrim/Yamtrack/blob/dev/LICENSE",
    },
    "SERVERS": [{"url": BASE_URL}] if BASE_URL else [SPECTACULAR_LOCAL_SERVER],
    "SCHEMA_PATH_PREFIX": "/api/v1",
    "SERVE_INCLUDE_SCHEMA": False,
    "SORT_OPERATIONS": True,
    "COMPONENT_SPLIT_REQUEST": True,
    "PARSER_WHITELIST": [
        "rest_framework.parsers.JSONParser",
    ],
    "ENUM_ADD_EXPLICIT_BLANK_NULL_CHOICE": False,
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "api.schemas.polymorphic_any_of_hook",
    ],
    "ENUM_NAME_OVERRIDES": {
        "MediaStatusEnum": "api.helpers.MEDIA_STATUS_CHOICES",
        "SourceEnum": "api.helpers.SOURCES_VALID_LIST",
        "SourceCompleteEnum": "api.helpers.SOURCES_COMPLETE_VALID_LIST",
        "MediaTypeEnum": "api.helpers.MEDIA_TYPE_VALID_LIST",
        "MediaTypeCompleteEnum": "api.helpers.MEDIA_TYPE_COMPLETE_VALID_LIST",
    },
}

TZ = zoneinfo.ZoneInfo(TIME_ZONE)

IMG_NONE = "https://www.themoviedb.org/assets/2/v4/glyphicons/basic/glyphicons-basic-38-picture-grey-c2ebdbb057f2a7614185931650f8cee23fa137b93812ccb132b9df511df1cfac.svg"

REQUEST_TIMEOUT = 120  # seconds
PER_PAGE = 24

TMDB_API = config(
    "TMDB_API",
    default=secret(
        "TMDB_API_FILE",
        "61572be02f0a068658828f6396aacf60",
    ),
)
TMDB_NSFW = config("TMDB_NSFW", default=False, cast=bool)
# Trakt's related titles (integrations.trakt): the app's Client ID, no user login
TRAKT_CLIENT_ID = config("TRAKT_CLIENT_ID", default="")
TMDB_LANG = config("TMDB_LANG", default="en")

TVDB_API = config(
    "TVDB_API",
    default=secret(
        "TVDB_API_FILE",
        "91b5c503-23f1-4181-be23-64ad8b8e8bc1",
    ),
)

MAL_API = config(
    "MAL_API",
    default=secret(
        "MAL_API_FILE",
        "25b5581dafd15b3e7d583bb79e9a1691",
    ),
)
MAL_NSFW = config("MAL_NSFW", default=False, cast=bool)

MU_NSFW = config("MU_NSFW", default=False, cast=bool)

ANILIST_NSFW = config("ANILIST_NSFW", default=False, cast=bool)

IGDB_ID = config(
    "IGDB_ID",
    default=secret(
        "IGDB_ID_FILE",
        "8wqmm7x1n2xxtnz94lb8mthadhtgrt",
    ),
)
IGDB_SECRET = config(
    "IGDB_SECRET",
    default=secret(
        "IGDB_SECRET_FILE",
        "ovbq0hwscv58hu46yxn50hovt4j8kj",
    ),
)
IGDB_NSFW = config("IGDB_NSFW", default=False, cast=bool)

# BoardGameGeek API Token - Register at https://boardgamegeek.com/using_the_xml_api
BGG_API_TOKEN = config(
    "BGG_API_TOKEN",
    default=secret(
        "BGG_API_TOKEN_FILE",
        "92f43ab1-d1d5-4e18-8b82-d1f56dc12927",
    ),
)

STEAM_API_KEY = config(
    "STEAM_API_KEY",
    default=secret(
        "STEAM_API_KEY_FILE",
        "",
    ),  # Generate default key https://steamcommunity.com/dev/apikey
)

HARDCOVER_API = config(
    "HARDCOVER_API",
    default=secret(
        "HARDCOVER_API_FILE",
        "Bearer "
        "eyJhbGciOiJIUzI1NiJ9."
        "eyJpc3MiOiJIYXJkY292ZXIiLCJ2ZXJzaW9uIjoiOCIsImp0aSI6IjMzNDhiNGE1"
        "LWIzYTUtNDAxMy1hODU3LWQ4NGI1OTdmYmI3ZCIsImFwcGxpY2F0aW9uSWQi"
        "OjIsInN1YiI6IjM0OTUxIiwiYXVkIjoiMSIsImlkIjoiMzQ5NTEiLCJsb2dnZWRJ"
        "biI6dHJ1ZSwiaWF0IjoxNzc4ODQzMTE1LCJleHAiOjE4MTAzNzkxMTUsImh0dHBz"
        "Oi8vaGFzdXJhLmlvL2p3dC9jbGFpbXMiOnsieC1oYXN1cmEtYWxsb3dlZC1yb2xl"
        "cyI6WyJ1c2VyIl0sIngtaGFzdXJhLWRlZmF1bHQtcm9sZSI6InVzZXIiLCJ4"
        "LWhhc3VyYS1yb2xlIjoidXNlciIsIlgtaGFzdXJhLXVzZXItaWQiOiIzNDk1MSJ9"
        "LCJ1c2VyIjp7ImlkIjozNDk1MX19."
        "j4MVAEi_-w2N7DuiMgAxkfVc6RuKd88AHrOyzF5xLyU",
    ),
)
HARDCOVER_API = HARDCOVER_API.strip()
# Hardcover's settings page shows the bare key; accept it with or without "Bearer ".
if HARDCOVER_API.lower().startswith("bearer "):
    HARDCOVER_API = HARDCOVER_API[len("bearer ") :].strip()
if not HARDCOVER_API:
    msg = "HARDCOVER_API is empty."
    raise ImproperlyConfigured(msg)
HARDCOVER_API = f"Bearer {HARDCOVER_API}"
# Requests per UTC day on the Hardcover key; stops just short of the free plan's
# 5,000 so Hardcover never has to block us (0 turns the cap off).
HARDCOVER_DAILY_CAP = config("HARDCOVER_DAILY_CAP", default=4900, cast=int)

COMICVINE_API = config(
    "COMICVINE_API",
    default=secret(
        "COMICVINE_API_FILE",
        "cdab0706269e4bca03a096fbc39920dadf7e4992",
    ),
)

TRAKT_API = config(
    "TRAKT_API",
    default=secret(
        "TRAKT_API_FILE",
        "b4d9702b11cfaddf5e863001f68ce9d4394b678926e8a3f64d47bf69a55dd0fe",
    ),
)

TRAKT_API_SECRET = config(
    "TRAKT_API_SECRET",
    default=secret(
        "TRAKT_API_SECRET_FILE",
        "",
    ),
)

ANILIST_ID = config(
    "ANILIST_ID",
    default=secret(
        "ANILIST_ID_FILE",
        "",
    ),
)

ANILIST_SECRET = config(
    "ANILIST_SECRET",
    default=secret(
        "ANILIST_SECRET_FILE",
        "",
    ),
)

SIMKL_ID = config(
    "SIMKL_ID",
    default=secret(
        "SIMKL_ID_FILE",
        "a973e57e85d94068315d5ac29669d85da8abc0fb7aff1d22e00e04bdf1882578",
    ),
)
SIMKL_SECRET = config(
    "SIMKL_SECRET",
    default=secret(
        "SIMKL_SECRET_FILE",
        "1b548a88ac7884a757cc58a552842913a9337f3cab3a4905836c6dc305dda316",
    ),
)


TESTING = False

HEALTHCHECK_CELERY_PING_TIMEOUT = config(
    "HEALTHCHECK_CELERY_PING_TIMEOUT",
    default=1,
    cast=int,
)

# Third party settings

DEBUG_TOOLBAR_CONFIG = {
    "SKIP_TEMPLATE_PREFIXES": (
        "django/forms/widgets/",
        "admin/widgets/",
    ),
    "ROOT_TAG_EXTRA_ATTRS": "hx-preserve",
}

SELECT2_CACHE_BACKEND = "default"
SELECT2_JS = [
    "js/libraries/jquery-3.7.1.min.js",
    "js/libraries/select2-4.1.0.min.js",
]
SELECT2_I18N_PATH = "js/i18n"
SELECT2_CSS = [
    "css/libraries/select2-4.1.0.min.css",
]
SELECT2_THEME = "tailwindcss-4"

# Celery settings

CELERY_BROKER_URL = config("CELERY_REDIS_URL", default=REDIS_URL)
CELERY_TIMEZONE = TIME_ZONE

if REDIS_PREFIX:
    CELERY_BROKER_TRANSPORT_OPTIONS = {
        "global_keyprefix": f"{REDIS_PREFIX}",
        "queue_prefix": f"{REDIS_PREFIX}",
    }

CELERY_WORKER_HIJACK_ROOT_LOGGER = False
# Background jobs that run at once; each one is its own process (~150-250 MB)
CELERY_WORKER_CONCURRENCY = config("CELERY_WORKER_CONCURRENCY", default=1, cast=int)
# A fresh process for every job: the heavy jobs (DuckDB catalog, MovieLens, tags) give
# memory back only when their process ends, and a crash stays inside one job.
CELERY_WORKER_MAX_TASKS_PER_CHILD = config(
    "CELERY_WORKER_MAX_TASKS_PER_CHILD",
    default=1,
    cast=int,
)
CELERY_BEAT_SYNC_EVERY = 1

CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_SOFT_TIME_LIMIT = config(
    "CELERY_TASK_SOFT_TIME_LIMIT",
    default=60 * 60 * 5,
    cast=int,
)
CELERY_TASK_TIME_LIMIT = 60 * 60 * 6  # 6 hours

CELERY_RESULT_EXTENDED = True
CELERY_RESULT_BACKEND = "django-db"
CELERY_CACHE_BACKEND = "default"
CELERY_RESULT_EXPIRES = 60 * 60 * 24 * 7  # 7 days
# Tasks that keep no result still record failures (for Systemhelbred)
CELERY_TASK_STORE_ERRORS_EVEN_IF_IGNORED = True
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"

# https://docs.celeryq.dev/en/stable/userguide/configuration.html#task-serializer
CELERY_TASK_SERIALIZER = "json"
# https://docs.celeryq.dev/en/stable/userguide/configuration.html#std-setting-accept_content
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_RESULT_SERIALIZER = "json"


DAILY_DIGEST_HOUR = config(
    "DAILY_DIGEST_HOUR",
    default=8,
    cast=int,
)
USER_MESSAGE_RETENTION_DAYS = config(
    "USER_MESSAGE_RETENTION_DAYS",
    default=30,
    cast=int,
)
CELERY_BEAT_SCHEDULE = {
    "fetch_local_embed": {
        "task": "AI: fetch the local search model",
        "schedule": crontab(
            hour=2, minute=41
        ),  # once; after that it finds the files there
    },
    "silo_plot_neighbours": {
        "task": "Silo: plot neighbours",
        "schedule": crontab(
            hour=3, minute=17
        ),  # nightly: new titles become neighbours of old ones
    },
    "danish_plots": {
        "task": "AI: Danish plot texts",
        "schedule": crontab(
            minute=27
        ),  # hourly, a few dozen titles; the next catalog build shows them
    },
    "silo_cowatch_map": {
        "task": "Silo: co-watch map",
        # Every 6 hours: what Trakt read since places titles anew; then the catalog is rebuilt
        "schedule": crontab(hour="3,9,15,21", minute=5),
    },
    "opdag_refresh": {
        "task": "Opdag: refresh snapshots",
        "schedule": crontab(
            minute=3
        ),  # every hour (app.opdag_snapshot.REFRESH_HOURS); the Silo rows follow
    },
    "silo_sync_recent": {
        "task": "Silo: sync recent history",
        "schedule": 60 * 15,  # every 15 minutes
    },
    "silo_sync_requested": {
        "task": "Silo: sync requested users",
        "schedule": 60,  # the bridge asks about users every minute
    },
    "push_silo_notifications": {
        "task": "Push: Silo notifications",
        "schedule": 60 * 10,  # every 10 minutes
    },
    "silo_collections_all": {
        "task": "Silo: SiloTrack rows and lists",
        # Daily: the shown lists and SmartLists both ways; users whose lists did not
        # change are skipped without a Silo call (silo_collections.lists_need_sync)
        "schedule": crontab(hour=15, minute=47),
    },
    "silo_collections_for_you": {
        "task": "Silo: Til dig rows",
        # Every hour right after Opdag's snapshots (app.tasks.refresh_opdag); this
        # run, later in the hour, only does those whose rows failed or were missed
        "schedule": crontab(minute=35),
    },
    "movielens_build": {
        "task": "MovieLens: fetch and build",
        # Looks each night; fetches and builds only when there is no file for this version.
        # Scheduled away from the nightly backup and full catalog read to avoid load spikes.
        "schedule": crontab(hour=5, minute=11),
    },
    "books_home_rows": {
        "task": "Books: home rows",
        "schedule": crontab(minute=44),  # hourly: "Lyt eller læs" from SiloBooks
    },
    "books_adaptations": {
        "task": "Books: adaptations",
        "schedule": crontab(
            hour=4, minute=23
        ),  # nightly: films and series based on the book app's books
    },
    "trakt_related": {
        "task": "Silo: Trakt related titles",
        "schedule": crontab(minute=17),  # hourly, a slice of the catalog each time
    },
    "taste_model_evaluate": {
        "task": "Taste model: evaluation",
        # Every 6 hours, an hour after the co-watch map's rebuild: how well it works, and the blend tuned
        "schedule": crontab(hour="4,10,16,22", minute=53),
    },
    "silo_collections_lists_all": {
        "task": "Silo: shown lists",
        "schedule": 6 * 60 * 60,  # every 6 hours: changes made to shown lists in Silo
    },
    "silo_requests_follow_up": {
        "task": "Silo: requests follow-through",
        "schedule": 60 * 60,  # every hour: filled requests go to Planlagt
    },
    "silo_catalog_news": {
        "task": "Silo: catalog news",
        "schedule": 60 * 60,  # every hour: the newest titles in Silo
    },
    "silo_catalog_catch_up": {
        "task": "Silo: catalog catch-up",
        "schedule": 10 * 60,  # while many titles wait to be filled in from TMDB
    },
    "silo_plot_vectors": {
        "task": "Silo: plot vectors",
        "schedule": crontab(
            minute=27
        ),  # after the hourly TMDB run; seconds once caught up
    },
    "silo_tag_check": {
        "task": "Silo: tag check",
        "schedule": crontab(
            minute=47
        ),  # up to CHECKS_PER_RUN close calls an hour, within the day's ceiling
    },
    "silo_tag_check_sprint": {
        "task": "Silo: tag check sprint",
        "schedule": crontab(
            minute="*/10"
        ),  # one day at full speed (tags.SPRINT_DAY), then nothing
    },
    "silo_tag_picks": {
        "task": "Silo: tag picks",
        "schedule": crontab(
            minute="*/10"
        ),  # until every untagged title is through (then a no-op for a week)
    },
    "silo_catalog_full": {
        "task": "Silo: catalog full",
        # Weekly (Sunday 05:11): full catalog pass to detect titles removed from Silo
        "schedule": crontab(day_of_week=0, hour=5, minute=11),
    },
    "silo_new_seasons": {
        "task": "Silo: new seasons",
        # Daily 17:23 Copenhagen time, before the evening's watching
        "schedule": crontab(hour=17, minute=23),
    },
    "silo_retry_unmatched_all": {
        "task": "Silo: retry unmatched titles for everyone",
        "schedule": crontab(
            hour="*/6", minute=19
        ),  # titles that failed once usually match later
    },
    "silo_check_keys": {
        "task": "Silo: check keys",
        "schedule": 60 * 60 * 24,  # daily
    },
    "mail_weekly_digest": {
        "task": "Mail: weekly digest",
        # Mondays 9:07, Copenhagen time
        "schedule": crontab(day_of_week=1, hour=9, minute=7),
    },
    "silo_forget_onboarding_passwords": {
        "task": "Silo: forget welcome-link passwords",
        "schedule": 60 * 60,  # every hour
    },
    "reload_calendar": {
        "task": "Reload calendar",
        "schedule": 60 * 60 * 24,  # every 24 hours
    },
    "send_release_notifications": {
        "task": "Send release notifications",
        "schedule": 60 * 10,  # every 10 minutes
    },
    "send_daily_digest": {
        "task": "Send daily digest",
        "schedule": crontab(hour=DAILY_DIGEST_HOUR, minute=0),
    },
    "cleanup_user_messages": {
        "task": "Cleanup user messages",
        "schedule": 60 * 60 * 24,  # every 24 hours
    },
}

IS_PROD = not any(cmd in sys.argv for cmd in ("runserver", "test"))
if (
    IS_PROD
    and not DEBUG
    and SECRET_KEY == _DEFAULT_SECRET_KEY
    and not any(
        cmd in sys.argv
        for cmd in (
            "collectstatic",
            "makemigrations",
            "migrate",
            "compilemessages",
            "check",
            "showmigrations",
            "generate_openapi",
        )
    )
):
    raise ImproperlyConfigured("SECRET environment variable must be set in production.")

if IS_PROD:
    ALLAUTH_TRUSTED_CLIENT_IP_HEADER = "X-Real-IP"

SECURE_COOKIES = config(
    "SECURE_COOKIES",
    default=bool(
        IS_PROD
        and not DEBUG
        and any(o.startswith("https://") for o in CSRF_TRUSTED_ORIGINS)
    ),
    cast=bool,
)
if SECURE_COOKIES:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = config("SECURE_HSTS_SECONDS", default=31536000, cast=int)

PUSH_ALLOW_PRIVATE = config("PUSH_ALLOW_PRIVATE", default=False, cast=bool)
APPRISE_ALLOW_PRIVATE = config("APPRISE_ALLOW_PRIVATE", default=False, cast=bool)
if CSRF_TRUSTED_ORIGINS:
    # Check if all origins start with http:// or https://
    all_http = all(
        origin.startswith("http://") for origin in CSRF_TRUSTED_ORIGINS if origin
    )
    all_https = all(
        origin.startswith("https://") for origin in CSRF_TRUSTED_ORIGINS if origin
    )

    if all_http:
        ACCOUNT_DEFAULT_HTTP_PROTOCOL = "http"
    elif all_https:
        ACCOUNT_DEFAULT_HTTP_PROTOCOL = "https"
    else:
        # Mixed protocols or invalid formats, use config value
        ACCOUNT_DEFAULT_HTTP_PROTOCOL = config(
            "ACCOUNT_DEFAULT_HTTP_PROTOCOL",
            default="https",
        )
else:
    # Empty CSRF_TRUSTED_ORIGINS, default to http
    ACCOUNT_DEFAULT_HTTP_PROTOCOL = "http"

ACCOUNT_LOGOUT_REDIRECT_URL = config(
    "ACCOUNT_LOGOUT_REDIRECT_URL",
    default="/accounts/login/?loggedout=1",
)
ACCOUNT_SESSION_REMEMBER = True
ACCOUNT_USER_MODEL_EMAIL_FIELD = None
ACCOUNT_FORMS = {
    "login": "users.forms.CustomLoginForm",
    "signup": "users.forms.CustomSignupForm",
}

if BASE_URL:
    # Join base only if relative URL
    if not urlparse(ACCOUNT_LOGOUT_REDIRECT_URL).netloc:
        ACCOUNT_LOGOUT_REDIRECT_URL = urljoin(BASE_URL, ACCOUNT_LOGOUT_REDIRECT_URL)
    SESSION_COOKIE_PATH = BASE_URL + "/"

SOCIALACCOUNT_LOGIN_ON_GET = True

SOCIAL_PROVIDERS = config("SOCIAL_PROVIDERS", default="", cast=Csv())
INSTALLED_APPS += SOCIAL_PROVIDERS

SOCIALACCOUNT_PROVIDERS = config(
    "SOCIALACCOUNT_PROVIDERS",
    default=secret(
        "SOCIALACCOUNT_PROVIDERS_FILE",
        default="{}",
    ),
    cast=json.loads,
)

SOCIALACCOUNT_ONLY = config("SOCIALACCOUNT_ONLY", default=False, cast=bool)
if SOCIALACCOUNT_ONLY:
    ACCOUNT_EMAIL_VERIFICATION = "none"

REGISTRATION = config("REGISTRATION", default=True, cast=bool)
if not REGISTRATION:
    ACCOUNT_ADAPTER = "users.account_adapter.NoNewUsersAccountAdapter"

REDIRECT_LOGIN_TO_SSO = config("REDIRECT_LOGIN_TO_SSO", default=False, cast=bool)

SESSION_COOKIE_AGE = config("SESSION_COOKIE_AGE", default=60 * 60 * 24 * 14, cast=int)
