import logging
from pathlib import Path
from urllib.parse import urlencode

from django.apps import apps
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import Prefetch, prefetch_related_objects
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from app import config, faq, helpers, history_processor, insights
from app import home as home_helpers
from app import statistics as stats
from app.forms import EpisodeForm, ManualItemForm, get_form_class
from app.models import (
    TV,
    BasicMedia,
    Episode,
    Item,
    MediaTypes,
    Movie,
    Season,
    Sources,
    Status,
    UserMessage,
)
from app.providers import manual, services, tmdb
from app.templatetags import app_tags
from events.models import Event
from integrations import silo_now_playing as now_playing
from users.models import (
    DateFormatChoices,
    HomeSortChoices,
    MediaSortChoices,
    MediaStatusChoices,
    User,
)

logger = logging.getLogger(__name__)


LATEST_TRACKED_LIMIT = 50


@require_GET
def faq_view(request):
    """Explain how SiloTrack and the Silo sync work."""
    return render(request, "app/faq.html", {"sections": faq.sections(request.user)})


@require_GET
def latest_tracked(request):
    """List the user's most recently watched movies and episodes."""
    user = request.user
    movies = (
        Movie.objects.filter(
            user=user,
            status=Status.COMPLETED.value,
            end_date__isnull=False,
        )
        .select_related("item")
        .order_by("-end_date")[:LATEST_TRACKED_LIMIT]
    )
    episodes = (
        Episode.objects.filter(related_season__user=user, end_date__isnull=False)
        .select_related("item")
        .order_by("-end_date")[:LATEST_TRACKED_LIMIT]
    )
    entries = [
        {
            "kind": "movie",
            "item": movie.item,
            "watched_at": movie.end_date,
            "recorded_at": movie.created_at,
        }
        for movie in movies
    ] + [
        {
            "kind": "episode",
            "item": episode.item,
            "watched_at": episode.end_date,
            "recorded_at": episode.created_at,
        }
        for episode in episodes
    ]
    entries.sort(key=lambda entry: entry["watched_at"], reverse=True)
    entries = entries[:LATEST_TRACKED_LIMIT]

    # Episodes show their series' portrait poster instead of the wide still
    show_ids = {e["item"].media_id for e in entries if e["kind"] == "episode"}
    show_posters = {
        (show.source, show.media_id): show.image
        for show in Item.objects.filter(
            media_type=MediaTypes.TV.value,
            media_id__in=show_ids,
        )
    }
    for entry in entries:
        item = entry["item"]
        entry["poster"] = (
            show_posters.get((item.source, item.media_id), item.image)
            if entry["kind"] == "episode"
            else item.image
        )
    return render(
        request,
        "app/latest_tracked.html",
        {"entries": entries, "limit": LATEST_TRACKED_LIMIT},
    )


def _clock(seconds):
    """Format seconds as H:MM:SS, or M:SS under an hour."""
    seconds = int(seconds or 0)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


@require_GET
def silo_continue(request):
    """Render the Home page's 'Continue in Silo' row."""
    cards = now_playing.continue_watching(request.user)
    if not cards:
        return HttpResponse("")
    return render(request, "app/components/silo_continue.html", {"cards": cards})


@require_GET
def silo_now_playing(request):
    """Render the Home page's live Silo playback panel (polled every 15s)."""
    playing = now_playing.now_playing(request.user)
    if not playing:
        return HttpResponse("")
    playing = playing | {
        "position_text": _clock(playing["position"]),
        "duration_text": _clock(playing["duration"]),
    }
    return render(
        request,
        "app/components/silo_now_playing.html",
        {"playing": playing},
    )


# In progress is under each media type in the sidebar; Home shows Planning
HOME_SECTIONS = (Status.PLANNING.value,)


# Bump when the Home rows change shape, so old stored rows are dropped
HOME_CACHE_VERSION = 2  # bump to invalidate cached home recommendations


def home_cache_key(request):
    """Key for the Home rows kept in the browser (static/js/home_cache.js).

    It changes with the user, each login and the language, so stored rows
    never show for someone else, and a new login or language starts clean.
    """
    user = request.user
    login = int(user.last_login.timestamp()) if user.last_login else 0
    return f"{HOME_CACHE_VERSION}-{user.pk}-{login}-{request.LANGUAGE_CODE}"


@require_GET
def home(request):
    """Home: Silo panels that load after the page shows, and Wrapped in season."""
    # New users start by connecting Silo; the guide lives on Integrations.
    if settings.SILO_ONBOARDING and not request.user.silo_profile_id:
        return redirect("integrations")
    if request.headers.get("HX-Request") and request.GET.get("load_media_type"):
        # Older pages still ask Home for more Planlagt items
        return planned(request)
    month = timezone.localdate().month
    from app import wrapped as wrapped_stats

    wrapped_year = wrapped_stats.default_year() if month in (12, 1) else None
    from integrations import silo_catalog

    # Opdag, play buttons and "Til dig" need the user's Silo titles
    silo_catalog.ensure(request.user)
    # Opdag's rows get worked out in the background while Home is read
    from app import tasks

    tasks.ask_warm_discover(request.user)
    return render(
        request,
        "app/home.html",
        {
            "home_cache_key": home_cache_key(request),
            "wrapped_year": wrapped_year,
            "ask_for_email": not request.user.email
            and not request.user.email_prompt_dismissed,
            "show_books": not request.user.books_prompt_done,
        },
    )


@require_POST
def dismiss_email_prompt(request):
    """Close the Home card asking for an email address, for good."""
    request.user.email_prompt_dismissed = True
    request.user.save(update_fields=["email_prompt_dismissed"])
    return HttpResponse("")


@require_POST
def dismiss_books_prompt(request):
    """Close the Home card about SiloBooks, for good."""
    request.user.books_prompt_done = True
    request.user.save(update_fields=["books_prompt_done"])
    return HttpResponse("")


