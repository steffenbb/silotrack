"""What SiloBooks reads from SiloTrack: friends, recommendations, ratings,
finished books, adaptations and people.

The writing side (progress, plans, Silo key) is integrations.book_bridge; both
use the same bearer secret. Readers are named by their Silo login (`user=` in
queries, `silo_username` in bodies) and books by SiloBooks's own ids, which
BookLink remembers from every book SiloBooks posts. Times are epoch ms.
"""

import json
import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from app.models import (
    Adaptation,
    Book,
    BookAuthor,
    BookLink,
    BookReader,
    FollowedPerson,
    MediaTypes,
    Status,
)
from friends import services as friend_services
from friends.models import Recommendation
from integrations import book_bridge

logger = logging.getLogger(__name__)

RATINGS_MAX_IDS = 50
PAGE_MAX = 1000
PAGE_DEFAULT = 500
FINISHED_TTL = 60 * 60
READER_TOUCH = 60 * 10  # write last_seen at most this often


def ms(when):
    """Epoch milliseconds for a datetime, or None."""
    return int(when.timestamp() * 1000) if when else None


def from_ms(value):
    """A datetime for epoch milliseconds (0 when missing or bad)."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return datetime.fromtimestamp(0, tz=UTC)


def absolute(path):
    """A full SiloTrack URL for a path."""
    return settings.SITE_URL.rstrip("/") + path


def seen_reader(user):
    """Remember that the book app knows this user (has_book_app)."""
    key = f"bookreader:seen:{user.id}"
    if cache.get(key):
        return
    BookReader.objects.update_or_create(
        user=user, defaults={"last_seen": timezone.now()}
    )
    cache.set(key, 1, READER_TOUCH)


def remember_book(book, item):
    """Keep SiloBooks's id for the item, so answers can use it."""
    book_id = str(book.get("id") or "").strip()[:200]
    if not book_id:
        return
    isbn = "".join(ch for ch in str(book.get("isbn") or "") if ch.isalnum())[:20]
    BookLink.objects.update_or_create(
        book_id=book_id,
        defaults={
            "item": item,
            "title": str(book.get("title") or "")[:500],
            "author": str(book.get("author") or "")[:500],
            "isbn": isbn,
        },
    )


def parse_rating(value):
    """A score 0–10 with one decimal, or None for no change."""
    if value is None or value == "":
        return None
    try:
        score = Decimal(str(value)).quantize(Decimal("0.1"))
    except (InvalidOperation, ValueError):
        return None
    if score < 0 or score > 10:
        return None
    return score


def _guarded(view):
    """Bearer secret, then the reader from `user=`; 401 or an empty answer."""

    def wrapped(request, *args, **kwargs):
        if not book_bridge._authorized(request):
            return HttpResponse(status=401)
        return view(request, *args, **kwargs)

    wrapped.__name__ = view.__name__
    wrapped.__doc__ = view.__doc__
    return login_not_required(csrf_exempt(wrapped))


def _reader(request):
    user = book_bridge.find_user(request.GET.get("user"))
    if user is not None:
        seen_reader(user)
    return user


def _body(request):
    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def _avatar(user):
    image = getattr(user, "avatar", None) or getattr(user, "silo_avatar", None)
    if not image:
        return None
    return getattr(image, "url", None) or str(image)


def _links_for(item_ids):
    """Item id → SiloBooks book id (the newest link wins)."""
    found = {}
    for item_id, book_id in (
        BookLink.objects.filter(item_id__in=item_ids)
        .order_by("updated_at")
        .values_list("item_id", "book_id")
    ):
        found[item_id] = book_id
    return found


def _book_info(item, link=None):
    """Author and ISBN for a book item: from the link, else the catalogue entry."""
    if link is not None and (link.author or link.isbn):
        return link.author or None, link.isbn or None
    if item.source == "hardcover":
        try:
            from app.providers import services

            details = services.get_media_metadata(
                MediaTypes.BOOK.value,
                item.media_id,
                item.source,
            ).get("details", {})
        except Exception:  # noqa: BLE001 - an answer without author is still useful
            return None, None
        author = details.get("author")
        if isinstance(author, list):
            author = ", ".join(str(a) for a in author if a)
        isbn = details.get("isbn")
        if isinstance(isbn, list):
            isbn = next(
                (i for i in isbn if len(str(i)) == 13), isbn[0] if isbn else None
            )
        return author or None, (str(isbn) if isbn else None)
    return None, None


