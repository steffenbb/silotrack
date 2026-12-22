"""Friends: asking, accepting, and what friends can see of each other."""

import logging

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import pgettext_lazy

from app.models import TV, Anime, Episode, Item, MediaTypes, Movie, Status, UserMessage
from friends.models import Friendship
from users import push

logger = logging.getLogger(__name__)

# Media that friends see on each other's pages and on title pages
TITLE_MODELS = {
    MediaTypes.MOVIE.value: Movie,
    MediaTypes.TV.value: TV,
    MediaTypes.ANIME.value: Anime,
}
SEARCH_MIN = 2
SEARCH_LIMIT = 10


def friends_of(user):
    """The users who are friends with `user`, by name."""
    accepted = Friendship.objects.filter(status=Friendship.Status.ACCEPTED)
    ids = set(
        accepted.filter(from_user=user).values_list("to_user_id", flat=True),
    ) | set(accepted.filter(to_user=user).values_list("from_user_id", flat=True))
    return get_user_model().objects.filter(id__in=ids).order_by("username")


def are_friends(user, other):
    """Whether the two users are friends."""
    friendship = Friendship.between(user, other)
    return friendship is not None and friendship.status == Friendship.Status.ACCEPTED


def incoming(user):
    """Requests waiting for `user` to answer, newest first."""
    return (
        Friendship.objects.filter(to_user=user, status=Friendship.Status.PENDING)
        .select_related("from_user")
        .order_by("-created_at")
    )


def outgoing(user):
    """Requests `user` sent that are not answered yet."""
    return (
        Friendship.objects.filter(from_user=user, status=Friendship.Status.PENDING)
        .select_related("to_user")
        .order_by("-created_at")
    )


def search(user, query):
    """Users whose username contains the query, with how each stands to `user`."""
    query = (query or "").strip()
    if len(query) < SEARCH_MIN:
        return []
    found = list(
        get_user_model()
        .objects.filter(username__icontains=query, is_active=True)
        .exclude(id=user.id)
        .order_by("username")[:SEARCH_LIMIT],
    )
    if not found:
        return []
    other_ids = [other.id for other in found]
    relations = {}
    for friendship in Friendship.objects.filter(
        Q(from_user=user, to_user_id__in=other_ids)
        | Q(from_user_id__in=other_ids, to_user=user),
    ):
        other_id = (
            friendship.to_user_id
            if friendship.from_user_id == user.id
            else friendship.from_user_id
        )
        relations[other_id] = friendship
    results = []
    for other in found:
        friendship = relations.get(other.id)
        if friendship is None:
            state = "none"
        elif friendship.status == Friendship.Status.ACCEPTED:
            state = "friends"
        elif friendship.from_user_id == user.id:
            state = "sent"
        else:
            state = "received"
        results.append({"user": other, "state": state, "friendship": friendship})
    return results


def display_name(user):
    """How a user is named to friends: the Silo profile name, else the username."""
    return user.silo_profile_name or user.username


def send_request(user, other):
    """Ask `other` to be friends; accept at once if they already asked.

    Returns the friendship, or None when there is nothing to do.
    """
    if other.id == user.id:
        return None
    existing = Friendship.between(user, other)
    if existing is not None:
        if (
            existing.status == Friendship.Status.PENDING
            and existing.to_user_id == user.id
        ):
            return accept(user, existing)
        return existing
    friendship = Friendship.objects.create(from_user=user, to_user=other)
    name = display_name(user)
    with translation.override(other.ui_language):
        UserMessage.objects.create(
            user=other,
            message=_("%(name)s vil gerne være venner med dig. Svar under Venner.")
            % {"name": name},
        )
        push.notify(
            other,
            "friends",
            _("Ny venneanmodning"),
            _("%(name)s vil gerne være venner med dig på SiloTrack.") % {"name": name},
            reverse("friends"),
        )
    if other.email:
        from friends import tasks

        transaction.on_commit(lambda: tasks.mail_friend_request.delay(friendship.id))
    return friendship


