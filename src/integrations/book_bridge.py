"""Audiobook progress from BookHyggeren, and the reader's Silo key for e-books.

BookHyggeren (the Silo audiobook app) posts listening progress here so the
book shows up In progress or Completed. Guarded by TRACKHYGGEREN_BOOK_SECRET,
sent as a bearer token; the route answers 404 while the secret is unset.

Updates are idempotent and never move a book backwards: a stale update with
lower progress, or an unfinished update for a completed book, changes nothing.
"""

import hashlib
import hmac
import json
import logging
import re
import uuid

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from app.models import Book, Item, MediaTypes, Sources, Status
from app.providers import services
from integrations import book_api, silo_health
from integrations.imports import helpers
from users.models import User

logger = logging.getLogger(__name__)

MATCH_TTL = 60 * 60 * 24 * 30
MAX_TEXT = 500


def _authorized(request):
    expected = settings.TRACKHYGGEREN_BOOK_SECRET
    if not expected:
        raise Http404
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return scheme == "Bearer" and hmac.compare_digest(
        token.encode(),
        expected.encode(),
    )


def _loose(text):
    """Compare names without case, spaces, dots or dashes."""
    return re.sub(r"[\W_]+", "", (text or "").lower())


def find_user(silo_username):
    """Map a Silo login name to the Yamtrack account, as Silo sign-in does.

    An exact Silo name or username wins; otherwise the name may differ in
    case, spaces or punctuation ("Alex Example" and "alex-example"), and
    is used only when it points at exactly one account.
    """
    name = (silo_username or "").strip()
    if not name:
        return None
    user = User.objects.filter(silo_username__iexact=name).first()
    if user is None:
        user = User.objects.filter(
            Q(silo_username="") & Q(username__iexact=name),
        ).first()
    if user is not None:
        return user

    wanted = _loose(name)
    candidates = {
        u.pk: u
        for u in User.objects.filter(is_active=True).only(
            "id",
            "username",
            "silo_username",
            "silo_profile_name",
        )
        if wanted
        in {_loose(u.silo_username), _loose(u.username), _loose(u.silo_profile_name)}
    }
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    logger.info(
        "BookHyggeren reader %r matches %s accounts",
        name,
        len(candidates),
    )
    return None


def _norm(text):
    return re.sub(r"[^\w]+", " ", (text or "").lower()).strip()


def _main_title(title):
    return _norm(re.split(r"[:(\[]", title or "", maxsplit=1)[0])


def _titles_agree(ours, theirs):
    a, b = _main_title(ours), _main_title(theirs)
    return bool(a and b) and (a == b or a in b or b in a)


def _search(query):
    return services.search(
        MediaTypes.BOOK.value,
        query,
        1,
        Sources.HARDCOVER.value,
    ).get("results", [])


def _match_key(book):
    raw = "|".join(
        [
            str(book.get("id") or ""),
            str(book.get("isbn") or ""),
            _norm(book.get("title")),
            _norm(book.get("author")),
        ],
    )
    return "bookbridge:match:" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def match_book(book):
    """Return (source, media_id, title, image) for the book, matching once."""
    key = _match_key(book)
    cached = cache.get(key)
    if cached:
        return cached

    title = str(book.get("title") or "").strip()[:MAX_TEXT]
    author = str(book.get("author") or "").strip()[:MAX_TEXT]
    found = None
    isbn = re.sub(r"[^0-9Xx]", "", str(book.get("isbn") or ""))
    if len(isbn) in (10, 13):
        results = _search(isbn)
        if results:
            found = results[0]
    if found is None and title:
        query = f"{_main_title(title)} {author.split(',')[0]}".strip()
        for hit in _search(query)[:5]:
            if _titles_agree(title, hit["title"]):
                found = hit
                break

    if found is not None:
        match = (
            Sources.HARDCOVER.value,
            str(found["media_id"]),
            found["title"],
            found["image"],
        )
    else:
        # No catalogue entry: a manual book, stable across retries
        seed = book.get("id") or f"{_norm(title)}|{_norm(author)}"
        media_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bookhyggeren:{seed}"))
        match = (Sources.MANUAL.value, media_id, title or "Unknown", settings.IMG_NONE)
    cache.set(key, match, MATCH_TTL)
    return match


def book_item(match):
    """The book item for a match, made once."""
    source, media_id, title, image = match
    item, _ = Item.objects.get_or_create(
        media_id=media_id,
        source=source,
        media_type=MediaTypes.BOOK.value,
        season_number=None,
        episode_number=None,
        defaults={"title": title, "image": image},
    )
    return item


def _max_pages(source, media_id):
    if source == Sources.MANUAL.value:
        return None
    try:
        return services.get_media_metadata(
            MediaTypes.BOOK.value,
            media_id,
            source,
        ).get("max_progress")
    except Exception:  # noqa: BLE001 - progress without pages is still useful
        logger.warning("No page count for %s %s", source, media_id)
        return None


