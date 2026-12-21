"""Titles the user never wants suggested again.

A mark made here is also set in Silo (its recommendations then leave the
title out too), and marks made in Silo are read in once a day. Every
suggestion in TrackHyggeren (Home rows, Opdag, More like this) skips them.
"""

import logging

from django.db import IntegrityError

from app.models import NotInterested

logger = logging.getLogger(__name__)

SILO_TYPES = {"movie": "movie", "series": "tv"}


def keys(user):
    """The user's marks as a set of (media_type, tmdb_id); kept on the user."""
    found = getattr(user, "_not_interested_keys", None)
    if found is None:
        found = set(
            NotInterested.objects.filter(user=user).values_list("media_type", "tmdb_id"),
        )
        user._not_interested_keys = found  # noqa: SLF001
    return found


def _silo_content_id(user, media_type, tmdb_id):
    from integrations import silo, silo_catalog, silo_lists  # noqa: PLC0415

    title = silo_catalog.find(user, media_type, tmdb_id)
    if title:
        return title.content_id
    client = silo.client_for(user)
    if client is None:
        return None
    try:
        return silo_lists.content_id_for(client, media_type, tmdb_id)
    except silo.SiloError:
        return None


def push_to_silo(user, media_type, tmdb_id, *, marked):
    """Set or clear Silo's mark; quietly does nothing without Silo."""
    from integrations import silo  # noqa: PLC0415

    client = silo.client_for(user)
    if client is None:
        return False
    content_id = _silo_content_id(user, media_type, tmdb_id)
    if not content_id:
        return False
    try:
        if marked:
            client.put(f"/not-interested/{content_id}")
        else:
            client.delete(f"/not-interested/{content_id}")
    except silo.SiloError as error:
        logger.info("Silo not-interested for %s: %s", content_id, error)
        return False
    return True


def mark(user, media_type, tmdb_id, title="", image=""):
    """Never suggest the title again, here and in Silo."""
    if media_type not in ("movie", "tv"):
        return
    try:
        NotInterested.objects.create(
            user=user,
            media_type=media_type,
            tmdb_id=str(tmdb_id),
            title=title[:500],
            image=image or "",
        )
    except IntegrityError:
        return
    keys(user).add((media_type, str(tmdb_id)))
    from app import taste_model, tasks  # noqa: PLC0415

    taste_model.forget_taste(user)

    tasks.not_interested_to_silo.delay(user.id, media_type, str(tmdb_id), True)


def unmark(user, media_type, tmdb_id):
    """Allow the title in suggestions again, here and in Silo."""
    deleted, _ = NotInterested.objects.filter(
        user=user,
        media_type=media_type,
        tmdb_id=str(tmdb_id),
    ).delete()
    keys(user).discard((media_type, str(tmdb_id)))
    if deleted:
        from app import taste_model, tasks  # noqa: PLC0415

        taste_model.forget_taste(user)
        tasks.not_interested_to_silo.delay(user.id, media_type, str(tmdb_id), False)


def pull_from_silo(user):
    """Add the marks made in Silo; return how many were new."""
    from integrations import silo  # noqa: PLC0415

    client = silo.client_for(user)
    if client is None:
        return 0
    added = 0
    try:
        for card in client.paginate("/not-interested"):
            media_type = SILO_TYPES.get(card.get("type"))
            if not media_type or not card.get("tmdb_id"):
                continue
            _obj, created = NotInterested.objects.get_or_create(
                user=user,
                media_type=media_type,
                tmdb_id=str(card["tmdb_id"]),
                defaults={"title": (card.get("title") or "")[:500]},
            )
            added += int(created)
    except silo.SiloError as error:
        logger.info("Silo not-interested list for user %s: %s", user.id, error)
    return added