@require_GET
def open_books(request):
    """Go to SiloBooks from the Home card; the card is not shown again."""
    if not request.user.books_prompt_done:
        request.user.books_prompt_done = True
        request.user.save(update_fields=["books_prompt_done"])
    return redirect(settings.BOOKS_URL)


@require_GET
def planned(request):
    """Planlagt: what the user plans to watch, by media type."""
    sort_by = request.user.update_preference("home_sort", request.GET.get("sort"))
    media_type_to_load = request.GET.get("load_media_type")
    section_to_load = request.GET.get("load_status", Status.IN_PROGRESS.value)
    hide_unreleased_param = request.GET.get("hide_unreleased")
    hide_unreleased = request.user.update_preference(
        "home_hide_unreleased",
        None if hide_unreleased_param is None else hide_unreleased_param == "true",
    )
    items_limit = 14

    # If this is an HTMX request to load more items for a specific media type
    if request.headers.get("HX-Request") and media_type_to_load:
        list_by_type = home_helpers.get_home_media_types(
            request,
            sort_by,
            section_to_load,
            items_limit,
            media_type_to_load,
            hide_unreleased=hide_unreleased,
        )
        return render(
            request,
            "app/components/home_grid.html",
            {
                "media_list": list_by_type.get(
                    media_type_to_load,
                    {"items": [], "total": 0},
                ),
                "home_status": section_to_load,
            },
        )

    home_sections = [
        home_helpers.build_home_section(
            section_key,
            home_helpers.get_home_media_types(
                request,
                sort_by,
                section_key,
                items_limit,
                hide_unreleased=hide_unreleased,
            ),
        )
        for section_key in HOME_SECTIONS
    ]

    context = {
        "home_sections": home_sections,
        "current_sort": sort_by,
        "current_sort_label": dict(HomeSortChoices.choices).get(sort_by, sort_by),
        "sort_choices": HomeSortChoices.choices,
        "hide_unreleased": hide_unreleased,
        "items_limit": items_limit,
    }
    return render(request, "app/planned.html", context)


@require_POST
def progress_edit(request, media_type, instance_id):
    """Increase or decrease the progress of a media item from home page."""
    operation = request.POST["operation"]
    hide_unreleased = request.user.home_hide_unreleased
    home_status = request.POST.get("home_status")

    media = helpers.get_owned_media_or_404(
        request, media_type, instance_id, prefetch=True
    )

    if operation == "increase":
        media.increase_progress()
    elif operation == "decrease":
        media.decrease_progress()

    if media_type == MediaTypes.SEASON.value:
        # clear prefetch cache to get the updated episodes
        media.refresh_from_db()
        prefetch_related_objects(
            [media],
            Prefetch(
                "episodes",
                queryset=Episode.objects.select_related("item"),
            ),
            Prefetch(
                "item__event_set",
                queryset=Event.objects.all(),
                to_attr="prefetched_events",
            ),
        )

    if hide_unreleased and home_status == Status.IN_PROGRESS.value:
        if media_type == MediaTypes.SEASON.value:
            BasicMedia.objects.annotate_max_progress([media], media_type)
        BasicMedia.objects._annotate_next_event([media])

        if not home_helpers.is_active_in_progress_media(media):
            response = HttpResponse()
            response["HX-Retarget"] = f"#home-media-{media.item.media_type}-{media.id}"
            response["HX-Reswap"] = "delete"
            return response

    context = {
        "media": media,
        "home_status": home_status,
    }
    return render(
        request,
        "app/components/progress_changer.html",
        context,
    )


@login_not_required
@require_GET
def media_list(request, username, media_type):
    """Return the media list page."""
    target_user = get_object_or_404(User, username=username)

    # if user is looking at own page then update preferences
    if request.user == target_user:
        layout = target_user.update_preference(
            f"{media_type}_layout",
            request.GET.get("layout"),
        )
        sort_filter = target_user.update_preference(
            f"{media_type}_sort",
            request.GET.get("sort"),
        )
        status_filter = target_user.update_preference(
            f"{media_type}_status",
            request.GET.get("status"),
        )
    else:
        # privacy check then media type check
        if target_user.profile_private:
            msg = "User not found"
            raise Http404(msg)

        enabled_media_types = target_user.get_enabled_media_types()
        if not enabled_media_types:
            msg = "User doesn't have any media types enabled"
            raise Http404(msg)

        if media_type not in enabled_media_types:
            return redirect(
                "medialist",
                username=target_user.username,
                media_type=enabled_media_types[0],
            )

        layout = target_user.get_valid_preference(
            f"{media_type}_layout",
            request.GET.get("layout"),
        )
        sort_filter = target_user.get_valid_preference(
            f"{media_type}_sort",
            request.GET.get("sort"),
        )
        status_filter = target_user.get_valid_preference(
            f"{media_type}_status",
            request.GET.get("status"),
        )

    search_query = request.GET.get("search", "")
    page = request.GET.get("page", 1)

    # Prepare status filter for database query
    if not status_filter:
        status_filter = MediaStatusChoices.ALL

    # Get media list with filters applied
    media_queryset = BasicMedia.objects.get_media_list(
        user=target_user,
        media_type=media_type,
        status_filter=status_filter,
        sort_filter=sort_filter,
        search=search_query,
    )

    # Paginate results
    items_per_page = 32
    paginator = Paginator(media_queryset, items_per_page)
    media_page = paginator.get_page(page)

    BasicMedia.objects.annotate_max_progress(
        media_page.object_list,
        media_type,
    )

    context = {
        "media_type": media_type,
        "media_type_plural": app_tags.media_type_readable_plural(media_type).lower(),
        "media_list": media_page,
        "current_layout": layout,
        "layout_class": ".media-grid" if layout == "grid" else "tbody",
        "current_sort": sort_filter,
        "current_status": status_filter,
        "sort_choices": MediaSortChoices.choices,
        "status_choices": MediaStatusChoices.choices,
        "target_user": target_user,
    }

    # Handle HTMX requests for partial updates. Soft-navigation requests (e.g.
    # after saving from an edit modal) need the full page for the body swap.
    if request.headers.get("HX-Request") and not request.headers.get(
        "X-Soft-Navigation"
    ):
        # Filtering from empty list
        if request.headers.get("HX-Target") == "empty_list":
            # If still empty, keep user in the same page
            if not media_page.object_list:
                return HttpResponse(status=204)
            response = HttpResponse()
            response["HX-Redirect"] = reverse(
                "medialist", args=[target_user.username, media_type]
            )
            return response
        if layout == "grid":
            template_name = "app/components/media_grid_items.html"
        else:
            template_name = "app/components/media_table_items.html"
    else:
        template_name = "app/media_list.html"

    return render(request, template_name, context)