def accept(user, friendship):
    """Accept a request sent to `user`."""
    if (
        friendship.to_user_id != user.id
        or friendship.status != Friendship.Status.PENDING
    ):
        return None
    friendship.status = Friendship.Status.ACCEPTED
    friendship.accepted_at = timezone.now()
    friendship.save(update_fields=["status", "accepted_at"])
    name = display_name(user)
    with translation.override(friendship.from_user.ui_language):
        UserMessage.objects.create(
            user=friendship.from_user,
            message=_("%(name)s har sagt ja. I er nu venner på SiloTrack.")
            % {"name": name},
        )
        push.notify(
            friendship.from_user,
            "friends",
            _("I er nu venner"),
            _("%(name)s har sagt ja til din venneanmodning.") % {"name": name},
            reverse("friend_page", args=[user.username]),
        )
    return friendship


def decline(user, friendship):
    """Say no to a request, without telling the one who asked."""
    if (
        friendship.to_user_id == user.id
        and friendship.status == Friendship.Status.PENDING
    ):
        friendship.delete()
        return True
    return False


def remove(user, other):
    """End a friendship, or take back a request `user` sent."""
    friendship = Friendship.between(user, other)
    if friendship is None:
        return False
    if (
        friendship.status == Friendship.Status.PENDING
        and friendship.from_user_id != user.id
    ):
        return False
    friendship.delete()
    return True


# What friends see -----------------------------------------------------------


def title_url(item):
    from django.utils.text import slugify

    return reverse(
        "media_details",
        args=[item.source, item.media_type, item.media_id, slugify(item.title) or "-"],
    )


def _card(media, **extra):
    item = media.item
    return {
        "title": item.title,
        "image": item.image,
        "url": title_url(item),
        "score": media.score,
        "kind": pgettext_lazy("media kind", "film")
        if item.media_type == MediaTypes.MOVIE.value
        else pgettext_lazy("media kind", "serie"),
        **extra,
    }


def _titles(user, **filters):
    """The user's movies, series and anime matching filters, newest change first."""
    rows = []
    for model in TITLE_MODELS.values():
        rows.extend(model.objects.filter(user=user, **filters).select_related("item"))
    return rows


def _key(media):
    return (media.item.media_type, media.item.media_id)


RATINGS_SHOWN = 30
RECENT_SHOWN = 10
ROW_SHOWN = 12


def friend_page(viewer, friend):
    """What `viewer` sees on a friend's page.

    Each person's titles are read once (one query per kind of media) and
    everything else is worked out from those, so the page stays quick
    however much the two have tracked.
    """
    shares = friend.share_with_friends
    page = {
        "friend": friend,
        "name": display_name(friend),
        "shares": shares,
        "lists": friend_lists(viewer, friend),
    }
    if not shares:
        return page

    from app import home_cards

    titles = _titles(friend)
    mine = _titles(viewer)
    rated = [media for media in titles if media.score is not None]
    completed = [media for media in titles if media.status == Status.COMPLETED.value]
    counts = {
        "films": sum(
            1 for media in completed if media.item.media_type == MediaTypes.MOVIE.value
        ),
        "series": sum(
            1 for media in completed if media.item.media_type != MediaTypes.MOVIE.value
        ),
        "episodes": Episode.objects.filter(related_season__user=friend).count(),
        "rated": len(rated),
        "average": (sum(float(media.score) for media in rated) / len(rated))
        if rated
        else None,
    }
    page["counts"] = counts
    page["badges"] = home_cards.badges(
        friend,
        {
            "films": counts["films"],
            "episodes": counts["episodes"],
            "series": counts["series"],
        },
    )

    watching = [media for media in titles if media.status == Status.IN_PROGRESS.value]
    watching.sort(key=lambda media: media.created_at, reverse=True)
    page["watching"] = [_card(media) for media in watching[:ROW_SHOWN]]
    page["recent"] = _recent(friend, RECENT_SHOWN)

    rated.sort(key=lambda media: (-media.score, media.item.title.lower()))
    page["ratings"] = [_card(media) for media in rated[:RATINGS_SHOWN]]

    # Titles both have on their Planlagt list: ideas for watching together
    planned = {
        _key(media): media for media in titles if media.status == Status.PLANNING.value
    }
    page["both_planned"] = [
        _card(planned[_key(media)])
        for media in mine
        if media.status == Status.PLANNING.value and _key(media) in planned
    ][:ROW_SHOWN]
    page["taste"] = _taste(mine, rated)
    return page