# 1. Friends -----------------------------------------------------------------


@_guarded
@require_GET
def friends(request):
    """The reader's accepted friends, for the Recommend picker."""
    user = _reader(request)
    if user is None:
        return JsonResponse({"friends": []})
    people = list(friend_services.friends_of(user))
    readers = set(
        BookReader.objects.filter(user__in=people).values_list("user_id", flat=True),
    )
    return JsonResponse(
        {
            "friends": [
                {
                    "id": friend.id,
                    "name": friend_services.display_name(friend),
                    "avatar": _avatar(friend),
                    "has_book_app": friend.id in readers,
                }
                for friend in people
            ],
        },
    )


# 2. Recommend ---------------------------------------------------------------


@_guarded
@require_POST
def recommend(request):
    """Recommend a book to a friend; the same item progress would make."""
    body = _body(request)
    if body is None:
        return HttpResponse("Invalid JSON", status=400)
    book = body.get("book")
    if not isinstance(book, dict) or not str(book.get("title") or "").strip():
        return HttpResponse("book.title is required", status=400)
    user = book_bridge.find_user(body.get("silo_username"))
    if user is None:
        return JsonResponse({"ok": False, "reason": "unknown user"}, status=404)
    seen_reader(user)
    try:
        friend_id = int(body.get("to_user_id"))
    except (TypeError, ValueError):
        return HttpResponse("to_user_id is required", status=400)
    friend = get_user_model().objects.filter(id=friend_id, is_active=True).first()
    if friend is None or not friend_services.are_friends(user, friend):
        return JsonResponse({"ok": False, "reason": "not friends"}, status=403)
    try:
        match = book_bridge.match_book(book)
    except Exception:
        logger.exception("Book lookup failed for %r", book.get("title"))
        return HttpResponse("Book lookup failed, retry later", status=503)
    item = book_bridge.book_item(match)
    remember_book(book, item)

    note = str(body.get("note") or "").strip()[:200]
    recommendation, created = Recommendation.objects.get_or_create(
        from_user=user,
        to_user=friend,
        item=item,
        defaults={"note": note},
    )
    if not created:
        if recommendation.dismissed_at is None:
            return JsonResponse(
                {"ok": False, "reason": "already recommended"}, status=409
            )
        recommendation.note = note or recommendation.note
        recommendation.created_at = timezone.now()
        recommendation.dismissed_at = None
        recommendation.save(update_fields=["note", "created_at", "dismissed_at"])
    _notify(user, friend, item, note)
    return JsonResponse({"ok": True, "id": recommendation.id})


def _notify(user, friend, item, note):
    from users import push

    name = friend_services.display_name(user)
    with translation.override(getattr(friend, "ui_language", None) or "da"):
        push.notify(
            friend,
            "friends",
            _("%(name)s anbefaler %(title)s") % {"name": name, "title": item.title},
            note or _("Se den på din startside i SiloTrack."),
            reverse("home"),
        )


# 3–4. Recommendations to the reader -----------------------------------------


@_guarded
@require_GET
def recommendations(request):
    """Books friends recommended to the reader, not dismissed, newest first."""
    user = _reader(request)
    if user is None:
        return JsonResponse({"items": []})
    found = list(
        Recommendation.objects.filter(
            to_user=user,
            dismissed_at__isnull=True,
            item__media_type=MediaTypes.BOOK.value,
        ).select_related("from_user", "item")[:100],
    )
    links = {
        link.item_id: link
        for link in BookLink.objects.filter(
            item_id__in=[r.item_id for r in found]
        ).order_by("updated_at")
    }
    items = []
    for rec in found:
        link = links.get(rec.item_id)
        author, isbn = _book_info(rec.item, link)
        items.append(
            {
                "id": rec.id,
                "from": {
                    "id": rec.from_user_id,
                    "name": friend_services.display_name(rec.from_user),
                },
                "note": rec.note,
                "created_at": ms(rec.created_at),
                "book": {
                    "id": link.book_id if link else None,
                    "title": rec.item.title,
                    "author": author,
                    "isbn": isbn,
                },
            },
        )
    return JsonResponse({"items": items})