DESCRIBED_WORDS = 2  # words from which a search may also describe a plot (Opdag's search), not only name a title
FEW_RESULTS = (
    3  # with fewer name results, a misspelt name is looked for in the catalog too
)


@require_GET
def media_search(request):
    """Return the media search page: everything at once, or one media type (books, games ...)."""
    if request.GET.get("media_type", "all") in ("", "all", "movie,tv"):
        return search_everything(request)
    media_type = request.user.update_preference(
        "last_search_type",
        request.GET["media_type"],
    )
    query = request.GET["q"]
    page = int(request.GET.get("page", 1))
    layout = request.GET.get("layout", "grid")

    # only receives source when searching with secondary source
    source = request.GET.get(
        "source",
        config.get_default_source_name(media_type).value,
    )

    data = services.search(
        media_type,
        query,
        page,
        source,
        show_adult_titles=request.user.show_adult_titles,
    )

    # A misspelt name ("braking bad"): the closest title in the catalog is searched too
    spelled = ""
    if page == 1 and source == "tmdb" and len(data.get("results") or []) < FEW_RESULTS:
        from app import mood_search

        spelled = mood_search.closest_title(query, media_type)
        if spelled:
            more = services.search(
                media_type,
                spelled,
                1,
                source,
                show_adult_titles=request.user.show_adult_titles,
            )
            known = {
                (r.get("media_id"), r.get("media_type"))
                for r in data.get("results") or []
            }
            extra = [
                r
                for r in more.get("results") or []
                if (r.get("media_id"), r.get("media_type")) not in known
            ]
            if extra:
                data = {**more, "results": extra + list(data.get("results") or [])}
            else:
                spelled = ""

    # Enrich search results with user tracking data
    if data.get("results"):
        data["results"] = helpers.enrich_items_with_user_data(
            request, data["results"], "search"
        )

    context = {
        "data": data,
        "source": source,
        "media_type": media_type,
        "layout": layout,
        # A description, not a name ("filmen hvor en mand er strandet på Mars"): plots too
        "described": page == 1 and len(query.split()) >= DESCRIBED_WORDS,
        "spelled": spelled,
    }

    return render(request, "app/search.html", context)


def search_everything(request):
    """Films, series and people in one list as TMDB ranks them; the page filters by kind."""
    from app import search_all

    query = request.GET.get("q", "")
    raw_page = request.GET.get("page", "1")
    page = max(1, min(50, int(raw_page))) if raw_page.isdigit() else 1
    adult = request.user.show_adult_titles
    data = search_all.search(query, page, adult=adult)
    results = list(data["results"])
    spelled = ""
    titles = [r for r in results if r["kind"] != "person"]
    if page == 1 and len(titles) < FEW_RESULTS:
        from app import mood_search

        spelled = next(
            filter(
                None,
                (mood_search.closest_title(query, kind) for kind in ("tv", "movie")),
            ),
            "",
        )
        if spelled:
            more = [
                r
                for r in search_all.search(spelled, 1, adult=adult)["results"]
                if r not in results
            ]
            results = more + results if more else results
            spelled = spelled if more else ""
    results = search_all.with_silo(results)
    # The user's own status on the film and series cards
    for kind in ("movie", "tv"):
        mine = [r for r in results if r["kind"] == kind]
        enriched = {
            id(e["item"]): e
            for e in helpers.enrich_items_with_user_data(request, mine, "search")
        }
        for result in mine:
            entry = enriched.get(id(result))
            result["media"] = entry["media"] if entry else None
    counts = search_all.counts(results)
    other_types = [
        t
        for t in request.user.get_enabled_media_types()
        if t
        not in (MediaTypes.MOVIE.value, MediaTypes.TV.value, MediaTypes.SEASON.value)
    ]
    return render(
        request,
        "app/search_all.html",
        {
            "query": query,
            "results": results,
            "kinds": [
                ("all", _("Alle"), counts["all"]),
                ("movie", _("Film"), counts["movie"]),
                ("tv", _("Serier"), counts["tv"]),
                ("person", _("Personer"), counts["person"]),
            ],
            "page": page,
            "total_pages": min(data["total_pages"], 50),
            "spelled": spelled,
            "described": page == 1
            and (len(query.split()) >= DESCRIBED_WORDS or not titles),
            "other_types": other_types,
        },
    )


@require_GET
def search_suggest(request):
    """The box's suggestions while typing."""
    from app import search_all

    query = request.GET.get("q", "")
    return render(
        request,
        "app/components/search_suggest.html",
        {
            "query": query,
            "results": search_all.suggest(query, adult=request.user.show_adult_titles),
        },
    )


def _in_danish(metadata, source, media_type, media_id):
    """On a Danish page: TMDB's Danish plot text, and the Danish title of a Danish film or series."""
    from users.models import SiloTitle

    if (
        source != "tmdb"
        or media_type not in ("movie", "tv")
        or not translation.get_language().startswith("da")
    ):
        return metadata
    found = (
        SiloTitle.objects.filter(media_type=media_type, tmdb_id=str(media_id))
        .values_list("title_da", "overview_da", "original_language", "overview_ai")
        .first()
    )
    if not found:
        return metadata
    title_da, overview_da, language, overview_ai = found
    overview_da = overview_da or overview_ai  # TMDB's Danish text, else ours
    metadata = dict(metadata)
    if overview_da:
        metadata["synopsis"] = overview_da
    if title_da and language == "da":
        metadata["title"] = title_da
    return metadata


