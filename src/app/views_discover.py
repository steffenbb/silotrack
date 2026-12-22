"""Opdag, person pages and the small actions on discovery cards."""

import json
import logging
from collections import defaultdict

from django.core.cache import cache
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from app import (
    discover,
    discover_more,
    mood_search,
    not_interested,
    opdag_snapshot,
    people,
)
from app.models import (
    TV,
    FollowedPerson,
    HomeDismissal,
    MediaTypes,
    Movie,
)
from integrations import silo_catalog

logger = logging.getLogger(__name__)

MEDIA_MODELS = {"movie": Movie, "tv": TV}
SECTIONS = (
    "match",
    "taste",
    "collections",
    "people",
    "friends",
    "top",
    "gems",
    "pick",
    "themes",
    "rated",
    "two",
    "preset",
    "after",
    "phase",
)
ROW_PRESETS = ("kort", "klassikere", "boble", "planlagt")


def _media_args(data):
    media_type = data.get("media_type", "")
    tmdb_id = data.get("tmdb_id", "")
    if media_type not in MEDIA_MODELS or not tmdb_id.isdigit():
        return None
    return media_type, tmdb_id


def _filter_options(filters):
    """The choices of each filter, with the address that picks them."""

    def options(name, choices):
        current = getattr(filters, name)
        result = [
            {
                "label": _("Alle"),
                "query": filters.query(**{name: ""}),
                "active": not current,
            }
        ]
        result += [
            {
                "value": value,
                "label": str(label),
                "query": filters.query(**{name: value}),
                "active": str(current) == str(value),
            }
            for value, label in choices
        ]
        return result

    return {
        "type": options("type", [("movie", _("Film")), ("tv", _("Serier"))]),
        "genre": options(
            "genre", [(key, label) for key, (label, *_rest) in discover.GENRES.items()]
        ),
        "decade": options(
            "decade",
            [(year, f"{year}'erne") for year in range(2020, 1949, -10)],
        ),
        "length": options(
            "length", [(key, value[0]) for key, value in discover.LENGTHS.items()]
        ),
        "lang": options("lang", list(discover.LANGUAGES.items())),
        "where_silo": filters.query(where=""),
        "where_missing": filters.query(
            where="missing",
            friends="",
            sort=filters.sort if filters.sort in ("rating", "year") else "",
        ),
        "friends_toggle": filters.query(friends="" if filters.friends else "1"),
        "seen_toggle": filters.query(seen="" if filters.seen else "1"),
        "country_clear": filters.query(country=""),
        "sort": [
            {
                "value": key,
                "label": str(label),
                "query": filters.query(sort=key),
                "active": filters.sort == key,
            }
            for key, label in discover.SORTS.items()
            if filters.where == "silo" or key in ("match", "rating", "year")
        ],
    }


@require_GET
def discover_page(request):
    """Opdag: filters, results and rows of suggestions."""
    silo_catalog.ensure(request.user)
    filters = discover.Filters.from_query(request.GET)
    context = {
        "filters": filters,
        "options": (options := _filter_options(filters)),
        "filter_groups": [
            {"label": _("Genre"), "options": options["genre"]},
            {"label": _("Årti"), "options": options["decade"]},
            {"label": _("Længde"), "options": options["length"]},
            {"label": _("Sprog"), "options": options["lang"]},
        ],
        "has_index": silo_catalog.has_index(request.user),
        "connected": bool(request.user.silo_profile_id),
        "country_name": discover.COUNTRY_NAMES.get(filters.country, filters.country),
        "moods": [
            {
                "key": key,
                "label": discover.PRESETS[key]["label"],
                "query": discover.Filters(preset=key).query(),
            }
            for key in discover.MOODS
        ],
        "theme_chips": [
            {
                "key": key,
                "label": discover.PRESETS[key]["label"],
                "query": discover.Filters(preset=key).query(),
            }
            for key in discover.THEME_PRESETS
        ],
        "saved": (saved := discover_more.saved_filters(request.user)),
        "active_saved": next((s for s in saved if s["query"] == filters.query()), None),
        "row_presets": ROW_PRESETS,
        "filter_count": _filter_count(filters),
        "preset_label": discover.PRESETS[filters.preset]["label"]
        if filters.preset
        else "",
        "theme_label": discover.THEMES[filters.theme][0] if filters.theme else "",
        "open_taste": request.GET.get("smag") == "1",
        "mood_examples": mood_search.EXAMPLES,
    }
    if not filters.active:
        from app import impressions

        context["row_order"] = impressions.row_order(
            request.user, discover_more.rotation_slot()
        )
        context["snapshot_made"] = opdag_snapshot.made_at(request.user)
        context["snapshot_next"] = opdag_snapshot.next_refresh()
    if context["has_index"] and not context["open_taste"] and not filters.active:
        context["open_taste"] = context["welcome"] = discover_more.welcome_once(
            request.user
        )
    if filters.active:
        context.update(_results_context(request.user, filters))
    return render(request, "app/discover.html", context)


