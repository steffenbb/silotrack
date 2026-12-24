"""Syncing watch history between Silo and SiloTrack.

Three flows share this module:

- Live events: the Silo bridge relays each user's Silo realtime events to
  SiloTrack, and process_event records what they describe.
- Import from Silo: copies the profile's finished movies and episodes into
  SiloTrack with the time Silo recorded them. The same code, run every
  few minutes from the last sync point, catches anything the bridge missed.
- Export to Silo: marks what is watched here as watched in Silo.

Watches are recorded through the media-server webhook processors, so anime
mapping, TMDB matching and rewatch handling behave as they do for Jellyfin.
"""

import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime

import app
from app.models import MediaTypes, Sources, Status
from integrations import silo, silo_server
from integrations.webhooks import anime_mappings
from integrations.webhooks.base import BaseWebhookProcessor
from users.models import SiloUnmatched

logger = logging.getLogger(__name__)

# Two records of the same item closer together than this are one watch.
DUPLICATE_WINDOW_SECONDS = 15 * 60
# Silo's playback history can report a finish for the same play again on every
# sync while it runs (every 15 minutes), so a title finished again sooner than
# it could be watched again is the same viewing: a film within 4 hours, an
# episode within 2.
REPEAT_WINDOW_SECONDS = {"movie": 4 * 60 * 60, "episode": 2 * 60 * 60}

# Pause between writes to Silo during an export, to stay gentle on the server.
EXPORT_WRITE_PAUSE_SECONDS = 0.05

# A run renews its lock while it works; a dead worker's lock expires after this
LOCK_TIMEOUT_SECONDS = 10 * 60
PROGRESS_INTERVAL_SECONDS = 3
# How long a finished import stays visible on the Integrations page
FINISHED_PROGRESS_SECONDS = 60

# Titles "Import to Silo" marked are remembered this long, so the ongoing sync
# does not record Silo's resulting "finished now" as a rewatch
EXPORT_ECHO_SECONDS = 2 * 24 * 60 * 60


@dataclass(frozen=True)
class SiloWatchTarget:
    """A Silo movie or episode, with the IDs needed to match it here."""

    content_id: str
    kind: str  # "movie" or "episode"
    title: str
    tmdb_id: str | None = None  # the movie's, or the episode's own
    imdb_id: str | None = None
    tvdb_id: str | None = None  # the episode's own TVDB ID
    series_tmdb_id: str | None = None
    series_tvdb_id: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    series_title: str = (
        ""  # the series' own title (an episode's title has "S01E02" on it)
    )
    year: int | None = None  # the film's or series' year, to look it up by title


def resolve(client, content_id):
    """Return the SiloWatchTarget for a movie or episode, or None for others."""
    item = client.item(content_id)
    kind = item.get("type")
    if kind == "movie":
        return SiloWatchTarget(
            content_id=content_id,
            kind="movie",
            title=item.get("title") or content_id,
            tmdb_id=item.get("tmdb_id"),
            imdb_id=item.get("imdb_id"),
            year=_year(item),
        )
    if kind == "episode":
        series = client.item(item["series_id"]) if item.get("series_id") else {}
        return SiloWatchTarget(
            content_id=content_id,
            kind="episode",
            title=(
                f"{item.get('series_title') or series.get('title')} "
                f"S{item.get('season_number') or 0:02d}"
                f"E{item.get('episode_number') or 0:02d}"
            ),
            tmdb_id=item.get("tmdb_id"),
            imdb_id=item.get("imdb_id"),
            tvdb_id=item.get("tvdb_id"),
            series_tmdb_id=series.get("tmdb_id"),
            series_tvdb_id=series.get("tvdb_id"),
            season_number=item.get("season_number"),
            episode_number=item.get("episode_number"),
            series_title=item.get("series_title") or series.get("title") or "",
            year=_year(series),
        )
    return None


