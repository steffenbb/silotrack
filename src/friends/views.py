"""Pages and actions for friends and recommendations."""

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.html import escape
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from app.models import MediaTypes
from friends import services
from friends.models import Friendship, Recommendation
from lists.models import CustomList, CustomListItem
from users import push

RECOMMEND_TYPES = (MediaTypes.MOVIE.value, MediaTypes.TV.value, MediaTypes.ANIME.value)
HOME_RECOMMENDATIONS = 12
LIST_SHOWN = 200


@require_GET
def friends_view(request):
    """The Venner page: friends, requests and finding people."""
    query = request.GET.get("q", "")
    return render(
        request,
        "friends/friends.html",
        {
            "friends": services.friends_of(request.user),
            "incoming": services.incoming(request.user),
            "outgoing": services.outgoing(request.user),
            "query": query,
            "results": services.search(request.user, query),
            "search_min": services.SEARCH_MIN,
        },
    )


@require_POST
def send_request(request, user_id):
    """Ask a user to be friends."""
    other = get_object_or_404(get_user_model(), id=user_id, is_active=True)
    friendship = services.send_request(request.user, other)
    if friendship is not None and friendship.status == Friendship.Status.ACCEPTED:
        messages.success(
            request,
            _("Du og %(name)s er nu venner.") % {"name": services.display_name(other)},
        )
    elif friendship is not None:
        messages.success(
            request, _("Anmodning sendt til %(name)s.") % {"name": other.username}
        )
    from django.utils.http import url_has_allowed_host_and_scheme

    next_url = request.POST.get("next") or ""
    if not next_url or not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("friends")
    return redirect(next_url)


@require_POST
def answer_request(request, friendship_id):
    """Accept or decline a request sent to the user."""
    friendship = get_object_or_404(
        Friendship,
        id=friendship_id,
        to_user=request.user,
        status=Friendship.Status.PENDING,
    )
    if request.POST.get("action") == "accept":
        services.accept(request.user, friendship)
    if request.POST.get("action") == "accept" and not request.headers.get("HX-Request"):
        messages.success(
            request,
            _("Du og %(name)s er nu venner.")
            % {"name": services.display_name(friendship.from_user)},
        )
    if request.POST.get("action") != "accept":
        services.decline(request.user, friendship)
    if request.headers.get("HX-Request"):
        # The Home card: a short answer in its place
        if friendship.status == Friendship.Status.ACCEPTED:
            name = services.display_name(friendship.from_user)
            url = reverse("friend_page", args=[friendship.from_user.username])
            return HttpResponse(
                f'<p class="rounded-lg bg-[#2a2f35] p-4 text-sm" style="color:#34d399;">'
                f"✓ Du og {escape(name)} er nu venner. "
                f'<a href="{url}" class="underline">Se {escape(name)}s side</a></p>',
            )
        return HttpResponse("")
    from django.utils.http import url_has_allowed_host_and_scheme

    next_url = request.POST.get("next") or ""
    if not next_url or not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("friends")
    return redirect(next_url)


@require_POST
def remove_friend(request, user_id):
    """End a friendship, or take back a request."""
    other = get_object_or_404(get_user_model(), id=user_id)
    if services.remove(request.user, other):
        messages.info(request, f"{other.username} er fjernet.")
    return redirect(reverse("friends"))


@require_POST
def toggle_sharing(request):
    """Turn showing one's activity to friends on or off."""
    request.user.share_with_friends = request.POST.get("share") == "on"
    request.user.save(update_fields=["share_with_friends"])
    return redirect(reverse("friends"))


@require_GET
def friend_page(request, username):
    """A friend's page: what they watch and rate, and shared lists."""
    friend = get_object_or_404(get_user_model(), username=username)
    if not services.are_friends(request.user, friend):
        messages.error(request, "Du kan kun se sider for dine venner.")
        return redirect(reverse("friends"))
    return render(
        request,
        "friends/friend_page.html",
        services.friend_page(request.user, friend),
    )


@require_POST
def create_list_with(request, username):
    """Create a list with a friend as collaborator, and open it."""
    friend = get_object_or_404(get_user_model(), username=username)
    if not services.are_friends(request.user, friend):
        return HttpResponseBadRequest()
    name = request.POST.get("name", "").strip()[:255] or (
        _("%(me)s og %(friend)s")
        % {
            "me": services.display_name(request.user),
            "friend": services.display_name(friend),
        }
    )
    custom_list = CustomList.objects.create(name=name, owner=request.user)
    custom_list.collaborators.add(friend)
    messages.success(
        request,
        _("Listen er lavet, og %(name)s kan også redigere den.")
        % {"name": services.display_name(friend)},
    )
    return redirect(reverse("list_detail", args=[custom_list.id]))


def _title_args(data):
    media_type = data.get("media_type", "")
    media_id = data.get("media_id", "")
    source = data.get("source", "")
    if media_type not in RECOMMEND_TYPES or not media_id or not source:
        return None
    return media_type, media_id, source


@require_GET
def title_panel(request):
    """The title page's friends box: what friends think, and recommending."""
    args = _title_args(request.GET)
    if args is None:
        return HttpResponseBadRequest()
    friends = list(services.friends_of(request.user))
    if not friends:
        return HttpResponse("")
    media_type, media_id, source = args
    return render(
        request,
        "friends/title_panel.html",
        {
            "friends": friends,
            "activity": services.friends_on_title(
                request.user, media_type, media_id, source
            ),
            "media_type": media_type,
            "media_id": media_id,
            "source": source,
        },
    )