def _filter_count(filters):
    """How many filters the sheet has set (not counting moods and themes)."""
    return sum(
        bool(v)
        for v in (
            filters.type,
            filters.genre,
            filters.decade,
            filters.length,
            filters.lang,
            filters.country,
            filters.friends,
            filters.seen,
            filters.where != "silo",
        )
    )


def _results_context(user, filters):
    if filters.where == "missing":
        cards, total = discover.missing(user, filters)
        has_more = filters.page * 20 < min(total, 1000)
        return {
            "missing_cards": cards,
            "total": total,
            "has_more": has_more,
            "filters": filters,
        }
    cards, total = discover.results(user, filters)
    return {
        "cards": cards,
        "total": total,
        "has_more": filters.page * discover.PAGE_SIZE < total,
        "filters": filters,
        "mood_simple": bool(filters.mood or filters.seed_id)
        and discover.mood_plan(
            filters.mood, seed_id=filters.seed_id, obscurity=filters.obscurity
        )["simple"],
        "books_mood_url": books_mood_url(filters.asked or filters.mood),
    }


def books_mood_url(text):
    """SiloBooks's search for the tags a mood search names, or None."""
    import re

    from django.conf import settings

    from integrations import tags as tag_words

    words = set(re.findall(r"[\wæøå-]+", (text or "").lower()))
    if not words:
        return None
    keys = [
        key
        for key, tag in tag_words.TAGS.items()
        if key in words or str(tag.get("label", "")).lower() in words
    ][:4]  # the book app takes up to four
    if not keys:
        return None
    return f"{settings.BOOKS_URL}/discover?tags={','.join(keys)}"


@require_GET
def discover_results(request):
    """More results for the filters (the "Vis flere" button)."""
    filters = discover.Filters.from_query(request.GET)
    return render(
        request,
        "app/components/discover_results.html",
        _results_context(request.user, filters),
    )


DESCRIBED_SHOWN = 12


@require_GET
def describe_search(request):
    """The search box's second try: titles in the user's Silo whose plot fits the words.

    "filmen hvor en mand er strandet på Mars" finds no title by name, but its
    plot; the same vectors as Opdag's mood search, seen titles included.
    """
    text = mood_search.clean(request.GET.get("q", ""))
    media_type = request.GET.get("media_type", "")
    if (
        not text
        or media_type not in ("movie", "tv")
        or not silo_catalog.has_index(request.user)
    ):
        return HttpResponse("")
    # Both films and series: "dansk true crime dokumentar" is mostly series, searched as film
    filters = discover.Filters.from_query({"stemning": text, "seen": "1"})
    cards, total = discover.results(request.user, filters)
    return render(
        request,
        "app/components/search_by_description.html",
        {
            "cards": cards[:DESCRIBED_SHOWN],
            "total": total,
            "filters": filters,
            "simple": bool(filters.mood or filters.seed_id)
            and discover.mood_plan(
                filters.mood, seed_id=filters.seed_id, obscurity=filters.obscurity
            )["simple"],
        },
    )