def _year(item):
    """The year of a Silo catalog item, or None."""
    for key in ("year", "release_date", "first_air_date", "premiere_date"):
        value = str(item.get(key) or "")[:4]
        if value.isdigit():
            return int(value)
    return None


def _normal(text):
    """A title made comparable: lower case, letters and digits only."""
    return "".join(c for c in (text or "").casefold() if c.isalnum())


def search_match(media_type, title, year=None):
    """TMDB's id of the one title with exactly this name (and year, give or take one), or None.

    The last way to match a Silo title that came without TMDB, IMDb or TVDB
    ids: only an unambiguous hit counts, never a guess among several.
    """
    from app.providers import services, tmdb

    wanted = _normal(title)
    if not wanted:
        return None
    try:
        results = tmdb.search(media_type, title, 1)
    except services.ProviderAPIError:
        return None
    found = [
        r for r in results.get("results") or [] if _normal(r.get("title")) == wanted
    ]
    if year:
        near = [
            r
            for r in found
            if str(r.get("release_year") or "").isdigit()
            and abs(int(r["release_year"]) - year) <= 1
        ]
        found = near or ([] if len(found) > 1 else found)
    return str(found[0]["media_id"]) if len(found) == 1 else None


def expand(client, content_id):
    """Return the playable movie and episode IDs a content ID stands for.

    Marking a season or series watched in Silo sends one event for it, so it
    is expanded to its episodes here.
    """
    item = client.item(content_id)
    kind = item.get("type")
    if kind in ("movie", "episode"):
        return [content_id]
    if kind == "season":
        episodes = client.season_episodes(item["series_id"], item["season_number"])
        return [episode["content_id"] for episode in episodes]
    if kind == "series":
        ids = []
        for season in client.seasons(content_id):
            episodes = client.season_episodes(content_id, season["season_number"])
            ids.extend(episode["content_id"] for episode in episodes)
        return ids
    return []


FIRST_YEAR_SEASON = 1900


def special_on_tmdb(media_id, episode_number):
    """Whether TMDB has this episode among the series' specials (season 0).

    What TMDB has is kept a day, so a series' fifty extras ask it once.
    """
    from app.providers import services, tmdb

    key = f"tmdb-specials-{media_id}"
    numbers = cache.get(key)
    if numbers is None:
        try:
            season = tmdb.tv_with_seasons(media_id, [0]).get("season/0") or {}
            numbers = [e.get("episode_number") for e in season.get("episodes") or []]
        except services.ProviderAPIError as error:
            if error.status_code != 404:
                raise
            numbers = []  # no specials on TMDB at all
        cache.set(key, numbers, 24 * 60 * 60)
    return episode_number in numbers


def year_season(media_id, season_number):
    """TMDB's season number for a season Silo numbers by its year.

    Some libraries (TVDB's order) number yearly shows like Operation X by
    year: S2023E4. TMDB numbers them 1, 2, 3; the season that first aired in
    that year is the one meant. Other numbers are returned unchanged.
    """
    if season_number is None or season_number < FIRST_YEAR_SEASON:
        return season_number
    try:
        seasons = app.providers.tmdb.tv(media_id)["related"]["seasons"]
    except Exception:  # noqa: BLE001 - the normal path reports the error
        return season_number
    if any(season["season_number"] == season_number for season in seasons):
        return season_number
    for season in seasons:
        aired = str(season.get("first_air_date") or "")[:4]
        if season["season_number"] > 0 and aired == str(season_number):
            return season["season_number"]
    return season_number