def _recent(friend, limit=RECENT_SHOWN):
    """The friend's latest finished movies and watched episodes, one per title."""
    entries = []
    for movie in (
        Movie.objects.filter(user=friend, end_date__isnull=False)
        .select_related("item")
        .order_by("-end_date")[:limit]
    ):
        entries.append((movie.end_date, ("movie", movie.item.media_id), _card(movie)))
    for episode in (
        Episode.objects.filter(related_season__user=friend, end_date__isnull=False)
        .select_related("item", "related_season__related_tv__item")
        .order_by("-end_date")[: limit * 5]
    ):
        tv = episode.related_season.related_tv
        entries.append(
            (
                episode.end_date,
                ("tv", tv.item.media_id),
                _card(
                    tv,
                    episode=f"S{episode.item.season_number} E{episode.item.episode_number}",
                ),
            ),
        )
    entries.sort(key=lambda entry: entry[0], reverse=True)
    seen, cards = set(), []
    for _when, key, card in entries:
        if key in seen:
            continue
        seen.add(key)
        cards.append(card)
        if len(cards) >= limit:
            break
    return cards


def _taste(mine, theirs_rated):
    """How alike two people rate the titles both rated, 0-100, or None."""
    my_scores = {
        _key(media): float(media.score) for media in mine if media.score is not None
    }
    pairs = [
        (my_scores[_key(media)], float(media.score))
        for media in theirs_rated
        if _key(media) in my_scores
    ]
    if len(pairs) < 3:
        return None
    # Average difference on the 0-10 scale, turned into a percentage
    difference = sum(abs(a - b) for a, b in pairs) / len(pairs)
    return {"percent": round(100 - difference * 10), "common": len(pairs)}


def taste_match(user, friend):
    """How alike two users rate the titles they have both rated, 0-100, or None."""
    return _taste(
        _titles(user), [media for media in _titles(friend) if media.score is not None]
    )


def friend_lists(viewer, friend):
    """The friend's lists, shared ones first, each marked whether the viewer is on it.

    Lists the two share are always shown; the friend's other lists only
    when the friend shares their activity.
    """
    from django.db.models import Count

    from lists.models import CustomList

    lists = (
        CustomList.objects.filter(Q(owner=friend) | Q(collaborators=friend))
        .select_related("owner")
        .prefetch_related("collaborators")
        .annotate(count=Count("items", distinct=True))
        .distinct()
    )
    result = []
    for custom_list in lists:
        members = {member.id for member in custom_list.collaborators.all()} | {
            custom_list.owner_id
        }
        shared = viewer.id in members
        if not shared and (
            custom_list.owner_id != friend.id or not friend.share_with_friends
        ):
            continue
        result.append(
            {
                "list": custom_list,
                "shared": shared,
                "mine": custom_list.owner_id == viewer.id,
                "count": custom_list.count,
            },
        )
    result.sort(key=lambda entry: (not entry["shared"], entry["list"].name.lower()))
    return result


def can_see_list(viewer, custom_list):
    """Whether a friend may look at someone's list (read only)."""
    if custom_list.user_can_view(viewer):
        return True
    owner = custom_list.owner
    return owner.share_with_friends and are_friends(viewer, owner)


