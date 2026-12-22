"""Mails sent on a schedule: the weekly digest and Silo permission reminders."""

import logging
from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import formats, timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop, pgettext

from app import wrapped
from app.models import Episode, Item, Movie
from users import mail
from users.models import MailMessage

logger = logging.getLogger(__name__)

MAX_PERMISSION_MAILS = 3
PERMISSION_MAIL_GAP = timedelta(days=30)
DIGEST_GAP = timedelta(days=6)
TOP_TITLES = 5
WRAPPED_MONTHS = (12, 1)

# "Did you know" tips, one per week in turn: (text, url name)
TIPS = (
    (
        gettext_noop(
            "Statistik viser, hvad du ser mest, hvornår du ser, og hvor mange timer det blev til."
        ),
        "statistics",
    ),
    (
        gettext_noop(
            "Du kan ønske film og serier direkte fra titlens side, og følge dem under Mine ønsker."
        ),
        "silo_my_requests",
    ),
    (
        gettext_noop("Kalenderen viser, hvornår næste afsnit af dine serier kommer."),
        "calendar",
    ),
    (
        gettext_noop(
            "Du kan give stjerner direkte fra forsiden, lige efter du har set noget."
        ),
        "home",
    ),
    (
        gettext_noop("Kom i gang-siden har de rigtige apps til dit tv og din telefon."),
        "getting_started",
    ),
)


def _users_with_mail():
    return get_user_model().objects.filter(is_active=True).exclude(email="")


# Permission reminders --------------------------------------------------------


def permission_reminders(states):
    """Mail users whose Silo key lacks permissions; return how many were sent.

    states: {user_id: key state} from the key check. At most
    MAX_PERMISSION_MAILS per user, PERMISSION_MAIL_GAP apart. A key that
    works again starts the count over.
    """
    if not mail.enabled():
        return 0
    now = timezone.now()
    sent = 0
    for user in _users_with_mail().filter(id__in=list(states)):
        state = states[user.id]
        if state == "ok":
            if user.permission_mails_sent:
                user.permission_mails_sent = 0
                user.permission_mail_at = None
                user.save(update_fields=["permission_mails_sent", "permission_mail_at"])
            continue
        if state not in ("limited", "rejected"):
            continue
        if user.permission_mails_sent >= MAX_PERMISSION_MAILS:
            continue
        if (
            user.permission_mail_at
            and now - user.permission_mail_at < PERMISSION_MAIL_GAP
        ):
            continue
        with translation.override(user.ui_language):
            message = mail.send(
                user.email,
                MailMessage.Kind.PERMISSIONS,
                _("Log ind på SiloTrack for at rette din Silo-forbindelse"),
                "mail/permissions.html",
                {
                    "login_url": mail.absolute(reverse("account_login")),
                    "missing": (
                        _("din historik ikke bliver gemt")
                        if state == "rejected"
                        else _("ønsker, beskeder og bedømmelser")
                    ),
                    "max_mails": MAX_PERMISSION_MAILS,
                    "preheader": _("Det tager et øjeblik at løse"),
                },
                user=user,
            )
        if message.status != "failed":
            user.permission_mails_sent += 1
            user.permission_mail_at = now
            user.save(update_fields=["permission_mails_sent", "permission_mail_at"])
            sent += 1
    return sent


# Weekly digest -----------------------------------------------------------------


def week_bounds(now=None):
    """The last full Monday-to-Monday week before now."""
    now = timezone.localtime(now or timezone.now())
    this_monday = (now - timedelta(days=now.weekday())).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    return this_monday - timedelta(days=7), this_monday


def _watched(user, start, end):
    movies = list(
        Movie.objects.filter(user=user, end_date__gte=start, end_date__lt=end)
        .select_related("item")
        .order_by("-end_date"),
    )
    episodes = list(
        Episode.objects.filter(
            related_season__user=user,
            end_date__gte=start,
            end_date__lt=end,
        ).select_related("related_season__related_tv__item"),
    )
    return movies, episodes