@require_GET
def media_details(request, source, media_type, media_id, title):  # noqa: ARG001 title for URL
    """Return the details page for a media item."""
    media_metadata = _in_danish(
        services.get_media_metadata(media_type, media_id, source),
        source,
        media_type,
        media_id,
    )
    user_medias = BasicMedia.objects.filter_media_prefetch(
        request.user,
        media_id,
        media_type,
        source,
    )
    current_instance = user_medias[0] if user_medias else None

    if current_instance is not None:
        helpers.refresh_item_image_if_missing(
            current_instance.item, media_metadata.get("image")
        )

    # Enrich related items with user tracking data
    if media_metadata.get("related"):
        for section_name, related_items in media_metadata["related"].items():
            if related_items:
                media_metadata["related"][section_name] = (
                    helpers.enrich_items_with_user_data(
                        request, related_items, section_name
                    )
                )

    # Film series get Opdag's collection box (with what was seen) instead
    collection_id = ""
    if media_type == MediaTypes.MOVIE.value and source == Sources.TMDB.value:
        collection_id = media_metadata.get("collection_id") or ""
        if not collection_id:
            from integrations import silo_catalog

            indexed = silo_catalog.lookup("movie", media_id)
            collection_id = indexed.collection_id if indexed else ""
        if collection_id and media_metadata.get("related"):
            media_metadata["related"] = {
                name: items
                for name, items in media_metadata["related"].items()
                if name == "recommendations"
            }

    backdrop = ""
    if (
        media_type in (MediaTypes.MOVIE.value, MediaTypes.TV.value)
        and source == Sources.TMDB.value
    ):
        backdrop = media_metadata.get("backdrop") or ""
        indexed = None
        if request.user.silo_profile_id or not backdrop:
            from integrations import silo_catalog

            indexed = silo_catalog.lookup(media_type, media_id)
            backdrop = backdrop or (indexed.backdrop if indexed else "")
        if indexed is not None:
            from app import impressions

            impressions.opened(
                request.user, indexed.content_id
            )  # Opdag offers it afresh
        if request.user.silo_profile_id and media_metadata.get("related"):
            # "Mere som denne i din Silo" shows these, and only what can be watched
            media_metadata["related"] = {
                name: items
                for name, items in media_metadata["related"].items()
                if name != "recommendations"
            }

    if media_type in ["tv", "movie"]:
        watch_providers = tmdb.filter_providers(
            media_metadata.get("providers"), request.user.watch_provider_region
        )
    else:
        watch_providers = None

    context = {
        "media": media_metadata,
        "media_type": media_type,
        "user_medias": user_medias,
        "current_instance": current_instance,
        "watch_providers": watch_providers,
        "watch_provider_region": request.user.watch_provider_region,
        "collection_id": collection_id,
        "backdrop": backdrop,
    }
    if (
        media_type in (MediaTypes.MOVIE.value, MediaTypes.TV.value)
        and source == Sources.TMDB.value
    ):
        from app import not_interested

        context["not_interested"] = (media_type, str(media_id)) in not_interested.keys(
            request.user
        )
        context["other_scores"] = _other_scores(media_type, media_id)
        # "Husk i Silo": shown until the title is tracked; done when it is planned
        status = current_instance.status if user_medias else None
        if status in (None, Status.PLANNING.value):
            context["plan_button"] = {
                "planned": status == Status.PLANNING.value,
                "silo": _plans_to_silo(request.user),
            }
    return render(request, "app/media_details.html", context)


OTHER_SCORES_MIN_VOTES = 10  # fewer, and a rating says little


def _other_scores(media_type, media_id):
    """[{"source", "score", "count"}] Trakt's and MovieLens' ratings (out of 10), when known."""
    from integrations import catalog_store

    store = catalog_store.get()
    if store is None:
        return []
    try:
        rows = store.rows(
            "SELECT trakt_rating, trakt_votes, ml_rating, ml_votes FROM c.titles WHERE mkey = $mkey",
            {"mkey": f"{media_type}:{media_id}"},
        )
    except Exception:  # noqa: BLE001 - a catalog file from before MovieLens
        return []
    if not rows:
        return []
    trakt_rating, trakt_votes, ml_rating, ml_votes = rows[0]
    found = []
    for source, score, count in (
        ("Trakt", trakt_rating, trakt_votes),
        ("MovieLens", ml_rating, ml_votes),
    ):
        if score and (count or 0) >= OTHER_SCORES_MIN_VOTES:
            found.append({"source": source, "score": round(score, 1), "count": count})
    return found


def _plans_to_silo(user):
    """Whether something put on Planlagt also lands on the huskeliste in Silo."""
    return bool(user.silo_api_key and user.silo_profile_id and user.silo_sync_watchlist)


@require_GET
def season_details(request, source, media_id, title, season_number):  # noqa: ARG001 For URL
    """Return the details page for a season."""
    tv_with_seasons_metadata = services.get_media_metadata(
        "tv_with_seasons",
        media_id,
        source,
        [season_number],
    )
    season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]

    user_medias = BasicMedia.objects.filter_media_prefetch(
        request.user,
        media_id,
        MediaTypes.SEASON.value,
        source,
        season_number=season_number,
    )

    current_instance = user_medias[0] if user_medias else None
    episodes_in_db = current_instance.episodes.all() if current_instance else []

    if current_instance is not None:
        helpers.refresh_item_image_if_missing(
            current_instance.item, season_metadata.get("image")
        )

    if source == Sources.MANUAL.value:
        season_metadata["episodes"] = manual.process_episodes(
            season_metadata,
            episodes_in_db,
        )
    else:
        season_metadata["episodes"] = tmdb.process_episodes(
            season_metadata,
            episodes_in_db,
        )

    # Enrich related items with user tracking data
    if season_metadata.get("related"):
        for section_name, related_items in season_metadata["related"].items():
            if related_items:
                season_metadata["related"][section_name] = (
                    helpers.enrich_items_with_user_data(
                        request,
                        related_items,
                        section_name,
                    )
                )

    context = {
        "media": season_metadata,
        "tv": tv_with_seasons_metadata,
        "media_type": MediaTypes.SEASON.value,
        "user_medias": user_medias,
        "current_instance": current_instance,
        "watch_providers": tmdb.filter_providers(
            season_metadata.get("providers"), request.user.watch_provider_region
        ),
        "watch_provider_region": request.user.watch_provider_region,
    }
    return render(request, "app/media_details.html", context)