def friends_on_title(user, media_type, media_id, source):
    """What the user's friends have done with a title, for its page."""
    model = TITLE_MODELS.get(media_type)
    if model is None:
        return []
    friends = [friend for friend in friends_of(user) if friend.share_with_friends]
    if not friends:
        return []
    rows = (
        model.objects.filter(
            user__in=friends,
            item__media_id=media_id,
            item__source=source,
            item__media_type=media_type,
        )
        .select_related("user")
        .order_by("user__username", "-created_at")
    )
    labels = {
        Status.COMPLETED.value: _("har set den"),
        Status.IN_PROGRESS.value: _("ser den nu"),
        Status.PLANNING.value: _("vil se den"),
        Status.PAUSED.value: _("har sat den på pause"),
        Status.DROPPED.value: _("stoppede med den"),
    }
    seen, result = set(), []
    for media in rows:
        if media.user_id in seen:
            continue
        seen.add(media.user_id)
        result.append(
            {
                "name": display_name(media.user),
                "username": media.user.username,
                "score": media.score,
                "status": labels.get(media.status, ""),
            },
        )
    return result


def item_for(media_type, media_id, source):
    """The Item for a title, made from its metadata when nobody tracks it yet."""
    item = Item.objects.filter(
        media_type=media_type,
        media_id=media_id,
        source=source,
        season_number__isnull=True,
        episode_number__isnull=True,
    ).first()
    if item is not None:
        return item
    from app.providers import services

    metadata = services.get_media_metadata(media_type, media_id, source)
    item, _created = Item.objects.get_or_create(
        media_type=media_type,
        media_id=media_id,
        source=source,
        season_number=None,
        episode_number=None,
        defaults={
            "title": metadata.get("title") or "",
            "image": metadata.get("image") or "",
        },
    )
    return item


# What friends watched, for Home and the weekly mail ----------------------------

FRIENDS_WATCHED_DAYS = 14
FRIENDS_WATCHED_SHOWN = 15


def names_line(names):
    """ "Anna", "Anna og Bo", or "Anna og 2 andre" in the active language."""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return _("%(first)s og %(second)s") % {"first": names[0], "second": names[1]}
    return _("%(first)s og %(count)s andre") % {
        "first": names[0],
        "count": len(names) - 1,
    }


def friends_watched(user, start, end=None, limit=FRIENDS_WATCHED_SHOWN):
    """Titles the user's friends watched between start and end, newest first.

    Only friends who show their activity count. Each title once, with who
    watched it: [{item, url, names, who, episodes, when}]. Two queries in all.
    """
    friends = {
        friend.id: friend for friend in friends_of(user) if friend.share_with_friends
    }
    if not friends:
        return []
    when_range = {"end_date__gte": start}
    if end is not None:
        when_range["end_date__lt"] = end
    titles = {}

    def add(item, friend_id, when, episodes=0):
        entry = titles.setdefault(
            item.id,
            {"item": item, "who": {}, "episodes": 0, "when": when},
        )
        entry["who"].setdefault(friend_id, when)
        entry["who"][friend_id] = max(entry["who"][friend_id], when)
        entry["episodes"] += episodes
        entry["when"] = max(entry["when"], when)

    for movie in Movie.objects.filter(user_id__in=friends, **when_range).select_related(
        "item"
    ):
        add(movie.item, movie.user_id, movie.end_date)
    for episode in Episode.objects.filter(
        related_season__user_id__in=friends,
        **when_range,
    ).select_related("related_season__related_tv__item"):
        tv = episode.related_season.related_tv
        add(tv.item, tv.user_id, episode.end_date, episodes=1)

    rows = sorted(titles.values(), key=lambda entry: entry["when"], reverse=True)[
        :limit
    ]
    for row in rows:
        order = sorted(
            row["who"], key=lambda friend_id: row["who"][friend_id], reverse=True
        )
        row["names"] = [display_name(friends[friend_id]) for friend_id in order]
        row["who"] = names_line(row["names"])
        row["url"] = title_url(row["item"])
    return rows


def requests_badge_html(user):
    """The sidebar's count of unanswered friend requests, or "" for none."""
    from django.utils.html import format_html

    count = incoming(user).count()
    if not count:
        return ""
    return format_html(
        '<span class="text-xs font-semibold text-white rounded-full" '
        'style="background:#6366f1;padding:1px 7px;">{}</span>',
        count,
    )