def apply_progress(user, match, fraction, *, finished):
    """Create or advance the user's book; return (book, changed)."""
    source, media_id = match[0], match[1]
    item = book_item(match)
    pages = _max_pages(source, media_id)
    target = round(fraction * pages) if pages else 0
    if pages and not finished:
        # Only a finish completes the book; listening to 99.6 % is not done
        target = min(target, pages - 1) if pages > 1 else target
    now = timezone.now().replace(second=0, microsecond=0)

    media = Book.objects.filter(user=user, item=item).order_by("-created_at").first()
    if media is None:
        media = Book(
            user=user,
            item=item,
            status=Status.IN_PROGRESS.value,
            progress=0,
            start_date=now,
        )

    changed = media.pk is None
    if media.status == Status.COMPLETED.value and media.pk is not None:
        # A completed book never goes back to In progress from a stale update
        return media, False

    if finished:
        media.status = Status.COMPLETED.value
        media.end_date = media.end_date or now
        if pages:
            media.progress = pages
        changed = True
    else:
        if media.status != Status.IN_PROGRESS.value:
            media.status = Status.IN_PROGRESS.value
            changed = True
        if target > media.progress:
            media.progress = target
            changed = True
        if media.start_date is None:
            media.start_date = now
            changed = True

    if changed:
        media.save()
    return media, changed


@login_not_required
@csrf_exempt
@require_POST
def book_progress(request):  # noqa: PLR0911
    """Record audiobook progress sent by BookHyggeren."""
    if not _authorized(request):
        return HttpResponse(status=401)
    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON", status=400)

    book = body.get("book")
    if not isinstance(book, dict) or not str(book.get("title") or "").strip():
        return HttpResponse("book.title is required", status=400)
    try:
        fraction = min(1.0, max(0.0, float(body.get("progress") or 0)))
    except (TypeError, ValueError):
        return HttpResponse("progress must be a number", status=400)
    finished = bool(body.get("finished"))
    rating = book_api.parse_rating(body.get("rating"))

    user = find_user(body.get("silo_username"))
    if user is None:
        # Not an error to retry: the reader has no TrackHyggeren account
        return JsonResponse({"tracked": False, "reason": "unknown user"})
    book_api.seen_reader(user)

    try:
        match = match_book(book)
    except Exception:
        logger.exception("Book lookup failed for %r", book.get("title"))
        return HttpResponse("Book lookup failed, retry later", status=503)

    media, changed = apply_progress(user, match, fraction, finished=finished)
    book_api.remember_book(book, media.item)
    if rating is not None and media.score != rating:
        media.score = rating
        media.save(update_fields=["score"])
        changed = True
    if changed:
        book_api.forget_finished(user)
    return JsonResponse(
        {
            "tracked": True,
            "changed": changed,
            "source": match[0],
            "media_id": match[1],
            "status": media.status,
            "progress": media.progress,
        },
    )


@login_not_required
@csrf_exempt
@require_POST
def book_plan(request):
    """Add a book to the reader's Planned list, or take it off again.

    Sent by BookHyggeren when the reader marks a book "want to read". Taking a
    book off only removes a plan that never started; real progress stays.
    """
    if not _authorized(request):
        return HttpResponse(status=401)
    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON", status=400)
    book = body.get("book")
    if not isinstance(book, dict) or not str(book.get("title") or "").strip():
        return HttpResponse("book.title is required", status=400)
    planned = bool(body.get("planned", True))

    user = find_user(body.get("silo_username"))
    if user is None:
        return JsonResponse({"tracked": False, "reason": "unknown user"})
    book_api.seen_reader(user)
    try:
        match = match_book(book)
    except Exception:
        logger.exception("Book lookup failed for %r", book.get("title"))
        return HttpResponse("Book lookup failed, retry later", status=503)
    source, media_id = match[0], match[1]
    item = book_item(match)
    book_api.remember_book(book, item)
    media = Book.objects.filter(user=user, item=item).order_by("-created_at").first()
    if planned:
        if media is None:
            media = Book.objects.create(
                user=user,
                item=item,
                status=Status.PLANNING.value,
                progress=0,
            )
        status = media.status
    else:
        if (
            media is not None
            and media.status == Status.PLANNING.value
            and not media.progress
        ):
            media.delete()
            media = None
        status = media.status if media else None
    return JsonResponse(
        {"tracked": True, "source": source, "media_id": media_id, "status": status},
    )


@login_not_required
@csrf_exempt
@require_POST
def silo_key(request):
    """Give BookHyggeren one reader's own Silo key, so it can show their e-books.

    Only the account the Silo login name maps to (as for progress) is
    answered, and only while its key works; the key acts as that reader's
    own profile, so it sees what the reader may see in Silo.
    """
    if not _authorized(request):
        return HttpResponse(status=401)
    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON", status=400)
    user = find_user(body.get("silo_username"))
    if user is not None:
        book_api.seen_reader(user)
    if user is None or not user.silo_api_key or not user.silo_profile_id:
        return JsonResponse({"connected": False})
    if not silo_health.usable([user]):
        return JsonResponse({"connected": False, "reason": "key refused by Silo"})
    try:
        api_key = helpers.decrypt(user.silo_api_key)
    except InvalidToken:
        logger.warning("Could not decrypt the Silo API key of user %s", user.id)
        return JsonResponse({"connected": False, "reason": "key unreadable"})
    return JsonResponse(
        {
            "connected": True,
            "silo_url": settings.SILO_URL,
            "api_key": api_key,
            "profile_id": user.silo_profile_id,
        },
    )