@require_POST
def update_media_score(request, media_type, instance_id):
    """Update the user's score for a media item."""
    import math

    media = helpers.get_owned_media_or_404(request, media_type, instance_id)

    try:
        score = float(request.POST.get("score"))
    except (TypeError, ValueError):
        return JsonResponse({"success": False, "error": "Invalid score"}, status=400)
    if not math.isfinite(score) or score < 0 or score > 10:
        return JsonResponse(
            {"success": False, "error": "Score must be between 0 and 10"}, status=400
        )
    media.score = score
    media.save()
    logger.info(
        "%s score updated to %s",
        media,
        score,
    )

    return JsonResponse(
        {
            "success": True,
            "score": score,
        },
    )


def _safe_next_url(request, fallback="/"):
    from django.utils.http import url_has_allowed_host_and_scheme

    candidate = request.POST.get("next") or ""
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback


@require_POST
def sync_metadata(request, source, media_type, media_id, season_number=None):
    """Refresh the metadata for a media item."""
    if source == Sources.MANUAL.value:
        msg = _("Manual items cannot be synced.")
        messages.error(request, msg)
        return HttpResponse(
            msg,
            status=400,
            headers={"HX-Redirect": _safe_next_url(request, "/")},
        )

    cache_key = f"{source}_{media_type}_{media_id}"
    if media_type == MediaTypes.SEASON.value:
        cache_key += f"_{season_number}"

    ttl = cache.ttl(cache_key)
    logger.debug("%s - Cache TTL for: %s", cache_key, ttl)

    if ttl is not None and ttl > (settings.CACHE_TIMEOUT - 3):
        msg = _("The data was recently synced, please wait a few seconds.")
        messages.error(request, msg)
        logger.error(msg)
    else:
        deleted = cache.delete(cache_key)
        logger.debug("%s - Old cache deleted: %s", cache_key, deleted)

        metadata = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )
        item, _created = Item.objects.update_or_create(
            media_id=media_id,
            source=source,
            media_type=media_type,
            season_number=season_number,
            defaults={
                "title": metadata["title"],
                "image": metadata["image"],
            },
        )
        title = metadata["title"]
        if season_number:
            title += f" - Season {season_number}"

        if media_type == MediaTypes.SEASON.value:
            metadata["episodes"] = tmdb.process_episodes(
                metadata,
                [],
            )

            # Create a dictionary of existing episodes keyed by episode number
            existing_episodes = {
                ep.episode_number: ep
                for ep in Item.objects.filter(
                    source=source,
                    media_type=MediaTypes.EPISODE.value,
                    media_id=media_id,
                    season_number=season_number,
                )
            }

            episodes_to_update = []
            episode_count = 0

            for episode_data in metadata["episodes"]:
                episode_number = episode_data["episode_number"]
                if episode_number in existing_episodes:
                    episode_item = existing_episodes[episode_number]
                    episode_item.title = metadata["title"]
                    episode_item.image = episode_data["image"]
                    episodes_to_update.append(episode_item)
                    episode_count += 1

            logger.info(
                "Found %s existing episodes to update for %s",
                episode_count,
                title,
            )

            if episodes_to_update:
                updated_count = Item.objects.bulk_update(
                    episodes_to_update,
                    ["title", "image"],
                    batch_size=100,
                )
                logger.info(
                    "Successfully updated %s episodes for %s",
                    updated_count,
                    title,
                )

        item.fetch_releases(delay=False)

        msg = _("%(title)s was synced to %(source)s successfully.") % (
            {"title": title, "source": Sources(source).label}
        )
        messages.success(request, msg)

    if request.headers.get("HX-Request"):
        return HttpResponse(
            status=204,
            headers={
                "HX-Redirect": _safe_next_url(request, "/"),
            },
        )
    return helpers.redirect_back(request)


@require_GET
def track_modal(
    request,
    source,
    media_type,
    media_id,
    season_number=None,
):
    """Return the tracking form for a media item."""
    instance_id = request.GET.get("instance_id")
    if instance_id:
        media = BasicMedia.objects.get_media(
            request.user,
            media_type,
            instance_id,
        )
    elif request.GET.get("is_create"):
        media = None
    else:
        # no specific instance, try to find the first one
        user_medias = BasicMedia.objects.filter_media(
            request.user,
            media_id,
            media_type,
            source,
            season_number=season_number,
        )
        media = user_medias.first()
        if media:
            instance_id = media.id

    initial_data = {
        "media_id": media_id,
        "source": source,
        "media_type": media_type,
        "season_number": season_number,
        "instance_id": instance_id,
    }

    if media:
        title = media.item
        if media_type == MediaTypes.GAME.value:
            initial_data["progress"] = helpers.minutes_to_hhmm(media.progress)
    else:
        title = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )["title"]
        if media_type == MediaTypes.SEASON.value:
            title += f" S{season_number}"

    form = get_form_class(media_type)(instance=media, initial=initial_data)

    return render(
        request,
        "app/components/fill_track.html",
        {
            "title": title,
            "form": form,
            "media": media,
            "return_url": request.GET["return_url"],
        },
    )