def week_stats(user, start, end):
    """What the user watched between start and end, for the digest."""
    movies, episodes = _watched(user, start, end)
    series = Counter()
    items = {}
    for episode in episodes:
        item = episode.related_season.related_tv.item
        series[item.id] += 1
        items[item.id] = item
    minutes = len(episodes) * wrapped.EPISODE_MINUTES
    for movie in movies:
        details = wrapped._metadata("movie", movie.item.media_id).get("details") or {}
        minutes += wrapped._minutes(details.get("runtime")) or wrapped.MOVIE_MINUTES
    before_movies, before_episodes = _watched(user, start - timedelta(days=7), start)
    return {
        "movies": [movie.item for movie in movies[:TOP_TITLES]],
        "movie_count": len(movies),
        "episode_count": len(episodes),
        "series": [
            {"item": items[item_id], "count": count}
            for item_id, count in series.most_common(TOP_TITLES)
        ],
        "series_count": len(series),
        "hours": round(minutes / 60, 1),
        "previous": len(before_movies) + len(before_episodes),
        "total": len(movies) + len(episodes),
    }


def popular(start, end):
    """The server's most watched titles of the week: [{item, viewers}]."""
    seen = set()
    for movie in Movie.objects.filter(end_date__gte=start, end_date__lt=end).values(
        "item_id",
        "user_id",
    ):
        seen.add((movie["item_id"], movie["user_id"]))
    for episode in Episode.objects.filter(end_date__gte=start, end_date__lt=end).values(
        "related_season__related_tv__item_id",
        "related_season__user_id",
    ):
        seen.add(
            (
                episode["related_season__related_tv__item_id"],
                episode["related_season__user_id"],
            ),
        )
    counts = Counter(item_id for item_id, _user in seen)

    found = Item.objects.in_bulk(
        [item_id for item_id, _n in counts.most_common(TOP_TITLES)]
    )
    return [
        {"item": found[item_id], "viewers": count}
        for item_id, count in counts.most_common(TOP_TITLES)
        if item_id in found
    ]


def _tip(start):
    text, url_name = TIPS[start.isocalendar()[1] % len(TIPS)]
    try:
        return {"text": _(text), "url": mail.absolute(reverse(url_name))}
    except Exception:  # noqa: BLE001 - a page that does not exist here
        return {"text": _(text), "url": mail.absolute("/")}


NEW_FOR_YOU_SHOWN = 5


def _new_for_you(user):
    """Up to five new Silo titles for the user, with full links, or []."""
    from integrations import silo_new_for_you

    try:
        cards = silo_new_for_you.new_for_you(user, days=7, limit=NEW_FOR_YOU_SHOWN)
    except Exception:  # A mail goes out without this part rather than not at all
        logger.exception("New for you in the digest for %s failed", user.username)
        return []
    return [
        {
            **card,
            "url": mail.absolute(card["url"])
            if card["url"].startswith("/")
            else card["url"],
        }
        for card in cards
    ]


BECAUSE_SHOWN = 3


def _because(user, skip=()):
    """Up to three picks from Opdag's "Fordi du så …" rows (one per row), or []."""
    from app import discover_more

    try:
        rows = discover_more.rated_rows(user)
    except Exception:  # A mail goes out without this part rather than not at all
        logger.exception("Fordi du så in the digest for %s failed", user.username)
        return []
    picks = []
    for row in rows:
        card = next((c for c in row["cards"] if c.title.content_id not in skip), None)
        if card is None:
            continue
        t = card.title
        picks.append(
            {
                "title": t.title,
                "year": t.year,
                "image": t.image,
                "url": mail.absolute(t.url) if t.url.startswith("/") else t.url,
                "silo_url": t.play_url,
                "seed": row["seed"].title,
            },
        )
        if len(picks) == BECAUSE_SHOWN:
            break
    return picks


FRIENDS_SHOWN = 6


def _friends(user, start, end):
    """What friends watched in the week and what they recommended to the user."""
    from friends import services as friends
    from friends.models import Recommendation

    try:
        watched = friends.friends_watched(user, start, end, limit=FRIENDS_SHOWN)
        recommended = list(
            Recommendation.objects.filter(
                to_user=user,
                created_at__gte=start,
                created_at__lt=end,
            )
            .select_related("from_user", "item")
            .order_by("-created_at")[:FRIENDS_SHOWN],
        )
    except Exception:  # A mail goes out without this part rather than not at all
        logger.exception("Friends in the digest for %s failed", user.username)
        return None
    if not watched and not recommended:
        return None
    return {
        "watched": [{**row, "url": mail.absolute(row["url"])} for row in watched],
        "recommended": [
            {
                "item": recommendation.item,
                "by": friends.display_name(recommendation.from_user),
                "note": recommendation.note,
                "url": mail.absolute(friends.title_url(recommendation.item)),
            }
            for recommendation in recommended
        ],
        "url": mail.absolute(reverse("friends")),
    }