class SiloWatchProcessor(BaseWebhookProcessor):
    """Records Silo watches with the webhook processors' matching and storage.

    The payload is this module's own dict:
        played: the item was finished
        unplayed: the item was marked unwatched
        watched_at: when Silo recorded it
        only_if_unwatched: skip items that already have any watch here
        in_progress: started but not finished in Silo (played is False):
            the title becomes "In progress" here, but only when that adds
            something (not tracked yet, or not finished)
    """

    def __init__(self):
        """Start with no outcome."""
        self.outcome = None

    def record(self, user, target, payload):
        """Record a watch (or unwatch) of the target and return the outcome.

        The outcome is "recorded", "skipped" (already here) or "unmatched".
        """
        self.outcome = "unmatched"
        if target.kind == "movie":
            ids = {"tmdb_id": target.tmdb_id, "imdb_id": target.imdb_id}
            if not any(ids.values()):
                # No ids from Silo: its name (and year) on TMDB, when only one title has it
                ids["tmdb_id"] = search_match("movie", target.title, target.year)
            if any(ids.values()):
                self._process_movie(payload | {"target": target}, user, ids)
        else:
            self._process_silo_episode(user, target, payload | {"target": target})
        return self.outcome

    def _process_silo_episode(self, user, target, payload):
        if user.anime_enabled and target.series_tvdb_id:
            mapping_data = anime_mappings.fetch_mapping_data()
            mal_id, mal_episode = anime_mappings.get_mal_id_from_tvdb(
                mapping_data,
                target.series_tvdb_id,
                target.season_number,
                target.episode_number,
            )
            if mal_id:
                self._handle_anime(mal_id, mal_episode, payload, user)
                return

        # Silo numbers episodes the way its library is set up (often TVDB
        # order); TMDB finds the episode by its own IDs in TMDB numbering.
        for external_id, source in (
            (target.tvdb_id, "tvdb_id"),
            (target.imdb_id, "imdb_id"),
        ):
            media_id, season, episode = self._find_tv_media_id(external_id, source)
            if media_id:
                self._handle_tv_episode(media_id, season, episode, payload, user)
                return

        series_tmdb_id = target.series_tmdb_id
        if (
            not series_tmdb_id
            and target.series_title
            and target.season_number is not None
        ):
            series_tmdb_id = search_match("tv", target.series_title, target.year)
        if series_tmdb_id and target.season_number is not None:
            self._handle_tv_episode(
                series_tmdb_id,
                target.season_number,
                target.episode_number,
                payload,
                user,
            )

    # Payload accessors used by the webhook mixins

    def _is_played(self, payload):
        return payload["played"]

    def _is_unplayed(self, payload):
        return payload.get("unplayed", False)

    def _watch_time(self, payload):
        return payload["watched_at"].replace(second=0, microsecond=0)

    def _get_media_title(self, payload):
        return payload["target"].title

    def _get_season_number(self, payload):
        return payload["target"].season_number

    def _get_episode_number(self, payload):
        return payload["target"].episode_number

    # Duplicate checks before the mixins write anything

    def _is_duplicate(self, end_dates, payload):
        if payload.get("only_if_unwatched") and end_dates:
            return True
        when = payload["watched_at"]
        target = payload.get("target")
        window = max(
            DUPLICATE_WINDOW_SECONDS,
            REPEAT_WINDOW_SECONDS.get(getattr(target, "kind", None), 0),
        )
        return any(
            end_date and abs((end_date - when).total_seconds()) < window
            for end_date in end_dates
        )

    def _handle_tv_episode(
        self,
        media_id,
        season_number,
        episode_number,
        payload,
        user,
    ):
        season_number = year_season(media_id, season_number)
        if season_number == 0 and not special_on_tmdb(media_id, episode_number):
            # Silo's extras (trailers, featurettes as "season 0") that TMDB has no episode for
            self.outcome = "special"
            return
        if payload.get("in_progress"):
            if self._started_episode_adds_nothing(
                user,
                media_id,
                season_number,
                episode_number,
            ):
                self.outcome = "skipped"
                return
            super()._handle_tv_episode(
                media_id,
                season_number,
                episode_number,
                payload,
                user,
            )
            self.outcome = "started"
            return
        if not self._is_unplayed(payload):
            end_dates = list(
                app.models.Episode.objects.filter(
                    related_season__user=user,
                    item__media_id=media_id,
                    item__source=Sources.TMDB.value,
                    item__media_type=MediaTypes.EPISODE.value,
                    item__season_number=season_number,
                    item__episode_number=episode_number,
                ).values_list("end_date", flat=True),
            )
            if self._is_duplicate(end_dates, payload):
                self.outcome = "skipped"
                return
        super()._handle_tv_episode(
            media_id,
            season_number,
            episode_number,
            payload,
            user,
        )
        self.outcome = "recorded"

    def _started_episode_adds_nothing(self, user, media_id, season, episode):
        """A started episode of a finished series, or one already watched."""
        finished = app.models.TV.objects.filter(
            user=user,
            item__media_id=media_id,
            item__source=Sources.TMDB.value,
            status=Status.COMPLETED.value,
        ).exists()
        watched = app.models.Episode.objects.filter(
            related_season__user=user,
            item__media_id=media_id,
            item__source=Sources.TMDB.value,
            item__media_type=MediaTypes.EPISODE.value,
            item__season_number=season,
            item__episode_number=episode,
        ).exists()
        return finished or watched

    def _handle_movie(self, media_id, payload, user):
        if payload.get("in_progress"):
            tracked = app.models.Movie.objects.filter(
                user=user,
                item__media_id=media_id,
                item__source=Sources.TMDB.value,
                item__media_type=MediaTypes.MOVIE.value,
            ).exists()
            if tracked:
                self.outcome = "skipped"
                return
            super()._handle_movie(media_id, payload, user)
            self.outcome = "started"
            return
        if not self._is_unplayed(payload):
            end_dates = list(
                app.models.Movie.objects.filter(
                    user=user,
                    item__media_id=media_id,
                    item__source=Sources.TMDB.value,
                    item__media_type=MediaTypes.MOVIE.value,
                    status=Status.COMPLETED.value,
                ).values_list("end_date", flat=True),
            )
            if self._is_duplicate(end_dates, payload):
                self.outcome = "skipped"
                return
        super()._handle_movie(media_id, payload, user)
        self.outcome = "recorded"

    def _handle_anime(self, media_id, episode_number, payload, user):
        if not self._is_unplayed(payload):
            current = self._get_current_instance(
                app.models.Anime,
                media_id,
                Sources.MAL.value,
                MediaTypes.ANIME.value,
                user,
            )
            # Anime keeps a progress count, not one record per episode, so an
            # older episode must never move it backwards.
            if current and (
                current.status == Status.COMPLETED.value
                or current.progress >= episode_number
            ):
                self.outcome = "skipped"
                return
        super()._handle_anime(media_id, episode_number, payload, user)
        self.outcome = "recorded"