@require_POST
def media_save(request):
    """Save or update media data to the database."""
    media_id = request.POST.get("media_id", "")
    source = request.POST.get("source", "")
    media_type = request.POST.get("media_type", "")
    if media_type not in MediaTypes.values:
        return HttpResponse("Invalid media type", status=400)
    season_number = request.POST.get("season_number")
    instance_id = request.POST.get("instance_id")

    if instance_id:
        instance = helpers.get_owned_media_or_404(request, media_type, instance_id)
    else:
        metadata = services.get_media_metadata(
            media_type,
            media_id,
            source,
            [season_number],
        )
        item, _created = Item.objects.get_or_create(
            media_id=media_id,
            source=source,
            media_type=media_type,
            season_number=season_number,
            defaults={
                "title": metadata["title"],
                "image": metadata["image"],
            },
        )
        model = apps.get_model(app_label="app", model_name=media_type)
        instance = model(item=item, user=request.user)

    # Validate the form and save the instance if it's valid
    form_class = get_form_class(media_type)
    form = form_class(request.POST, instance=instance)
    if form.is_valid():
        form.save()
        logger.info("%s saved successfully.", form.instance)
    else:
        logger.error(form.errors.as_json())
        helpers.form_error_messages(form, request)

    return helpers.redirect_back(request)


@require_POST
def media_delete(request):
    """Delete media data from the database."""
    instance_id = request.POST.get("instance_id", "")
    media_type = request.POST.get("media_type", "")
    if media_type not in MediaTypes.values:
        return HttpResponse("Invalid media type", status=400)
    media = helpers.get_owned_media_or_404(request, media_type, instance_id)
    media.delete()
    logger.info("%s deleted successfully.", media)

    return helpers.redirect_back(request)


@require_POST
def mark_user_messages_shown(request):
    """Mark all unseen persistent messages for the user as shown."""
    message_ids = [
        int(message_id)
        for message_id in request.POST.getlist("message_ids")
        if message_id.isdigit()
    ]
    if not message_ids:
        return HttpResponse(status=204)

    UserMessage.objects.filter(
        id__in=message_ids,
        user=request.user,
        shown_at__isnull=True,
    ).update(shown_at=timezone.now())
    return HttpResponse(status=204)


@require_POST
def episode_save(request):
    """Handle the creation, deletion, and updating of episodes for a season."""
    media_id = request.POST["media_id"]
    season_number = int(request.POST["season_number"])
    episode_number = int(request.POST["episode_number"])
    source = request.POST["source"]

    form = EpisodeForm(request.POST)
    if not form.is_valid():
        logger.error("Form validation failed: %s", form.errors)
        return HttpResponseBadRequest(_("Invalid form data"))

    try:
        related_season = Season.objects.get(
            item__media_id=media_id,
            item__source=source,
            item__season_number=season_number,
            item__episode_number=None,
            user=request.user,
        )
    except Season.DoesNotExist:
        tv_with_seasons_metadata = services.get_media_metadata(
            "tv_with_seasons",
            media_id,
            source,
            [season_number],
        )
        season_metadata = tv_with_seasons_metadata[f"season/{season_number}"]

        item, _created = Item.objects.get_or_create(
            media_id=media_id,
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            season_number=season_number,
            defaults={
                "title": tv_with_seasons_metadata["title"],
                "image": season_metadata["image"],
            },
        )
        related_season = Season.objects.create(
            item=item,
            user=request.user,
            score=None,
            status=Status.IN_PROGRESS.value,
            notes="",
        )

        logger.info("%s did not exist, it was created successfully.", related_season)

    related_season.watch(
        episode_number,
        form.cleaned_data["end_date"],
        form.cleaned_data["notes"],
    )

    return helpers.redirect_back(request)


@require_http_methods(["GET", "POST"])
def create_entry(request):
    """Return the form for manually adding media items."""
    if request.method == "GET":
        media_types = MediaTypes.values
        return render(request, "app/create_entry.html", {"media_types": media_types})

    # Process the form submission
    form = ManualItemForm(request.POST, user=request.user)
    if not form.is_valid():
        # Handle form validation errors
        logger.error(form.errors.as_json())
        helpers.form_error_messages(form, request)
        return redirect("create_entry")

    # Try to save the item
    try:
        item = form.save()
    except IntegrityError:
        # Handle duplicate item
        media_name = form.cleaned_data["title"]
        if form.cleaned_data.get("season_number"):
            media_name += " - " + _("Season %(season_number)s") % {
                "season_number": form.cleaned_data["season_number"]
            }
        if form.cleaned_data.get("episode_number"):
            media_name += " - " + _("Episode %(episode_number)s") % {
                "episode_number": form.cleaned_data["episode_number"]
            }

        logger.exception("%s already exists in the database.", media_name)
        messages.error(
            request,
            _("%(media_name)s already exists in the database.")
            % {"media_name": media_name},
        )
        return redirect("create_entry")

    # Prepare and validate the media form
    updated_request = request.POST.copy()
    updated_request.update({"source": item.source, "media_id": item.media_id})
    media_form = get_form_class(item.media_type)(updated_request)

    if not media_form.is_valid():
        # Handle media form validation errors
        logger.error(media_form.errors.as_json())
        helpers.form_error_messages(media_form, request)

        # Delete the item since the media creation failed
        item.delete()
        logger.info("%s was deleted due to media form validation failure", item)
        return redirect("create_entry")

    # Save the media instance
    media_form.instance.user = request.user
    media_form.instance.item = item

    # Handle relationships based on media type
    if item.media_type == MediaTypes.SEASON.value:
        media_form.instance.related_tv = form.cleaned_data["parent_tv"]
    elif item.media_type == MediaTypes.EPISODE.value:
        media_form.instance.related_season = form.cleaned_data["parent_season"]

    media_form.save()

    # Success message
    msg = _("%(item)s added successfully.") % {"item": item}
    messages.success(request, msg)
    logger.info(msg)

    return redirect("create_entry")