@require_POST
def recommend(request):
    """Recommend a title to the friends picked."""
    args = _title_args(request.POST)
    if args is None:
        return HttpResponseBadRequest()
    friend_ids = {friend.id for friend in services.friends_of(request.user)} & {
        int(value) for value in request.POST.getlist("friends") if value.isdigit()
    }
    if not friend_ids:
        return render(
            request,
            "friends/recommend_result.html",
            {"error": _("Vælg mindst én ven.")},
        )
    item = services.item_for(*args)
    note = request.POST.get("note", "").strip()[:200]
    name = services.display_name(request.user)
    sent = []
    for friend in get_user_model().objects.filter(id__in=friend_ids):
        recommendation, created = Recommendation.objects.get_or_create(
            from_user=request.user,
            to_user=friend,
            item=item,
            defaults={"note": note},
        )
        if not created:
            # Recommended again: bring it back to the top of their Home
            recommendation.note = note or recommendation.note
            recommendation.created_at = timezone.now()
            recommendation.dismissed_at = None
            recommendation.save(update_fields=["note", "created_at", "dismissed_at"])
        with translation.override(friend.ui_language):
            push.notify(
                friend,
                "friends",
                _("%(name)s anbefaler %(title)s") % {"name": name, "title": item.title},
                note or _("Se den på din startside i SiloTrack."),
                reverse("home"),
            )
        sent.append(services.display_name(friend))
    return render(
        request, "friends/recommend_result.html", {"sent": sent, "title": item.title}
    )


def _book_links(user, recommendations):
    """{item id: SiloBooks page} for recommended books, when the user has the book app."""
    from django.conf import settings

    from app.models import BookLink, BookReader

    books = [r.item_id for r in recommendations if r.item.media_type == "book"]
    if not books or not BookReader.objects.filter(user=user).exists():
        return {}
    return {
        item_id: f"{settings.BOOKS_URL}/book/{book_id}"
        for item_id, book_id in BookLink.objects.filter(item_id__in=books).values_list(
            "item_id", "book_id"
        )
    }


@require_GET
def home_recommendations(request):
    """Home row: titles friends recommended, not yet dismissed."""
    recommendations = list(
        Recommendation.objects.filter(
            to_user=request.user, dismissed_at__isnull=True
        ).select_related("from_user", "item")[:HOME_RECOMMENDATIONS],
    )
    book_links = _book_links(request.user, recommendations)
    cards = [
        {
            "id": recommendation.id,
            "title": recommendation.item.title,
            "image": recommendation.item.image,
            "url": services.title_url(recommendation.item),
            "by": services.display_name(recommendation.from_user),
            "note": recommendation.note,
            "book_url": book_links.get(recommendation.item_id),
        }
        for recommendation in recommendations
    ]
    return render(request, "friends/home_recommendations.html", {"cards": cards})


@require_GET
def home_friends_watched(request):
    """Home row: what friends who share their activity watched lately."""
    since = timezone.now() - timedelta(days=services.FRIENDS_WATCHED_DAYS)
    return render(
        request,
        "friends/home_friends_watched.html",
        {"rows": services.friends_watched(request.user, since)},
    )


@require_POST
def dismiss_recommendation(request, recommendation_id):
    """Take a recommendation off Home."""
    Recommendation.objects.filter(id=recommendation_id, to_user=request.user).update(
        dismissed_at=timezone.now(),
    )
    return HttpResponse("")


@require_GET
def home_requests(request):
    """Home card: friend requests waiting for an answer."""
    return render(
        request,
        "friends/home_requests.html",
        {"incoming": services.incoming(request.user)[:5]},
    )


@require_GET
def requests_badge(request):
    """The sidebar's count of unanswered friend requests."""
    return HttpResponse(services.requests_badge_html(request.user))


@require_GET
def friend_list_view(request, username, list_id):
    """A friend's list, read only; lists the user is on open as usual."""
    friend = get_object_or_404(get_user_model(), username=username)
    custom_list = get_object_or_404(
        CustomList.objects.select_related("owner").prefetch_related("collaborators"),
        id=list_id,
    )
    if custom_list.user_can_view(request.user):
        return redirect(reverse("list_detail", args=[custom_list.id]))
    on_list = (
        custom_list.owner_id == friend.id or friend in custom_list.collaborators.all()
    )
    if not on_list or not services.can_see_list(request.user, custom_list):
        messages.error(request, _("Den liste kan du ikke se."))
        return redirect(reverse("friends"))
    entries = (
        CustomListItem.objects.filter(custom_list=custom_list)
        .select_related("item")
        .order_by("-date_added")[:LIST_SHOWN]
    )
    cards = [
        {
            "title": entry.item.title,
            "image": entry.item.image,
            "url": services.title_url(entry.item),
            "kind": "film"
            if entry.item.media_type == MediaTypes.MOVIE.value
            else "serie",
        }
        for entry in entries
    ]
    return render(
        request,
        "friends/friend_list.html",
        {
            "friend": friend,
            "name": services.display_name(friend),
            "custom_list": custom_list,
            "cards": cards,
            "total": custom_list.items.count(),
        },
    )