@require_GET
def discover_section(request, name):
    """One row of the Opdag page, loaded after the page shows."""
    if name not in SECTIONS:
        raise Http404
    user = request.user
    context = {"name": name}
    if name == "preset" and request.GET.get("key", "") not in ROW_PRESETS:
        raise Http404
    if name in KEPT_SECTIONS:
        context.update(
            kept_section(
                user, name, request.GET.get("key", "") if name == "preset" else ""
            )
        )
    elif name == "taste":
        context["taste"] = discover.taste_profile(user)
    elif name == "collections":
        rows = discover.collections_in_progress(user)
        if rows is None:
            from app import tasks

            tasks.discover_collections.delay(user.id)
            rows = (
                discover.build_collections(user)
                if request.GET.get("try") == "3"
                else None
            )
        hidden = set(
            HomeDismissal.objects.filter(user=user, kind="collection").values_list(
                "key", flat=True
            ),
        )
        context["rows"] = (
            None if rows is None else [r for r in rows if r["id"] not in hidden]
        )
        try:
            try_num = int(request.GET.get("try", "0") or 0)
        except ValueError:
            try_num = 0
        context["next_try"] = max(0, try_num) + 1
    elif name == "people":
        context["followed"] = list(FollowedPerson.objects.filter(user=user))
        context["alerts"] = person_alert_cards(user)
        context["book_follows"] = _book_follows(user)
    elif name == "friends":
        context["rows"] = discover.friends_favourites(user)
    elif name == "top":
        period = "year" if request.GET.get("period") == "year" else "all"
        context["period"] = period
        context["periods"] = [("all", _("Altid")), ("year", _("I år"))]
        context["rows"] = discover.silotrack_top(user, period)
    elif name == "two":
        friends_list = discover_more.friends_for_two(user)
        wanted = request.GET.get("friend", "")
        chosen = next(
            (f for f in friends_list if str(f[0]) == wanted),
            friends_list[0] if friends_list else None,
        )
        context["friends"] = friends_list
        context["chosen"] = chosen
        if chosen:
            from users.models import User

            context["cards"] = discover_more.for_two(
                user, User.objects.get(id=chosen[0])
            )
    _claim_rows(user, name, context)
    _count_shown(user, context)
    return render(request, f"app/components/discover_{name}.html", context)


# Rows worked out from the catalog are kept in the user's Opdag snapshot
# (app.opdag_snapshot), made every hour: a rating or watch does not
# make them again, it only takes the titles the user has seen out of them.
# Not "two": it hangs on a friend's marks too
KEPT_SECTIONS = {"match", "gems", "pick", "themes", "rated", "after", "phase", "preset"}


def section_key(user, name, key=""):
    """Cache key of a kept row."""
    return opdag_snapshot.section_key(user, name, key)


def work_out(user, name, key):
    """A kept row's context, worked out now."""
    if name == "match":
        return {"cards": discover_more.best_match_cards(user)}
    if name == "gems":
        return {"cards": discover.hidden_gems(user)}
    if name == "pick":
        return {"pick": discover_more.daily_pick(user)}
    if name == "themes":
        # The taste groups lead ("Mere som X og Y"), the themes and moods fill up to THEME_ROWS
        taste = discover_more.taste_rows(user)
        taken = {discover_more._card_id(card) for row in taste for card in row["cards"]}
        themes = discover_more.theme_rows(
            user, rows=max(discover_more.THEME_ROWS - len(taste), 4), skip=taken
        )
        return {"rows": taste + themes}
    if name == "rated":
        return {"rows": discover_more.rated_rows(user)}
    if name == "after":
        row = discover_more.after_row(user)
        return {"row": row, "cards": row["cards"] if row else []}
    if name == "phase":
        from app import phases

        found = phases.phase_cards(user)
        if not found:
            return {"phase": None, "cards": [], "query": ""}
        return found
    return {
        "key": key,
        "heading": discover.PRESETS[key].get("heading")
        or discover.PRESETS[key]["label"],
        "cards": discover_more.preset_row(user, key),
        "query": discover.Filters(preset=key).query(),
    }


def kept_section(user, name, key=""):
    """A kept row's context: from the snapshot, else worked out once and kept until the next one."""
    cache_key = section_key(user, name, key)
    kept = cache.get(cache_key)
    if kept is None:
        kept = work_out(user, name, key)
        cache.set(cache_key, kept, opdag_snapshot.KEEP_SECONDS)
    if name == "preset" and key == "planlagt":
        return kept  # the user's own planned titles: nothing to take out
    return opdag_snapshot.drop_done(
        kept, discover.context(user) if opdag_snapshot.FROZEN.get() else None
    )


# In page order: what shows first is ready first
WARM_ORDER = (
    [
        ("pick", ""),
        ("match", ""),
        ("after", ""),
        ("phase", ""),
        ("themes", ""),
        ("rated", ""),
    ]
    + [("preset", key) for key in ROW_PRESETS]
    + [("gems", "")]
)


# Rows that are lists in their own right (top lists, the user's own planned) keep everything
UNCLAIMED = {"top", "preset:planlagt"}