@_guarded
@require_POST
def dismiss_recommendation(request, recommendation_id):
    """Take a recommendation off, from the book app."""
    body = _body(request)
    if body is None:
        return HttpResponse("Invalid JSON", status=400)
    user = book_bridge.find_user(body.get("silo_username"))
    if user is None:
        return JsonResponse({"ok": False, "reason": "unknown user"}, status=404)
    done = Recommendation.objects.filter(id=recommendation_id, to_user=user).update(
        dismissed_at=timezone.now(),
    )
    return JsonResponse({"ok": bool(done)}, status=200 if done else 404)


# 6. Ratings -----------------------------------------------------------------


@_guarded
@require_GET
def ratings(request):
    """The reader's own score and friends' scores for up to 50 books."""
    user = _reader(request)
    ids = [
        i.strip() for i in (request.GET.get("book_ids") or "").split(",") if i.strip()
    ]
    if len(ids) > RATINGS_MAX_IDS:
        return HttpResponse(f"At most {RATINGS_MAX_IDS} book_ids", status=400)
    result = {book_id: {"mine": None, "friends": []} for book_id in ids}
    if user is None or not ids:
        return JsonResponse({"ratings": result})
    by_item = {}
    for book_id, item_id in BookLink.objects.filter(book_id__in=ids).values_list(
        "book_id", "item_id"
    ):
        by_item.setdefault(item_id, []).append(book_id)
    sharing = [
        friend
        for friend in friend_services.friends_of(user)
        if friend.share_with_friends
    ]
    names = {friend.id: friend_services.display_name(friend) for friend in sharing}
    scored = Book.objects.filter(
        item_id__in=by_item,
        user_id__in=[user.id, *names],
        score__isnull=False,
    ).values_list("item_id", "user_id", "score")
    for item_id, user_id, score in scored:
        for book_id in by_item[item_id]:
            entry = result[book_id]
            if user_id == user.id:
                entry["mine"] = float(score)
            else:
                entry["friends"].append({"name": names[user_id], "score": float(score)})
    return JsonResponse({"ratings": result})


# 7. Finished books ----------------------------------------------------------


@_guarded
@require_GET
def finished(request):
    """Every book the reader has as Completed, also from before the book app."""
    user = _reader(request)
    if user is None:
        return JsonResponse({"items": []})
    key = f"bookapi:finished:{user.id}"
    items = cache.get(key)
    if items is None:
        books = list(
            Book.objects.filter(user=user, status=Status.COMPLETED.value)
            .select_related("item")
            .order_by("-end_date"),
        )
        links = {
            link.item_id: link
            for link in BookLink.objects.filter(
                item_id__in=[b.item_id for b in books]
            ).order_by("updated_at")
        }
        items = []
        seen = set()
        for media in books:
            if media.item_id in seen:
                continue
            seen.add(media.item_id)
            link = links.get(media.item_id)
            author, isbn = _book_info(media.item, link)
            items.append(
                {
                    "book_id": link.book_id if link else None,
                    "title": media.item.title,
                    "author": author,
                    "isbn": isbn,
                    "finished_at": ms(media.end_date or media.created_at),
                },
            )
        cache.set(key, items, FINISHED_TTL)
    return JsonResponse({"items": items})


def forget_finished(user):
    """Drop the cached finished list after a change."""
    cache.delete(f"bookapi:finished:{user.id}")


# 8. Adaptations -------------------------------------------------------------


def _page(request):
    try:
        limit = int(request.GET.get("limit") or PAGE_DEFAULT)
    except ValueError:
        limit = PAGE_DEFAULT
    return _after(request.GET.get("since")), max(1, min(PAGE_MAX, limit))