UNMATCHED_OUTCOMES = ("unmatched", "failed", "not in catalog", "not on tmdb")
GONE_OUTCOMES = ("recorded", "skipped", "special")  # off the unmatched list


def _record(user, client, content_id, payload):
    target = None
    try:
        target = resolve(client, content_id)
        if target is None:
            return "ignored"
        outcome = SiloWatchProcessor().record(user, target, payload)
    except silo.SiloNotFoundError:
        outcome = "not in catalog"
    except silo.SiloError:
        raise
    except app.providers.services.ProviderAPIError as error:
        if error.status_code != 404:
            logger.exception("Could not record Silo watch of %s", content_id)
        # TMDB has no such season or episode (yet): tried again later
        outcome = "not on tmdb" if error.status_code == 404 else "failed"
    except Exception:
        # A provider hiccup for one title must not stop a whole import.
        logger.exception("Could not record Silo watch of %s", content_id)
        outcome = "failed"
    _note_match(user, content_id, target, outcome, payload.get("watched_at"))
    return outcome


def _note_match(user, content_id, target, outcome, watched_at):
    """Keep the Integrations page's list of unmatched titles up to date."""
    if outcome in UNMATCHED_OUTCOMES:
        SiloUnmatched.objects.update_or_create(
            user=user,
            content_id=content_id,
            defaults={
                "title": target.title if target else "",
                "reason": outcome,
                "watched_at": watched_at,
            },
        )
    elif outcome in GONE_OUTCOMES:
        SiloUnmatched.objects.filter(user=user, content_id=content_id).delete()