def _claim_rows(user, name, context):
    """Keep each title to one row of the page (discover_more.claim)."""
    section = f"{name}:{context['key']}" if name == "preset" else name
    if section in UNCLAIMED:
        return
    if context.get("cards"):
        context["cards"] = discover_more.claim(user, section, context["cards"])
    for number, row in enumerate(context.get("rows") or []):
        if isinstance(row, dict) and row.get("cards"):
            row["cards"] = discover_more.claim(
                user, f"{section}:{number}", row["cards"]
            )


def _count_shown(user, context):
    """Shown is counted when cards come into view (discover_seen), not here."""
    del user, context


SEEN_MOST = 120  # card ids one report may hold


@require_POST
def discover_seen(request):
    """The page reports cards that came into view, and a card opened, by row.

    Titles shown often and never opened sink in the rows; a row the user
    opens titles from moves up the page (app.impressions).
    """
    from app import impressions

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return HttpResponseBadRequest()
    slot = discover_more.impression_slot()
    by_row = defaultdict(list)
    for entry in (body.get("seen") or [])[:SEEN_MOST]:
        if isinstance(entry, list) and len(entry) == 2:
            by_row[str(entry[1])[:40]].append(str(entry[0])[:100])
    for row, ids in by_row.items():
        impressions.record(request.user, ids, slot, row=row or None)
    opened = body.get("opened")
    if isinstance(opened, list) and len(opened) == 2:
        impressions.opened(
            request.user, str(opened[0])[:100], row=str(opened[1])[:40] or None
        )
    return HttpResponse(status=204)


@require_GET
def discover_why(request):
    """Why a title is suggested, in a small sheet over the page."""
    content_id = request.GET.get("id", "")
    title = silo_catalog.get(content_id) if content_id else None
    if title is None:
        raise Http404
    return render(
        request,
        "app/components/discover_why.html",
        {"t": title, "why": discover_more.why(request.user, title)},
    )


@require_GET
def discover_why_sentence(request):
    """The Hvorfor sheet's sentence from the language model (empty when it cannot answer)."""
    from app import ai_text

    content_id = request.GET.get("id", "")
    title = silo_catalog.get(content_id) if content_id else None
    if title is None:
        raise Http404
    text = ai_text.why_sentence(
        request.user, title, discover_more.why(request.user, title)
    )
    return render(request, "app/components/ai_text.html", {"text": text, "kind": "why"})


@require_GET
def season_recap(request):
    """ "Hvad skete der sidst?": a recap of the season up to the episode reached."""
    from app import ai_text

    try:
        tmdb_id, season, upto = (
            int(request.GET.get(k, "")) for k in ("tmdb_id", "season", "upto")
        )
    except ValueError:
        raise Http404 from None
    text = ai_text.recap(tmdb_id, season, upto, request.GET.get("title", "")[:200])
    return render(
        request, "app/components/ai_text.html", {"text": text, "kind": "recap"}
    )


@require_POST
def discover_more_like(request):
    """ "Mere af denne slags": take the title as one the user likes (or take it back)."""
    from app import taste_model
    from app.models import TastePick

    args = _media_args(request.POST)
    if args is None:
        return HttpResponseBadRequest()
    media_type, tmdb_id = args
    existing = TastePick.objects.filter(
        user=request.user, media_type=media_type, tmdb_id=tmdb_id
    )
    if existing.exists():
        existing.delete()
        picked = False
    else:
        TastePick.objects.create(
            user=request.user,
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=request.POST.get("title", "")[:500],
        )
        picked = True
    discover.forget_context(request.user)
    taste_model.forget_taste(request.user)
    return render(
        request,
        "app/components/discover_like_button.html",
        {
            "picked": picked,
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "title": request.POST.get("title", ""),
        },
    )


def _quick_context(request, skip, done):
    title = None
    if done < discover_more.QUICK_TEST_SIZE:
        title = discover_more.quick_test_title(request.user, skip)
    return {
        "t": title,
        "skip": skip,
        "done": done,
        "size": discover_more.QUICK_TEST_SIZE,
        "percent": round(done * 100 / discover_more.QUICK_TEST_SIZE),
    }


@require_GET
def discover_quick(request):
    """The quick taste test: one well known title at a time."""
    return render(
        request, "app/components/discover_quick.html", _quick_context(request, [], 0)
    )