def _after(since):
    """The rows after a cursor: epoch ms, or the "<microseconds>:<id>" we hand out as next_since."""
    from django.db.models import Q

    text = str(since or "")
    if ":" in text:
        micros, _, row_id = text.partition(":")
        try:
            when = datetime.fromtimestamp(int(micros) / 1_000_000, tz=UTC)
            return Q(updated_at__gt=when) | Q(updated_at=when, id__gt=int(row_id))
        except (ValueError, OverflowError, OSError):
            pass
    return Q(updated_at__gt=from_ms(since))


def _cursor(row):
    """Where the next page starts: exact, so rows changed in the same millisecond are not lost."""
    stamp = row.updated_at
    micros = (
        int(stamp.replace(tzinfo=stamp.tzinfo or UTC).timestamp()) * 1_000_000
        + stamp.microsecond
    )
    return f"{micros}:{row.id}"


def title_page(tmdb_id, kind, title):
    """Our title page for a TMDB title."""
    from django.utils.text import slugify

    return absolute(
        reverse("media_details", args=["tmdb", kind, tmdb_id, slugify(title) or "-"]),
    )


@_guarded
@require_GET
def adaptations(request):
    """Films and series based on SiloBooks's books, changed since `since`."""
    since, limit = _page(request)
    rows = list(
        Adaptation.objects.filter(since).order_by("updated_at", "id")[: limit + 1],
    )
    more = len(rows) > limit
    rows = rows[:limit]
    from integrations import adaptations as adapt

    in_silo = adapt.in_silo({(row.tmdb_id, row.kind) for row in rows})
    return JsonResponse(
        {
            "rows": [
                {
                    "work_key": row.work_key,
                    "tmdb_id": row.tmdb_id,
                    "kind": row.kind,
                    "title": row.title,
                    "year": row.year,
                    "poster": row.poster or None,
                    "in_silo": (row.tmdb_id, row.kind) in in_silo,
                    "url": title_page(row.tmdb_id, row.kind, row.title),
                    "confidence": round(row.confidence, 3),
                    "updated_at": ms(row.updated_at),
                }
                for row in rows
            ],
            "next_since": _cursor(rows[-1]) if more and rows else None,
        },
    )


# 9–10. People ---------------------------------------------------------------


def person_page(tmdb_id):
    """Our person page."""
    return absolute(reverse("person_short", args=[int(tmdb_id)]))


@_guarded
@require_GET
def people_active(request):
    """Whether the reader uses SiloTrack, and how many people they follow."""
    user = book_bridge.find_user(request.GET.get("user"))
    if user is None:
        return JsonResponse({"active": False, "follows": 0, "last_seen": None})
    return JsonResponse(
        {
            "active": user.is_active,
            "follows": FollowedPerson.objects.filter(user=user).count(),
            "last_seen": ms(user.last_login),
        },
    )


@_guarded
@require_GET
def people_follows(request):
    """The people the reader follows on SiloTrack."""
    user = book_bridge.find_user(request.GET.get("user"))
    if user is None:
        return JsonResponse({"people": []})
    return JsonResponse(
        {
            "people": [
                {
                    "tmdb_id": person.person_id,
                    "name": person.name,
                    "image": person.image or None,
                    "department": person.department,
                    "url": person_page(person.person_id),
                }
                for person in FollowedPerson.objects.filter(user=user)
            ],
        },
    )


@_guarded
@require_GET
def people_authors(request):
    """Book authors who have a TMDB person page, changed since `since`."""
    since, limit = _page(request)
    rows = list(
        BookAuthor.objects.filter(since).order_by("updated_at", "id")[: limit + 1],
    )
    more = len(rows) > limit
    rows = rows[:limit]
    return JsonResponse(
        {
            "people": [
                {
                    "name": row.name,
                    "tmdb_id": row.tmdb_id,
                    "wikidata": row.wikidata or None,
                    "openlibrary": row.openlibrary or None,
                    "image": row.image or None,
                    "url": person_page(row.tmdb_id),
                }
                for row in rows
            ],
            "next_since": _cursor(rows[-1]) if more and rows else None,
        },
    )