def _set_status(user, *, error="", synced_until=None):
    user.silo_last_sync_at = timezone.now()
    user.silo_last_error = error
    fields = ["silo_last_sync_at", "silo_last_error"]
    if synced_until is not None:
        user.silo_synced_until = synced_until
        fields.append("silo_synced_until")
    user.save(update_fields=fields)


def _event_time(event):
    parsed = parse_datetime(event.get("timestamp") or "")
    return parsed or timezone.now()


def _record_all(user, client, content_id, payload):
    """Record every episode a series or season stands for; join the outcomes."""
    outcomes = {
        _record(user, client, leaf, payload) for leaf in expand(client, content_id)
    }
    return ",".join(sorted(outcomes)) or "ignored"


def _handle_event(user, client, data, watched_at):
    """Record what one user_state change describes and return the outcome."""
    change = data.get("change")
    content_id = data["content_id"]

    if change == "progress" and data.get("playback_stopped"):
        item = client.item(content_id)
        if not (item.get("user_state") or {}).get("played"):
            return "not finished"
        payload = {"played": True, "watched_at": watched_at}
        return _record(user, client, content_id, payload)

    if change != "watched" or data.get("played") not in (True, False):
        return "ignored"

    if data["played"]:
        if not user.jellyfin_mark_played_enabled:
            return "manual marks not synced"
        payload = {"played": True, "watched_at": watched_at, "only_if_unwatched": True}
    else:
        if not user.jellyfin_mark_unplayed_enabled:
            return "manual marks not synced"
        payload = {"played": False, "unplayed": True, "watched_at": watched_at}
    return _record_all(user, client, content_id, payload)


def process_event(user, event):
    """Record one Silo realtime event for the user; return what was done."""
    client = silo.client_for(user)
    if client is None:
        return "not connected"

    data = event.get("data") or {}
    if not data.get("content_id") or event.get("event") != "user_state.changed":
        return "ignored"
    if data.get("profile_id") and data["profile_id"] != user.silo_profile_id:
        return "ignored"

    try:
        outcome = _handle_event(user, client, data, _event_time(event))
    except silo.SiloNotFoundError:
        return "not in catalog"
    except silo.SiloError as error:
        _set_status(user, error=str(error))
        raise

    if outcome not in ("ignored", "not finished", "manual marks not synced"):
        _set_status(user)
    return outcome


def exported_key(user_id):
    """Cache key of the titles recently marked watched in Silo by an export."""
    return f"silo-exported-{user_id}"


def import_from_silo(user, *, since=None, run=None, include_started=True):
    """Copy finished movies and episodes from Silo; return counts by outcome.

    Silo lists progress newest first, with the time of the latest finish of
    each title. A full import (no `since`) skips titles that already have a
    watch here, which makes it safe to repeat. The ongoing sync (`since` set)
    reads only entries newer than its bookmark and records each as a watch
    unless one already exists around that time, so rewatches in Silo arrive
    too; titles an export just marked in Silo are not taken for rewatches.
    """
    client = silo.client_for(user)
    if client is None:
        return {}

    counts = {}
    newest = None
    try:
        # The ongoing sync asks the server-wide playback history first (every
        # finish, rewatches included); only when Silo cannot be asked (None)
        # does it fall back to the profile's own progress list.
        entries = (
            silo_server.finished_since(user.silo_profile_id, since) if since else None
        )
        if entries is None:
            entries = _finished_from_progress(client, since, run)

        exported = cache.get(exported_key(user.id)) or {}
        for done, (content_id, updated_at) in enumerate(entries, start=1):
            newest = newest or updated_at
            payload = {
                "played": True,
                "watched_at": updated_at,
                "only_if_unwatched": since is None or content_id in exported,
            }
            outcome = _record(user, client, content_id, payload)
            counts[outcome] = counts.get(outcome, 0) + 1
            if run:
                run.progress(done, len(entries), "importing")
        if include_started:
            _import_started(user, client, since, counts)
    except silo.SiloError as error:
        _set_status(user, error=str(error))
        raise

    _set_status(user, synced_until=max(filter(None, [newest, since]), default=None))
    return counts