@require_POST
def discover_quick_answer(request):
    """An answer in the quick taste test (liked, not for me, not seen); the next title."""
    from app import taste_model
    from app.models import TastePick

    skip = [s for s in request.POST.getlist("skip") if s][:40]
    try:
        done = max(0, int(request.POST.get("done", "0") or 0))
    except ValueError:
        done = 0
    content_id = request.POST.get("id", "")
    answer = request.POST.get("answer", "")
    title = silo_catalog.get(content_id) if content_id else None
    if title is not None:
        skip.append(content_id)
        if answer == "like":
            TastePick.objects.get_or_create(
                user=request.user,
                media_type=title.media_type,
                tmdb_id=title.tmdb_id,
                defaults={"title": title.title[:500]},
            )
        elif answer == "dislike":
            not_interested.mark(
                request.user, title.media_type, title.tmdb_id, title.title, title.image
            )
        if answer in ("like", "dislike"):
            done += 1
            discover.forget_context(request.user)
            taste_model.forget_taste(request.user)
    return render(
        request,
        "app/components/discover_quick.html",
        _quick_context(request, skip, done),
    )


@require_GET
def discover_taste_sheet(request):
    """ "Din smag": the profile, genres never shown and titles hidden."""
    never = set(discover.never_genres(request.user))
    return render(
        request,
        "app/components/discover_taste_sheet.html",
        {
            "taste": discover.taste_profile(request.user),
            "themes": [
                (k, label, recent)
                for k, label, _w, recent in discover_more.user_themes(request.user)[:8]
            ],
            "genres": [
                {"key": k, "label": v[0], "never": k in never}
                for k, v in discover.GENRES.items()
            ],
            "hidden": discover_more.hidden_titles(request.user),
            "welcome": request.GET.get("welcome") == "1",
        },
    )


@require_POST
def discover_never(request):
    """Never show a genre in Opdag (or show it again)."""
    genre = request.POST.get("genre", "")
    never = discover_more.toggle_never(request.user, genre)
    label = discover.GENRES[genre][0] if genre in discover.GENRES else ""
    return render(
        request,
        "app/components/discover_never_chip.html",
        {"g": {"key": genre, "label": label, "never": never}},
    )


@require_POST
def discover_save_filters(request):
    """Keep the current filters under a name, toggle Silo row sync, or forget a saved set."""
    from django.shortcuts import redirect
    from django.urls import reverse

    query = request.POST.get("query", "")
    if request.POST.get("delete"):
        discover_more.delete_filters(request.user, request.POST.get("delete", ""))
        if request.POST.get("redirect") == "1":
            return redirect(reverse("discover"))
        return HttpResponse("")
    if request.POST.get("toggle_silo"):
        discover_more.toggle_saved_silo(
            request.user, request.POST.get("toggle_silo", "")
        )
        return redirect(
            f"{reverse('discover')}?{query}" if query else reverse("discover")
        )
    in_silo = True if request.POST.get("in_silo") == "1" else None
    discover_more.save_filters(
        request.user, request.POST.get("name", ""), query, in_silo=in_silo
    )
    return redirect(f"{reverse('discover')}?{query}" if query else reverse("discover"))


def person_alert_cards(user):
    """New titles in Silo by people the user follows, newest first."""
    from app.models import PersonTitleAlert

    ctx = discover.context(user)
    alerts = list(
        PersonTitleAlert.objects.filter(user=user, dismissed=False).order_by(
            "-created_at"
        )[:20]
    )
    ids = [alert.content_id for alert in alerts]
    by_id = silo_catalog.get_many(ids)
    visible = silo_catalog.visible_among(user, ids)
    cards = []
    for alert in alerts:
        title = by_id.get(alert.content_id)
        if title is None or title.content_id not in visible:
            continue
        if (title.media_type, title.tmdb_id) in ctx.seen:
            continue
        cards.append(
            {"alert": alert, "card": discover.card(title, ctx, extra=alert.person_name)}
        )
    return cards


@require_GET
def discover_surprise(request):
    """One suggestion for tonight, in a box; "En anden" asks again."""
    filters = discover.Filters.from_query(request.GET)
    skip = [s for s in request.GET.getlist("skip") if s][:40]
    pick = discover.surprise(request.user, filters, skip)
    return render(
        request,
        "app/components/discover_surprise.html",
        {
            "pick": pick,
            "filters": filters,
            "skip": [*skip, pick.title.content_id] if pick else skip,
        },
    )