@require_GET
def search_parent_tv(request):
    """Return the search results for parent TV shows."""
    query = request.GET.get("q", "").strip()

    if len(query) <= 1:
        return render(request, "app/components/search_parent_tv.html")

    logger.debug(
        "%s - Searching for TV shows with query: %s",
        request.user.username,
        query,
    )

    parent_tvs = TV.objects.filter(
        user=request.user,
        item__source=Sources.MANUAL.value,
        item__media_type=MediaTypes.TV.value,
        item__title__icontains=query,
    )[:5]

    return render(
        request,
        "app/components/search_parent_tv.html",
        {"results": parent_tvs, "query": query},
    )


@require_GET
def search_parent_season(request):
    """Return the search results for parent seasons."""
    query = request.GET.get("q", "").strip()

    if len(query) <= 1:
        return render(request, "app/components/search_parent_tv.html")

    logger.debug(
        "%s - Searching for seasons with query: %s",
        request.user.username,
        query,
    )

    parent_seasons = Season.objects.filter(
        user=request.user,
        item__source=Sources.MANUAL.value,
        item__media_type=MediaTypes.SEASON.value,
        item__title__icontains=query,
    )[:5]

    return render(
        request,
        "app/components/search_parent_season.html",
        {"results": parent_seasons, "query": query},
    )


@require_GET
def history_modal(
    request,
    source,
    media_type,
    media_id,
    season_number=None,
    episode_number=None,
):
    """Return the history page for a media item."""
    user_medias = BasicMedia.objects.filter_media(
        request.user,
        media_id,
        media_type,
        source,
        season_number=season_number,
        episode_number=episode_number,
    )

    total_medias = user_medias.count()
    timeline_entries = []
    for index, media in enumerate(user_medias, start=1):
        if history := media.history.all():
            media_entry_number = total_medias - index + 1
            timeline_entries.extend(
                history_processor.process_history_entries(
                    history,
                    media_type,
                    media_entry_number,
                    request.user,
                ),
            )
    return render(
        request,
        "app/components/fill_history.html",
        {
            "media_type": media_type,
            "timeline": timeline_entries,
            "total_medias": total_medias,
            "return_url": request.GET["return_url"],
        },
    )


@require_http_methods(["DELETE"])
def delete_history_record(request, media_type, history_id):
    """Delete a specific history record."""
    if media_type.lower() not in MediaTypes.values:
        return HttpResponse(_("Invalid media type"), status=400)
    try:
        historical_model = apps.get_model(
            app_label="app",
            model_name=f"historical{media_type.lower()}",
        )
    except LookupError:
        return HttpResponse(_("Invalid media type"), status=400)
    try:
        historical_model.objects.get(
            history_id=history_id,
            history_user=request.user,
        ).delete()

        logger.info(
            "Deleted history record %s",
            str(history_id),
        )

        # Return empty 200 response - the element will be removed by HTMX
        return HttpResponse()

    except historical_model.DoesNotExist:
        logger.exception(
            "History record %s not found for user %s",
            str(history_id),
            str(request.user),
        )
        return HttpResponse(_("Record not found"), status=404)


def _statistics_context(request):
    """The numbers on the Statistik page (kept for a while by stats_cache)."""
    start_date, end_date = stats.parse_activity_date_range(request)

    # Get all user media data in a single operation
    user_media, media_count = stats.get_user_media(
        request.user,
        start_date,
        end_date,
    )

    # Calculate all statistics from the retrieved data
    media_type_distribution = stats.get_media_type_distribution(
        media_count,
    )
    score_distribution, top_rated = stats.get_score_distribution(user_media)
    status_distribution = stats.get_status_distribution(user_media)
    status_pie_chart_data = stats.get_status_pie_chart_data(
        status_distribution,
    )
    consumption_stats = stats.get_consumption_stats(user_media, media_count)

    total = media_count["total"]
    in_progress_count = stats.get_status_total(
        status_distribution,
        Status.IN_PROGRESS.value,
    )
    rated_percent = (
        round(score_distribution["total_scored"] / total * 100) if total else None
    )

    return {
        "start_date": start_date,
        "end_date": end_date,
        "media_count": media_count,
        "media_type_distribution": media_type_distribution,
        "score_distribution": score_distribution,
        "top_rated": top_rated,
        "status_distribution": status_distribution,
        "status_pie_chart_data": status_pie_chart_data,
        "consumption_stats": consumption_stats,
        "in_progress_count": in_progress_count,
        "rated_percent": rated_percent,
        "insights": insights.build(request.user, start_date, end_date),
    }


@require_GET
def statistics(request):
    """Return the statistics page."""
    from app import stats_cache

    key = stats_cache.key(request.user, request.GET.urlencode())
    context = cache.get(key)
    if context is None:
        context = _statistics_context(request)
        cache.set(key, context, stats_cache.STATS_SECONDS)
    context = {**context, "date_format_values": DateFormatChoices.values}
    return render(request, "app/statistics.html", context)


