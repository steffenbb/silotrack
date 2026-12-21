"""Template tags linking TrackHyggeren titles to Silo."""

import logging

from django import template
from django.conf import settings

from app.models import MediaTypes, Sources
from integrations import silo, silo_catalog, silo_lists

logger = logging.getLogger(__name__)
register = template.Library()


def _field(media, name):
    """Read a field of a model instance or of the metadata dict a page uses."""
    if isinstance(media, dict):
        return media.get(name)
    return getattr(media, name, None)


@register.simple_tag(takes_context=True)
def silo_item_url(context, media):
    """Return the Silo page of a movie or series (a season opens its series)."""
    request = context.get("request")
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and user.silo_profile_id):
        return ""
    if _field(media, "source") != Sources.TMDB.value:
        return ""
    kind = _field(media, "media_type")
    media_id = _field(media, "media_id")
    media_type = (
        MediaTypes.MOVIE.value
        if kind == MediaTypes.MOVIE.value
        else MediaTypes.TV.value
        if kind in (MediaTypes.TV.value, MediaTypes.SEASON.value)
        else None
    )
    if media_type is None:
        return ""
    indexed = silo_catalog.find(user, media_type, media_id)
    if indexed is not None:
        return indexed.silo_url
    client = silo.client_for(user)
    if client is None:
        return ""
    try:
        content_id = silo_lists.content_id_for(client, media_type, media_id)
    except silo.SiloError as error:
        logger.info("Could not look up %s in Silo: %s", media_id, error)
        return ""
    return f"{settings.SILO_URL}/item/{content_id}" if content_id else ""


@register.simple_tag(takes_context=True)
def silo_poster(context, item):
    """What a poster offers in Silo: {"title": Title} to play, {"request": True}
    when the user's Silo lacks it, or None (not a film or series, not
    connected, or the user's Silo titles are not read yet).

    Only reads the in-memory index, so it costs nothing per poster.
    """
    request = context.get("request")
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and user.silo_profile_id):
        return None
    if _field(item, "source") != Sources.TMDB.value:
        return None
    kind = _field(item, "media_type")
    if kind not in (MediaTypes.MOVIE.value, MediaTypes.TV.value):
        return None
    if not silo_catalog.has_index(user):
        return None
    found = silo_catalog.find(user, kind, _field(item, "media_id"))
    if found is not None:
        return {"title": found}
    return {"request": True, "media_type": kind, "tmdb_id": _field(item, "media_id")}