@require_POST
def plan_title(request):
    """Put a title on Planlagt (and Silo's watchlist, through the sync)."""
    args = _media_args(request.POST)
    if args is None:
        return HttpResponseBadRequest()
    media_type, tmdb_id = args
    page = request.POST.get("page")
    template = (
        "app/components/title_plan_button.html"
        if page
        else "app/components/discover_plan_button.html"
    )
    if not discover.plan(request.user, media_type, tmdb_id):
        return render(
            request,
            template,
            {"failed": True, "media_type": media_type, "tmdb_id": tmdb_id},
        )
    discover.forget_context(request.user)
    if page:
        from app.views import _plans_to_silo

        return render(
            request, template, {"planned": True, "silo": _plans_to_silo(request.user)}
        )
    return render(
        request,
        "app/components/discover_plan_button.html",
        {
            "planned": True,
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "big": request.POST.get("big"),
        },
    )


@require_POST
def hide_title(request):
    """Not interested: the card goes, with a way to take it back."""
    args = _media_args(request.POST)
    if args is None:
        return HttpResponseBadRequest()
    media_type, tmdb_id = args
    page_button = request.POST.get("page")
    if request.POST.get("undo"):
        not_interested.unmark(request.user, media_type, tmdb_id)
        if request.POST.get("sheet"):
            return HttpResponse("")
        if page_button:
            return render(
                request,
                "app/components/title_hide_button.html",
                {
                    "hidden": False,
                    "media_type": media_type,
                    "tmdb_id": tmdb_id,
                    "title": request.POST.get("title", ""),
                },
            )
        found = silo_catalog.find(request.user, media_type, tmdb_id)
        if found:
            return render(
                request,
                "app/components/discover_card.html",
                {"c": discover.card(found, discover.context(request.user))},
            )
        return HttpResponse("")
    not_interested.mark(
        request.user,
        media_type,
        tmdb_id,
        request.POST.get("title", ""),
        request.POST.get("image", ""),
    )
    if request.POST.get("quiet"):
        return HttpResponse("")
    if page_button:
        return render(
            request,
            "app/components/title_hide_button.html",
            {
                "hidden": True,
                "media_type": media_type,
                "tmdb_id": tmdb_id,
                "title": request.POST.get("title", ""),
            },
        )
    return render(
        request,
        "app/components/discover_hidden.html",
        {
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "title": request.POST.get("title", ""),
        },
    )


@require_POST
def request_title(request):
    """Ask for a title that is not in Silo yet."""
    from integrations import silo_title

    args = _media_args(request.POST)
    if args is None:
        return HttpResponseBadRequest()
    ok, message = silo_title.make_request(request.user, *args)
    return render(
        request,
        "app/components/discover_request_button.html",
        {"ok": ok, "message": message},
    )


@require_POST
def dismiss_card(request):
    """Close a card of the Opdag page for good (a collection, a person alert)."""
    kind = request.POST.get("kind", "")
    key = request.POST.get("key", "")[:120]
    if kind == "person-alert" and key.isdigit():
        from app.models import PersonTitleAlert

        PersonTitleAlert.objects.filter(user=request.user, id=int(key)).update(
            dismissed=True
        )
    elif kind in ("collection", "finish", "taste") and key:
        HomeDismissal.objects.get_or_create(user=request.user, kind=kind, key=key)
    else:
        return HttpResponseBadRequest()
    return HttpResponse("")


@require_GET
def people_search(request):
    """Find a director or actor by name."""
    return render(
        request,
        "app/components/discover_people_search.html",
        {
            "found": people.search_people(request.GET.get("q", "")),
            "query": request.GET.get("q", ""),
        },
    )


def _book_follows(user):
    """The authors, series and narrators the user follows in SiloBooks, when they use it."""
    from app.models import BookReader
    from integrations import book_home

    if not BookReader.objects.filter(user=user).exists():
        return []
    return book_home.follows(user)


@require_GET
def person_page(request, person_id, slug="-"):  # noqa: ARG001
    """A director's or actor's titles: seen, in Silo, or to ask for."""
    found = people.person(person_id)
    if not found:
        raise Http404
    silo_catalog.ensure(request.user)
    titles = discover.person_titles(request.user, found)
    following = FollowedPerson.objects.filter(
        user=request.user, person_id=str(person_id)
    ).exists()
    groups = []
    for key, rows in (("made", titles["made"]), ("acted", titles["acted"])):
        for row in rows:
            role = _role_label(row["role"]) if key == "made" else row["role"]
            row["caption"] = " · ".join(str(p) for p in (row["year"], role) if p)
        if rows:
            groups.append({"key": key, "rows": rows})
    return render(
        request,
        "app/person.html",
        {
            "person": found,
            "department_label": _department_label(found["department"]),
            "groups": groups,
            "titles": titles,
            "following": following,
            "slug": slugify(found["name"]) or "-",
            "connected": bool(request.user.silo_profile_id),
        },
    )


