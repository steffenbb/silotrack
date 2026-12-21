# https://docs.djangoproject.com/en/stable/ref/templates/api/#writing-your-own-context-processors

from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings

from app.models import MediaTypes, Sources, Status, UserMessage


def _catalog_version():
    """Changes when the translations do, so the browser can keep the
    JavaScript catalog for a long time and still get a new one on deploy."""
    files = Path(settings.BASE_DIR, "locale").glob("*/LC_MESSAGES/*.mo")
    return str(int(max((f.stat().st_mtime for f in files), default=0)))


JS_CATALOG_VERSION = _catalog_version()


def export_vars(request):  # noqa: ARG001
    """Export variables to templates."""
    return {
        "REGISTRATION": settings.REGISTRATION,
        "REDIRECT_LOGIN_TO_SSO": settings.REDIRECT_LOGIN_TO_SSO,
        "IMG_NONE": settings.IMG_NONE,
        "TRACK_TIME": settings.TRACK_TIME,
        "APP_NAME": settings.APP_NAME,
        "SERVER_NAME": settings.SERVER_NAME,
        "SILO_URL": settings.SILO_URL,
        "SILO_HOST": urlparse(settings.SILO_URL).netloc,
        "SITE_HOST": urlparse(settings.SITE_URL).netloc,
        "SILO_SIGNUP": settings.SILO_SIGNUP,
        "JS_CATALOG_VERSION": JS_CATALOG_VERSION,
        "ADMIN_ENABLED": settings.ADMIN_ENABLED,
    }


def media_enums(request):  # noqa: ARG001
    """Export media enums to templates."""
    return {
        "MediaTypes": MediaTypes,
        "Sources": Sources,
        "Status": Status,
    }


def persistent_messages(request):
    """Return persistent user notifications that have not been shown yet."""
    if not request.user.is_authenticated:
        return {"persistent_messages": []}

    return {
        "persistent_messages": list(
            UserMessage.objects.filter(
                user=request.user,
                shown_at__isnull=True,
            ),
        ),
    }