DIGEST_BOOKS = 4


def _books(user):
    """A few books from the user's "Lyt eller læs" row (made hourly; not asked for here)."""
    from integrations import book_home

    try:
        return book_home.row(user)[:DIGEST_BOOKS]
    except Exception:
        logger.info("No books for the digest of %s", user.id, exc_info=True)
        return []


def send_digest(user, start, end, server_popular=None):
    """Send one user's weekly digest; return the logged mail."""
    with translation.override(user.ui_language):
        return _send_digest(user, start, end, server_popular)


def _send_digest(user, start, end, server_popular=None):
    stats = week_stats(user, start, end)
    new_for_you = _new_for_you(user)
    month = timezone.localtime(end).month
    context = {
        "stats": stats,
        "popular": server_popular
        if server_popular is not None
        else popular(start, end),
        "tip": _tip(start),
        "new_for_you": new_for_you,
        "because": _because(
            user, skip={card.get("content_id") for card in new_for_you}
        ),
        "friends": _friends(user, start, end),
        "books": _books(user),
        "start": start,
        "end": end - timedelta(days=1),
        "home_url": mail.absolute(reverse("home")),
        "statistics_url": mail.absolute(reverse("statistics")),
        "unsubscribe_url": mail.unsubscribe_url(user),
        "preheader": (
            _("%(count)s afsnit og film i ugen") % {"count": stats["total"]}
            if stats["total"]
            else _("Se hvad de andre på SiloTrack så")
        ),
    }
    if month in WRAPPED_MONTHS:
        year = wrapped.default_year()
        context["wrapped"] = {
            "year": year,
            "url": mail.absolute(reverse("wrapped_year", args=[year])),
        }
    return mail.send(
        user.email,
        MailMessage.Kind.DIGEST,
        _("Din uge på SiloTrack: %(start)s–%(end)s")
        % {
            # The month goes on the start too when the week spans two
            "start": formats.date_format(
                timezone.localtime(start),
                pgettext("digest start date", "j.")
                if timezone.localtime(start).month
                == timezone.localtime(end - timedelta(days=1)).month
                else pgettext("digest end date", "j. F"),
            ),
            "end": formats.date_format(
                timezone.localtime(end - timedelta(days=1)),
                pgettext("digest end date", "j. F"),
            ),
        },
        "mail/digest.html",
        context,
        user=user,
    )


def weekly_digest(now=None):
    """Send the weekly digest to everyone with an address; return how many."""
    if not mail.enabled():
        return 0
    start, end = week_bounds(now)
    server_popular = popular(start, end)
    recently = set(
        MailMessage.objects.filter(
            kind=MailMessage.Kind.DIGEST,
            created_at__gte=timezone.now() - DIGEST_GAP,
        ).values_list("user_id", flat=True),
    )
    sent = 0
    for user in _users_with_mail().filter(weekly_digest_enabled=True):
        if user.id in recently:
            continue
        try:
            send_digest(user, start, end, server_popular)
            sent += 1
        except Exception:
            logger.exception("Weekly digest for %s failed", user.username)
    return sent


# SiloBooks announcement ------------------------------------------------------


def books_announcement():
    """Tell everyone with an address once that SiloTrack has audiobooks and e-books.

    Return how many were sent. Nobody gets it twice: not a user who has it
    already (unless Resend could not take it), and not a second account with
    the same address (household profiles share one).
    """
    if not mail.enabled():
        return 0
    done = MailMessage.objects.filter(kind=MailMessage.Kind.BOOKS).exclude(
        status="failed"
    )
    had = set(done.values_list("user_id", flat=True))
    addresses = {
        address.strip().lower() for address in done.values_list("to", flat=True)
    }
    sent = 0
    for user in _users_with_mail().order_by("id"):
        address = user.email.strip().lower()
        if user.id in had or address in addresses:
            continue
        addresses.add(address)
        try:
            with translation.override(user.ui_language):
                mail.send(
                    user.email,
                    MailMessage.Kind.BOOKS,
                    _("Vidste du, at Silo også har lydbøger og e-bøger?"),
                    "mail/books.html",
                    {
                        "name": user.first_name or user.username,
                        "url": settings.BOOKS_URL,
                    },
                    user=user,
                )
            sent += 1
        except Exception:
            logger.exception("SiloBooks mail for %s failed", user.username)
    return sent