def _department_label(department):
    return {
        "Acting": _("Skuespiller"),
        "Directing": _("Instruktør"),
        "Writing": _("Manuskriptforfatter"),
        "Production": _("Producer"),
        "Creator": _("Skaber"),
    }.get(department, department)


def _role_label(job):
    return {
        "Director": _("Instruktør"),
        "Screenplay": _("Manuskript"),
        "Writer": _("Manuskript"),
        "Creator": _("Skaber"),
        "Novel": _("Roman"),
    }.get(job, job)


@require_POST
def follow_person(request, person_id):
    """Follow or stop following a person."""
    found = people.person(person_id)
    if not found:
        raise Http404
    existing = FollowedPerson.objects.filter(
        user=request.user, person_id=str(person_id)
    )
    if existing.exists():
        existing.delete()
        following = False
    else:
        FollowedPerson.objects.create(
            user=request.user,
            person_id=str(person_id),
            name=found["name"][:300],
            image=found["image"],
            department=found["department"][:50],
        )
        following = True
    return render(
        request,
        "app/components/person_follow_button.html",
        {"person": found, "following": following},
    )


def media_type_label(media_type):
    """Film or Serie."""
    return _("Film") if media_type == MediaTypes.MOVIE.value else _("Serie")


TASTE_PAGE = 48


def _taste_choices(user, genre):
    """Well known titles from the user's Silo, varied, for the taste picker."""
    picked = set(user.taste_picks.values_list("media_type", "tmdb_id"))
    ctx = discover.context(user)
    where = "t.vote_count >= 300"
    if genre:
        where += " AND t.idx IN (SELECT idx FROM c.title_genres WHERE key = $genre)"
    pool = [
        t
        for t, _m in discover.scored_titles(
            user,
            ctx,
            where,
            {"genre": genre} if genre else None,
            order="t.popularity + t.vote_count / 400 DESC",
            limit=TASTE_PAGE * 12,
        )
    ]
    # Not ten superhero films in a row: at most a few per main genre near the top
    seen_genres, chosen, rest = {}, [], []
    for title in pool:
        main = next(iter(sorted(discover.genre_keys(title))), "")
        if genre or seen_genres.get(main, 0) < 6:
            seen_genres[main] = seen_genres.get(main, 0) + 1
            chosen.append(title)
        else:
            rest.append(title)
        if len(chosen) >= TASTE_PAGE:
            break
    chosen += rest[: TASTE_PAGE - len(chosen)]
    return [
        {
            "title": t,
            "picked": (t.media_type, t.tmdb_id) in picked,
            "seen": (t.media_type, t.tmdb_id) in ctx.seen,
        }
        for t in chosen
    ]


def _tag_choices(user):
    """[{"key", "label", "picked"}] the tags offered in "Din smag", moods first."""
    from integrations import tags as tag_defs

    picked = set(discover.picked_tags(user))
    return [
        {"key": key, "label": tag_defs.TAGS[key]["label"], "picked": key in picked}
        for key in [*tag_defs.MOOD_CHIPS, *tag_defs.THEME_CHIPS]
    ]


@require_POST
def taste_tag(request):
    """Add or take back one picked tag."""
    from app.models import TasteTag
    from integrations import tags as tag_defs

    key = request.POST.get("tag", "")
    if key not in tag_defs.TAGS:
        return HttpResponseBadRequest()
    existing = TasteTag.objects.filter(user=request.user, tag=key)
    if existing.exists():
        existing.delete()
        picked = False
    else:
        TasteTag.objects.create(user=request.user, tag=key)
        picked = True
    discover.forget_context(request.user)
    return render(
        request,
        "app/components/taste_tag.html",
        {"tg": {"key": key, "label": tag_defs.TAGS[key]["label"], "picked": picked}},
    )