def _finished_from_progress(client, since, run=None):
    """(content id, finished at) from the profile's completed list, newest first."""
    entries = []
    for entry in client.paginate("/progress", status="completed"):
        updated_at = parse_datetime(entry.get("updated_at") or "")
        if updated_at is None:
            continue
        if since and updated_at <= since:
            break
        entries.append((entry["media_item_id"], updated_at))
        if run:
            run.progress(0, None, "reading")
    return entries


# A started title is handled once, then left alone this long: Silo moves its
# position every ten seconds while it plays
STARTED_SEEN_SECONDS = 6 * 60 * 60


def _import_started(user, client, since, counts):
    """Mark what the user has started but not finished in Silo as in progress.

    A full import (no `since`) reads every started title; the ongoing sync
    reads those changed since its bookmark and skips ones handled lately.
    """
    for entry in client.paginate("/progress", status="in_progress"):
        updated_at = parse_datetime(entry.get("updated_at") or "")
        if updated_at is None:
            continue
        if since and updated_at <= since:
            break
        content_id = entry["media_item_id"]
        seen_key = f"silo-started-{user.id}-{content_id}"
        if since and cache.get(seen_key):
            continue
        payload = {"played": False, "in_progress": True, "watched_at": updated_at}
        outcome = _record(user, client, content_id, payload)
        cache.set(seen_key, "1", STARTED_SEEN_SECONDS)
        if outcome != "skipped":
            counts[outcome] = counts.get(outcome, 0) + 1


def _silo_index(client):
    """Map TMDB IDs to Silo content IDs for the movies and series in Silo."""
    movies, series = {}, {}
    for card in client.paginate("/catalog", type="video"):
        if not card.get("tmdb_id"):
            continue
        if card.get("type") == "movie":
            movies[str(card["tmdb_id"])] = card["content_id"]
        elif card.get("type") == "series":
            series[str(card["tmdb_id"])] = card["content_id"]
    return movies, series


def _silo_series_episodes(client, series_content_id):
    """Map a Silo series' episodes by TMDB episode ID and by number."""
    by_tmdb, by_number = {}, {}
    for season in client.seasons(series_content_id):
        season_number = season["season_number"]
        for episode in client.season_episodes(series_content_id, season_number):
            content_id = episode["content_id"]
            if episode.get("tmdb_id"):
                by_tmdb[str(episode["tmdb_id"])] = content_id
            by_number[(episode["season_number"], episode["episode_number"])] = (
                content_id
            )
    return by_tmdb, by_number


def _tmdb_episode_id(show_id, season_number, episode_number):
    """Return TMDB's ID for an episode, from Yamtrack's cached season data."""
    try:
        season = app.providers.tmdb.tv_with_seasons(show_id, [season_number])
    except Exception:  # noqa: BLE001
        return None
    for episode in season.get(f"season/{season_number}", {}).get("episodes", []):
        if episode.get("episode_number") == episode_number:
            return str(episode.get("id"))
    return None


