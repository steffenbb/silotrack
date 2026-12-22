"""Books on title pages and posters: the book a film or series is based on."""

from django import template
from django.core.cache import cache

register = template.Library()

SHOWN = 0.8  # SiloBooks shows rows at or above this, so do we
MAP_KEY = "books:adapted-map"
MAP_TTL = 60 * 10


def _get(obj, key):
    """A field of a model or of a metadata dict (title pages pass dicts)."""
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _kind(media_type):
    return {"movie": "movie", "tv": "tv", "season": "tv"}.get(media_type)


def adapted_map():
    """{(kind, tmdb id): (book title, book url, formats)} of every sure adaptation."""
    found = cache.get(MAP_KEY)
    if found is None:
        from app.models import Adaptation

        found = {}
        for kind, tmdb_id, title, url, formats in (
            Adaptation.objects.filter(confidence__gte=SHOWN)
            .order_by("confidence")
            .values_list("kind", "tmdb_id", "book_title", "book_url", "book_formats")
        ):
            found[(kind, tmdb_id)] = (title, url, formats)
        cache.set(MAP_KEY, found, MAP_TTL)
    return found


@register.simple_tag
def book_first(item):
    """{title, url, audio} of the book a planned title is based on, or None."""
    kind = _kind(_get(item, "media_type"))
    if kind is None or _get(item, "source") != "tmdb":
        return None
    found = adapted_map().get((kind, str(_get(item, "media_id"))))
    if not found:
        return None
    title, url, formats = found
    return {
        "title": title,
        "url": url,
        "audio": "audio" in formats,
        "ebook": "ebook" in formats,
    }


@register.inclusion_tag("app/components/book_behind.html", takes_context=True)
def books_behind(context, media):  # noqa: ARG001
    """The "Bogen bag" box on a title page."""
    from integrations import adaptations

    kind = _kind(_get(media, "media_type"))
    books = []
    if kind and _get(media, "source") == "tmdb":
        for row in adaptations.for_title(kind, _get(media, "media_id"), SHOWN):
            if any(b["url"] == row.book_url for b in books):
                continue
            formats = set(filter(None, row.book_formats.split(",")))
            books.append(
                {
                    "title": row.book_title,
                    "author": row.book_author,
                    "url": row.book_url,
                    "audio": "audio" in formats,
                    "ebook": "ebook" in formats,
                },
            )
    return {"books": books}