@require_GET
def taste_picker(request):
    """Pick titles you like, so Opdag knows your taste from the start."""
    silo_catalog.ensure(request.user)
    genre = request.GET.get("genre", "")
    if genre not in discover.GENRES:
        genre = ""
    from django.utils.http import url_has_allowed_host_and_scheme

    next_url = request.GET.get("next") or ""
    if next_url and not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = ""
    return render(
        request,
        "app/taste_picker.html",
        {
            "choices": _taste_choices(request.user, genre)
            if silo_catalog.has_index(request.user)
            else [],
            "genre": genre,
            "genres": [(key, value[0]) for key, value in discover.GENRES.items()],
            "picked_count": request.user.taste_picks.count(),
            "tag_choices": _tag_choices(request.user),
            "has_index": silo_catalog.has_index(request.user),
            "next_url": next_url,
        },
    )


@require_POST
def taste_pick(request):
    """Add or take back one pick."""
    from app.models import TastePick

    args = _media_args(request.POST)
    if args is None:
        return HttpResponseBadRequest()
    media_type, tmdb_id = args
    existing = TastePick.objects.filter(
        user=request.user, media_type=media_type, tmdb_id=tmdb_id
    )
    if existing.exists():
        existing.delete()
        picked = False
    else:
        TastePick.objects.create(
            user=request.user,
            media_type=media_type,
            tmdb_id=tmdb_id,
            title=request.POST.get("title", "")[:500],
        )
        picked = True
    discover.forget_context(request.user)
    title = silo_catalog.find(request.user, media_type, tmdb_id)
    response = render(
        request,
        "app/components/taste_choice.html",
        {"ch": {"title": title, "picked": picked, "seen": False}} if title else {},
    )
    response["HX-Trigger"] = '{"tastecount": %d}' % request.user.taste_picks.count()  # noqa: UP031
    return response


@require_GET
def title_discovery(request):
    """The title page's Opdag part: the film series, more like it, its makers."""
    args = _media_args(request.GET)
    if args is None:
        return HttpResponseBadRequest()
    media_type, tmdb_id = args
    user = request.user
    from app.providers import services

    try:
        metadata = services.get_media_metadata(media_type, tmdb_id, "tmdb")
    except Exception:  # noqa: BLE001 - the page shows nothing extra then
        logger.info("Title discovery: no TMDB data for %s %s", media_type, tmdb_id)
        return HttpResponse("")
    context = {"media_type": media_type, "tmdb_id": tmdb_id}
    collection_id = request.GET.get("collection", "")
    if media_type == "movie" and collection_id.isdigit():
        context["collection"] = discover.collection_box(user, collection_id, tmdb_id)
    if silo_catalog.has_index(user):
        recommendations = [
            {"media_type": media_type, "media_id": r.get("media_id")}
            for r in (metadata.get("related") or {}).get("recommendations") or []
        ]
        context["more"] = discover.more_like_this(
            user, media_type, tmdb_id, recommendations
        )
        makers = people.title_people(media_type, tmdb_id)["makers"]
        context["makers"] = makers
        context["made_by"] = discover.made_by(user, media_type, tmdb_id, makers)
    else:
        context["makers"] = people.title_people(media_type, tmdb_id)["makers"]
    return render(request, "app/components/title_discovery.html", context)


@require_GET
def home_discover(request):
    """Home's "Til dig" part: did you finish, people you follow, taste picker."""
    from integrations import silo_finish

    user = request.user
    context = {"finish": [], "alerts": [], "taste_nudge": False}
    if silo_catalog.has_index(user):
        context["finish"] = silo_finish.candidates(user)
        context["alerts"] = person_alert_cards(user)[:10]
        context["taste_nudge"] = (
            discover.context(user).weight_total < 3
            and not HomeDismissal.objects.filter(user=user, kind="taste").exists()
        )
    return render(request, "app/components/home_discover.html", context)


@require_POST
def finish_title(request):
    """Answer "did you finish?": yes marks it watched, no stops asking."""
    from integrations import silo_finish

    content_id = request.POST.get("content_id", "")
    if not content_id:
        return HttpResponseBadRequest()
    if request.POST.get("answer") == "yes":
        ok = silo_finish.confirm(request.user, content_id)
        if not ok:
            return HttpResponse(
                f'<p class="text-sm text-amber-300 p-3">{_("Silo svarede ikke. Prøv igen senere.")}</p>',
            )
        discover.forget_context(request.user)
        return HttpResponse(
            f'<p class="text-sm text-emerald-300 p-3">{_("Markeret som set.")}</p>'
        )
    silo_finish.close(request.user, content_id)
    return HttpResponse("")