class _SiloExport:
    """One export run: what Silo has, what is marked, and the counts."""

    def __init__(self, client, user, run):
        self.client = client
        self.user = user
        self.run = run
        self.counts = {}
        self.done = 0
        self.total = 0
        self.exported = cache.get(exported_key(user.id)) or {}
        self.movies, self.series = _silo_index(client)
        self.watched_in_silo = {
            entry["media_item_id"]
            for entry in client.paginate("/progress", status="completed")
        }

    def count(self, outcome, amount=1):
        self.counts[outcome] = self.counts.get(outcome, 0) + amount
        self.done += amount
        if self.run:
            self.run.progress(self.done, self.total, "exporting")

    def mark(self, content_id):
        if not content_id:
            self.count("not in Silo")
        elif content_id in self.watched_in_silo:
            self.count("already in Silo")
        else:
            self.client.post(f"/watched/{content_id}")
            self.watched_in_silo.add(content_id)
            self.exported[content_id] = timezone.now().isoformat()
            self.count("marked")
            time.sleep(EXPORT_WRITE_PAUSE_SECONDS)

    def plan(self):
        """Collect the movies and episodes to mark, and count them."""
        self.movie_ids = [
            str(media_id)
            for media_id in app.models.Movie.objects.filter(
                user=self.user,
                status=Status.COMPLETED.value,
                item__source=Sources.TMDB.value,
            ).values_list("item__media_id", flat=True)
        ]
        self.episodes_by_show = {}
        for media_id, season, number in app.models.Episode.objects.filter(
            related_season__user=self.user,
            item__source=Sources.TMDB.value,
        ).values_list("item__media_id", "item__season_number", "item__episode_number"):
            self.episodes_by_show.setdefault(media_id, set()).add((season, number))
        self.total = len(self.movie_ids) + sum(
            len(numbers) for numbers in self.episodes_by_show.values()
        )

    def mark_movies(self):
        for media_id in self.movie_ids:
            self.mark(self.movies.get(media_id))

    def mark_episodes(self):
        for show_id, numbers in self.episodes_by_show.items():
            series_content_id = self.series.get(str(show_id))
            if not series_content_id:
                self.count("not in Silo", len(numbers))
                continue
            by_tmdb, by_number = _silo_series_episodes(self.client, series_content_id)
            for season_number, episode_number in sorted(numbers):
                tmdb_episode = _tmdb_episode_id(show_id, season_number, episode_number)
                self.mark(
                    by_tmdb.get(tmdb_episode)
                    or by_number.get((season_number, episode_number)),
                )

    def remember_exported(self):
        cutoff = timezone.now() - timedelta(seconds=EXPORT_ECHO_SECONDS)
        recent = {
            content_id: marked_at
            for content_id, marked_at in self.exported.items()
            if parse_datetime(marked_at) and parse_datetime(marked_at) > cutoff
        }
        cache.set(exported_key(self.user.id), recent, EXPORT_ECHO_SECONDS)


def export_to_silo(user, run=None):
    """Mark what is watched here as watched in Silo; return counts by outcome."""
    client = silo.client_for(user)
    if client is None:
        return {}

    export = None
    try:
        export = _SiloExport(client, user, run)
        export.plan()
        export.mark_movies()
        export.mark_episodes()
    except silo.SiloError as error:
        _set_status(user, error=str(error))
        raise
    finally:
        if export is not None:
            export.remember_exported()

    _set_status(user)
    return export.counts


def progress_key(user_id, kind):
    """Cache key of the published progress of a user's import or export."""
    return f"silo-progress-{kind}-{user_id}"


class SyncRun:
    """A running import, export or sync for one user.

    It holds the user's lock for its kind of work and renews it while it
    keeps making progress, so a long import never loses its lock, while one
    whose worker died frees the lock within LOCK_TIMEOUT_SECONDS. With
    publish=True it also publishes progress for the Integrations page.
    """

    def __init__(self, user, lock_name, kind, *, publish):
        """Remember what to lock and where to publish."""
        self.user = user
        self.lock_key = f"silo-sync-{lock_name}-{user.id}"
        self.progress_key = progress_key(user.id, kind)
        self.publish = publish
        self._last_beat = 0.0

    @classmethod
    def start(cls, user, lock_name, kind=None, *, publish=False):
        """Return a SyncRun holding the lock, or None if the lock is taken."""
        run = cls(user, lock_name, kind or lock_name, publish=publish)
        if not cache.add(run.lock_key, "1", timeout=LOCK_TIMEOUT_SECONDS):
            return None
        run.progress(0, None, "starting", force=True)
        return run

    def progress(self, done, total, phase, *, force=False):
        """Renew the lock and publish progress, at most every few seconds."""
        now = time.monotonic()
        if not force and now - self._last_beat < PROGRESS_INTERVAL_SECONDS:
            return
        self._last_beat = now
        cache.touch(self.lock_key, LOCK_TIMEOUT_SECONDS)
        if self.publish:
            cache.set(
                self.progress_key,
                {"phase": phase, "done": done, "total": total, "finished": False},
                LOCK_TIMEOUT_SECONDS,
            )

    def __enter__(self):
        """Use the run as a context manager."""
        return self

    def __exit__(self, *exc):
        """Release the lock and mark the published progress finished."""
        cache.delete(self.lock_key)
        if self.publish:
            cache.set(
                self.progress_key,
                {"finished": True, "failed": exc[0] is not None},
                FINISHED_PROGRESS_SECONDS,
            )