@require_GET
def journal(request):
    """Return the journal page: a global feed of the user's tracking activity."""
    start_date, end_date = stats.parse_activity_date_range(request)

    items_per_page = 20
    # Keyset pagination: the cursor points just past the previous page's last
    # row, so each request reads at most one page per media type regardless of
    # scroll depth (never re-scanning everything above the current page).
    cursor = history_processor.parse_journal_cursor(request)
    page_rows, has_next = history_processor.get_journal_page(
        request.user,
        start_date,
        end_date,
        limit=items_per_page,
        cursor=cursor,
    )
    entries = history_processor.build_journal_entries(page_rows, request.user)
    journal_days = history_processor.build_journal_days(entries, request.user)

    # Preserve the active date range when the feed paginates via HTMX.
    date_params = {
        key: request.GET[key]
        for key in ("start-date", "end-date")
        if key in request.GET
    }

    # Cursor for the next page: the last row rendered on this one.
    next_params = dict(date_params)
    if page_rows:
        last_date, last_type, last_id = page_rows[-1]
        next_params["cursor_date"] = last_date.isoformat()
        next_params["cursor_type"] = last_type
        next_params["cursor_id"] = last_id

    prev_day = request.GET.get("last_day", "")

    context = {
        "entries": entries,
        "journal_days": journal_days,
        # The previous page's last day, so a day split across pages isn't
        # relabelled; the last day on this page, forwarded to the next page.
        # Falls back to prev_day when this page rendered no days, so a day that
        # spans an all-filtered page isn't shown twice.
        "prev_day": prev_day,
        "last_day": journal_days[-1]["day_iso"] if journal_days else prev_day,
        "has_next": has_next,
        "next_query": urlencode(next_params),
        "filter_query": urlencode(date_params),
        "start_date": start_date,
        "end_date": end_date,
    }

    # The activity dashboard only appears on the full page, so skip its queries
    # on the HTMX partial requests that load additional feed pages. Soft
    # navigations (body swaps) still need the full page.
    if request.headers.get("HX-Request") and not request.headers.get(
        "X-Soft-Navigation"
    ):
        return render(request, "app/components/journal_items.html", context)

    context.update(
        {
            "activity_data": stats.get_activity_data(
                request.user,
                start_date,
                end_date,
            ),
            "activity_total": history_processor.get_journal_count(
                request.user,
                start_date,
                end_date,
            ),
            "date_format_values": DateFormatChoices.values,
        },
    )
    return render(request, "app/journal.html", context)


@login_not_required
@require_GET
def web_manifest(_request):
    """The app manifest, with its own type and a short cache.

    As a static file it was cached for 30 days, so phones that had seen the
    old Yamtrack manifest kept installing the app under that name.
    """
    manifest_path = Path(settings.STATICFILES_DIRS[0]) / "favicon" / "site.webmanifest"
    response = HttpResponse(
        manifest_path.read_text(encoding="utf-8"),
        content_type="application/manifest+json",
    )
    response["Cache-Control"] = "public, max-age=3600"
    return response


@login_not_required
@require_GET
def service_worker(request):  # noqa: ARG001
    """Serve the service worker file."""
    sw_path = Path(settings.STATICFILES_DIRS[0]) / "js" / "serviceworker.js"
    with sw_path.open() as f:
        response = HttpResponse(f.read(), content_type="application/javascript")
        response["Service-Worker-Allowed"] = "/"
        return response


@require_GET
def wrapped(request, year=None):
    """SiloTrack Wrapped: the user's year in films and series."""
    from app import wrapped as wrapped_stats

    years = wrapped_stats.years_with_history(request.user)
    year = year or wrapped_stats.default_year()
    data = wrapped_stats.build(request.user, year)
    return render(
        request,
        "app/wrapped.html",
        {
            "w": data,
            "years": years,
            "year": year,
            "books": _book_year(request.user, year),
        },
    )


def _book_year(user, year):
    """The user's year in SiloBooks, with hours worked out; None without it."""
    from integrations import book_home

    found = book_home.year(user, year)
    if not found:
        return None
    try:
        found = dict(found)
        found["listen_hours"] = round((found.get("minutes_listened") or 0) / 60)
        found["read_hours"] = round((found.get("minutes_read") or 0) / 60)
        found["books_finished"] = int(found.get("books_finished") or 0)
    except (TypeError, ValueError):
        return None
    return found


@require_GET
def home_upcoming(request):
    """Home row: episodes of followed series airing in the next weeks."""
    from app import upcoming

    return render(
        request,
        "app/components/home_upcoming.html",
        {"cards": upcoming.upcoming(request.user)},
    )


@require_GET
def home_milestone(request):
    """Home card: a milestone just reached; empty when there is none."""
    from app import home_cards

    return render(
        request,
        "app/components/home_milestone.html",
        {"milestone": home_cards.milestone(request.user)},
    )


@require_POST
def dismiss_milestone(request):
    """Close the milestone card; it comes back only for the next milestone."""
    from app import home_cards

    home_cards.dismiss_milestones(request.user)
    return HttpResponse("")


@require_GET
def home_stalled(request):
    """Home card: series in progress that nobody has watched in months."""
    from app import home_cards

    return render(
        request,
        "app/components/home_stalled.html",
        {
            "rows": home_cards.stalled(request.user),
            "actions": home_cards.STALLED_ACTIONS,
        },
    )


@require_POST
def stalled_action(request, tv_id):
    """Continue, pause, drop or put off a stalled series."""
    from app import home_cards

    tv = get_object_or_404(TV, id=tv_id, user=request.user)
    action = request.POST.get("action")
    if action == "pause":
        tv.status = Status.PAUSED.value
        tv.save()
    elif action == "drop":
        tv.status = Status.DROPPED.value
        tv.save()
    else:
        # Continue, or not now: leave it off the card for a while
        home_cards.snooze(request.user, tv.id)
    if action == "continue":
        response = HttpResponse("")
        response["HX-Redirect"] = reverse(
            "media_details",
            args=[
                tv.item.source,
                MediaTypes.TV.value,
                tv.item.media_id,
                slugify(tv.item.title) or "-",
            ],
        )
        return response
    return render(
        request,
        "app/components/home_stalled.html",
        {
            "rows": home_cards.stalled(request.user),
            "actions": home_cards.STALLED_ACTIONS,
        },
    )


@require_GET
def home_books(request):
    """Home row "Lyt eller læs": books for the user from SiloBooks."""
    from integrations import book_home, tasks

    user = request.user
    if book_home.row_is_stale(user) and not cache.get(f"bookhome:queued:{user.id}"):
        # Made in the background; the next visit shows it
        cache.set(f"bookhome:queued:{user.id}", 1, 60 * 10)
        tasks.books_home_row_one.delay(user.id)
    return render(
        request,
        "app/components/home_books.html",
        {"books": book_home.row(user), "books_url": settings.BOOKS_URL},
    )