def current_progress(user, kind):
    """Return the published progress of a user's import or export, or None."""
    return cache.get(progress_key(user.id, kind))


def user_lock(user, name):
    """Return a SyncRun holding a per-user lock, or None if it is taken."""
    return SyncRun.start(user, name)


def format_counts(counts, labels):
    """Return 'label: n' parts for the outcomes in labels, in that order."""
    return ", ".join(
        f"{label}: {counts[outcome]}"
        for outcome, label in labels.items()
        if counts.get(outcome)
    )


RETRY_AFTER = timedelta(
    hours=6
)  # an unmatched title is tried again on its own this often
RETRY_MOST = 300  # titles tried in one automatic run per user


def retry_unmatched(user, run=None, *, due_only=False):
    """Try the user's unmatched titles again; return counts by outcome.

    due_only: only those not tried for RETRY_AFTER, at most RETRY_MOST (the
    automatic retry; the button tries them all).
    """
    client = silo.client_for(user)
    if client is None:
        return {}
    counts = {}
    pending = SiloUnmatched.objects.filter(user=user)
    if due_only:
        pending = pending.filter(
            last_tried_at__lt=timezone.now() - RETRY_AFTER
        ).order_by("last_tried_at")[:RETRY_MOST]
    pending = list(pending)
    try:
        for done, unmatched in enumerate(pending, start=1):
            payload = {
                "played": True,
                "watched_at": unmatched.watched_at or timezone.now(),
                "only_if_unwatched": True,
            }
            outcome = _record(user, client, unmatched.content_id, payload)
            counts[outcome] = counts.get(outcome, 0) + 1
            left = SiloUnmatched.objects.filter(pk=unmatched.pk)
            if outcome == "ignored":
                left.delete()  # no longer a film or an episode in Silo: nothing to match
            else:
                left.update(
                    last_tried_at=timezone.now()
                )  # waits RETRY_AFTER, whatever happened
            if run:
                run.progress(done, len(pending), "retrying")
    except silo.SiloError as error:
        _set_status(user, error=str(error))
        raise
    _set_status(user)
    return counts


def history_probe(user, limit=2000):
    """What Silo has of a user's history, to see whether an import can find any.

    Counts up to `limit` entries of each list. Return a dict, or raise
    SiloError when the key does not work.
    """
    client = silo.client_for(user)
    if client is None:
        msg = "Not connected to Silo."
        raise silo.SiloError(msg)

    def count(path, **params):
        total = 0
        for _entry in client.paginate(path, **params):
            total += 1
            if total >= limit:
                break
        return total

    completed = count("/progress", status="completed")
    in_progress = count("/progress", status="in_progress")
    sources = {}
    latest = None
    history = 0
    for card in client.paginate("/history"):
        history += 1
        watch = card.get("watch") or {}
        source = watch.get("source") or "?"
        sources[source] = sources.get(source, 0) + 1
        latest = latest or watch.get("watched_at")
        if history >= limit:
            break
    return {
        "completed": completed,
        "in_progress": in_progress,
        "history": history,
        "sources": sources,
        "latest": latest,
        "limit": limit,
    }
