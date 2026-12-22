import base64
import io
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from celery import shared_task
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.utils import timezone, translation
from django.utils.translation import gettext as _

import events
from app.mixins import disable_fetch_releases
from app.models import MediaTypes, UserMessage, UserMessageLevel
from app.templatetags import app_tags
from integrations import memory_guard, silo, silo_lists, silo_onboard, silo_sync
from integrations.imports import (
    anilist,
    goodreads,
    helpers,
    hltb,
    imdb,
    kitsu,
    mal,
    simkl,
    steam,
    trakt,
    yamtrack,
)

logger = logging.getLogger(__name__)
ERROR_TITLE = "\n\n\n Couldn't import the following media: \n\n"


def _decode_uploaded_file(file):
    """Decode a base64-encoded JSON task payload back to a binary file-like object."""
    if isinstance(file, str):
        return io.BytesIO(base64.b64decode(file))
    return file


def format_media_type_display(count, media_type):
    """Format media type display with proper pluralization."""
    if count == 0:
        return None
    if count == 1:
        return f"{count} {dict(MediaTypes.choices).get(media_type, media_type)}"
    return f"{count} {app_tags.media_type_readable_plural(media_type)}"


def format_import_message(imported_counts, warning_messages=None):
    """Format the import result message based on counts and warnings."""
    parts = [
        format_media_type_display(count, media_type)
        for media_type, count in imported_counts.items()
    ]
    parts = [p for p in parts if p is not None]

    if not parts:
        info_message = _("No media was imported.")
    else:
        info_message = _("Imported %(media_list)s.") % {
            "media_list": helpers.join_with_commas_and(parts)
        }

    if warning_messages:
        return f"{info_message} {ERROR_TITLE} {warning_messages}"
    return info_message


def import_media(
    importer_func,
    identifier,
    user_id,
    mode,
    oauth_username=None,
    **kwargs,
):
    """Handle the import process for different media services."""
    user = get_user_model().objects.get(id=user_id)

    # Celery tasks run outside a request, so build the warnings, errors and
    # summary in the user's language instead of LANGUAGE_CODE
    with translation.override(user.ui_language):
        with disable_fetch_releases():
            if oauth_username is None:
                imported_counts, warnings = importer_func(
                    identifier,
                    user,
                    mode,
                    **kwargs,
                )
            else:
                imported_counts, warnings = importer_func(
                    identifier,
                    user,
                    mode,
                    username=oauth_username,
                    **kwargs,
                )

        # Only this user's titles changed
        events.tasks.reload_calendar.delay(user_id=user.id)

        return format_import_message(imported_counts, warnings)


@shared_task(name="Import from Trakt")
def import_trakt(
    user_id, mode, token=None, file=None, username=None, redirect_uri=None
):
    """Celery task for importing media data from Trakt.

    Can import using OAuth (token provided), public username, or the contents of
    an export archive downloaded from the Trakt website.
    """
    return import_media(
        trakt.importer,
        token,
        user_id,
        mode,
        username,
        redirect_uri=redirect_uri,
        file=_decode_uploaded_file(file),
    )


@shared_task(name="Import from SIMKL")
def import_simkl(token, user_id, mode, username=None):  # noqa: ARG001
    """Celery task for importing media data from SIMKL."""
    return import_media(simkl.importer, token, user_id, mode)


@shared_task(name="Import from MyAnimeList")
def import_mal(username, user_id, mode):
    """Celery task for importing anime and manga data from MyAnimeList."""
    return import_media(mal.importer, username, user_id, mode)


@shared_task(name="Import from AniList")
def import_anilist(user_id, mode, token=None, username=None):
    """Celery task for importing media data from AniList."""
    return import_media(anilist.importer, token, user_id, mode, username)


@shared_task(name="Import from Kitsu")
def import_kitsu(username, user_id, mode):
    """Celery task for importing anime and manga data from Kitsu."""
    return import_media(kitsu.importer, username, user_id, mode)


@shared_task(name="Import from Yamtrack")
def import_yamtrack(file, user_id, mode):
    """Celery task for importing media data from Yamtrack."""
    return import_media(yamtrack.importer, _decode_uploaded_file(file), user_id, mode)


@shared_task(name="Import from HowLongToBeat")
def import_hltb(file, user_id, mode):
    """Celery task for importing media data from HowLongToBeat."""
    return import_media(hltb.importer, _decode_uploaded_file(file), user_id, mode)


@shared_task(name="Import from Steam")
def import_steam(username, user_id, mode):
    """Celery task for importing game data from Steam."""
    return import_media(steam.importer, username, user_id, mode)


@shared_task(name="Import from IMDB")
def import_imdb(file, user_id, mode):
    """Celery task for importing media data from IMDB."""
    return import_media(imdb.importer, _decode_uploaded_file(file), user_id, mode)


@shared_task(name="Import from GoodReads")
def import_goodreads(file, user_id, mode):
    """Celery task for importing media data from GoodReads."""
    return import_media(goodreads.importer, _decode_uploaded_file(file), user_id, mode)


def _silo_message(user, level, message):
    """Leave a notification the user sees on their next page load."""
    UserMessage.objects.create(user=user, level=level, message=message)


def _silo_user(user_id):
    user = get_user_model().objects.filter(id=user_id).first()
    if user is None or not (user.silo_api_key and user.silo_profile_id):
        return None
    return user


@shared_task(name="Silo: import history")
def silo_import_history(user_id):
    """Copy the user's whole Silo watch history into SiloTrack."""
    user = _silo_user(user_id)
    if user is None:
        return "not connected"
    run = silo_sync.SyncRun.start(user, "import", "import", publish=True)
    if run is None:
        return "already running"

    with run, translation.override(user.ui_language), disable_fetch_releases():
        try:
            counts = silo_sync.import_from_silo(user, run=run)
            counts |= _pull_lists(user, full=True)
        except silo.SiloError as error:
            _silo_message(
                user,
                UserMessageLevel.ERROR,
                _("Import from Silo failed: %(error)s") % {"error": error},
            )
            raise
        summary = silo_sync.format_counts(
            counts,
            {
                "recorded": _("added"),
                "started": _("marked as in progress"),
                "skipped": _("already here"),
                "unmatched": _("not matched"),
                "not in catalog": _("no longer in Silo"),
                "failed": _("failed"),
                "rated": _("ratings copied"),
                "planned": _("added to Planning from your watchlist"),
            },
        )
        _silo_message(
            user,
            UserMessageLevel.SUCCESS,
            _("Import from Silo finished. %(summary)s")
            % {"summary": summary or _("Nothing to import.")},
        )
    events.tasks.reload_calendar.delay(user_id=user.id)
    return counts


@shared_task(name="Silo: export history")
def silo_export_history(user_id):
    """Mark everything watched in SiloTrack as watched in Silo."""
    user = _silo_user(user_id)
    if user is None:
        return "not connected"
    run = silo_sync.SyncRun.start(user, "export", "export", publish=True)
    if run is None:
        return "already running"

    with run, translation.override(user.ui_language):
        try:
            counts = silo_sync.export_to_silo(user, run=run)
        except silo.SiloError as error:
            _silo_message(
                user,
                UserMessageLevel.ERROR,
                _("Import to Silo failed: %(error)s") % {"error": error},
            )
            raise
        summary = silo_sync.format_counts(
            counts,
            {
                "marked": _("marked watched in Silo"),
                "already in Silo": _("already watched in Silo"),
                "not in Silo": _("not in the Silo library"),
            },
        )
        _silo_message(
            user,
            UserMessageLevel.SUCCESS,
            _("Import to Silo finished. %(summary)s")
            % {"summary": summary or _("Nothing to import.")},
        )
    return counts


@shared_task(name="Silo: process event")
def silo_process_event(user_id, event):
    """Record one realtime Silo event the bridge relayed."""
    user = _silo_user(user_id)
    if user is None:
        return "not connected"
    with disable_fetch_releases():
        return silo_sync.process_event(user, event)


def _pull_lists(user, *, full=False, watchlist=True):
    """Pull ratings and the watchlist; a failure here must not stop the sync."""
    try:
        return silo_lists.pull(user, full=full, watchlist=watchlist)
    except silo.SiloError as error:
        logger.warning("Silo ratings/watchlist failed for user %s: %s", user.id, error)
        return {}


def _sync_recent(user, *, lists=True, include_started=True):
    """Copy the user's Silo watches since the last sync; None if one is running."""
    if silo.is_rate_limited():
        return "rate limited"
    run = silo_sync.SyncRun.start(user, "import")
    if run is None:
        return None
    with run, disable_fetch_releases():
        try:
            counts = silo_sync.import_from_silo(
                user,
                since=user.silo_synced_until,
                run=run,
                include_started=include_started,
            )
        except silo.SiloAuthError as error:
            from integrations import silo_health

            # Not tried again until the key changes or a few hours have passed
            silo_health.mark_rejected(user)
            logger.warning("Silo sync failed for user %s: %s", user.id, error)
            return str(error)
        except silo.SiloError as error:
            logger.warning("Silo sync failed for user %s: %s", user.id, error)
            return str(error)
        # Ratings and the watchlist change seldom: only the 15-minute run reads them
        return counts | (_pull_lists(user) if lists else {})


@shared_task(name="Silo: sync recent history")
def silo_sync_recent():
    """Catch up every connected user on Silo watches the bridge did not relay."""
    from integrations import silo_health

    if silo.is_rate_limited():
        return {}
    users = get_user_model().objects.exclude(silo_api_key="")
    users = silo_health.usable(users.exclude(silo_profile_id=""))
    return dict(
        zip([user.id for user in users], _for_each(users, _sync_recent), strict=True)
    )


# Users synced at the same time. Most of a sync is waiting for Silo, so a few
# at once finish the round in a fraction of the time.
SYNC_THREADS = 4


def _in_thread(function, user):
    """Run function(user) with the thread's own database connection, closed after."""
    try:
        return function(user)
    except Exception:
        logger.exception("Silo sync failed for user %s", user.id)
        return "failed"
    finally:
        connection.close()


def _for_each(users, function):
    """function(user) for each user, a few at a time; results in the same order."""
    users = list(users)
    if len(users) <= 1:
        return [function(user) for user in users]
    # The threads open their own connections: hand this one back first, so a
    # small connection pool is not one short (not inside a transaction)
    if not connection.in_atomic_block:
        connection.close()
    with ThreadPoolExecutor(max_workers=SYNC_THREADS) as pool:
        return list(pool.map(lambda user: _in_thread(function, user), users))


def silo_sync_queued_key(user_id):
    """Cache key marking that a bridge-requested sync is waiting for the user."""
    return f"silo-sync-queued-{user_id}"


REQUESTED_RUNNING_KEY = "silo-sync-requested-running"


# The bridge asks for this about once a minute per user: a stored result
# for each would soon fill the database. Failures are still stored.
@shared_task(name="Silo: sync recent history for user", ignore_result=True)
def silo_sync_user(user_id):
    """Catch one user up (kept for requests queued before the batch job)."""
    cache.delete(silo_sync_queued_key(user_id))
    if silo.is_rate_limited():
        return "rate limited"
    user = _silo_user(user_id)
    if user is None:
        return "not connected"
    # Ratings, watchlist, and in_progress are left to the 15-minute run
    return _sync_recent(user, lists=False, include_started=False)


@shared_task(name="Silo: sync requested users", ignore_result=True)
def silo_sync_requested():
    """Catch up every user the bridge asked about since the last run.

    The bridge asks about each user every minute while Silo's realtime is
    unavailable. One job for all of them, instead of one per user, saves
    starting a worker process for each.
    """
    if silo.is_rate_limited():
        return 0
    if not cache.add(REQUESTED_RUNNING_KEY, "1", timeout=10 * 60):
        return "already running"
    try:
        users = list(
            get_user_model()
            .objects.exclude(silo_api_key="")
            .exclude(silo_profile_id=""),
        )
        key_for = {user.id: silo_sync_queued_key(user.id) for user in users}
        queued = cache.get_many(list(key_for.values())) if key_for else {}
        asked = [user for user in users if key_for[user.id] in queued]
        if asked:
            cache.delete_many([key_for[user.id] for user in asked])
        from integrations import silo_health

        asked = silo_health.usable(asked)
        _for_each(
            asked,
            lambda user: _sync_recent(user, lists=False, include_started=False),
        )
        return len(asked)
    finally:
        cache.delete(REQUESTED_RUNNING_KEY)


@shared_task(name="Jobs: restart interrupted", ignore_result=True)
def restart_interrupted_jobs():
    """Start again the jobs the last restart cut off (when safe to repeat)."""
    from celery import current_app

    from integrations import interrupted

    return interrupted.restart_interrupted(current_app)


@shared_task(name="Silo: retry unmatched titles for everyone")
@memory_guard.heavy()
def silo_retry_unmatched_all():
    """Every few hours: everyone's unmatched titles tried again, quietly.

    TMDB gets new seasons and Silo better ids all the time, and the matching
    itself improves (year-numbered seasons, a lookup by name): a title that
    failed once usually matches later, without anyone pressing "Prøv igen".
    """
    from integrations import silo_health
    from users.models import SiloUnmatched

    if silo.is_rate_limited():
        return {}
    due = timezone.now() - silo_sync.RETRY_AFTER
    user_ids = set(
        SiloUnmatched.objects.filter(last_tried_at__lt=due).values_list(
            "user_id", flat=True
        )
    )
    results = {}
    for user_id in sorted(user_ids):
        if silo.is_rate_limited():
            break
        user = _silo_user(user_id)
        if user is None or not silo_health.usable([user]):
            continue
        run = silo_sync.SyncRun.start(user, "import", "import")
        if run is None:
            results[user_id] = "busy"
            continue
        try:
            with run, disable_fetch_releases():
                results[user_id] = silo_sync.retry_unmatched(
                    user, run=run, due_only=True
                )
        except silo.SiloError as error:
            results[user_id] = str(error)[:100]
    return results


@shared_task(name="Silo: retry unmatched titles")
def silo_retry_unmatched(user_id):
    """Try the titles that could not be matched again."""
    user = _silo_user(user_id)
    if user is None:
        return "not connected"
    run = silo_sync.SyncRun.start(user, "import", "import", publish=True)
    if run is None:
        return "already running"

    with run, translation.override(user.ui_language), disable_fetch_releases():
        counts = silo_sync.retry_unmatched(user, run=run)
        summary = silo_sync.format_counts(
            counts,
            {
                "recorded": _("added"),
                "skipped": _("already here"),
                "unmatched": _("still not matched"),
                "not in catalog": _("no longer in Silo"),
                "not on tmdb": _("not on TMDB yet"),
                "special": _("extras TMDB does not list (removed)"),
                "failed": _("failed"),
            },
        )
        _silo_message(
            user,
            UserMessageLevel.SUCCESS,
            _("Retry finished. %(summary)s")
            % {"summary": summary or _("Nothing to retry.")},
        )
    return counts


@shared_task(name="Silo: send score and watchlist change")
def silo_push_title(user_id, media_type, tmdb_id):
    """Send a title's score and Planning status to Silo."""
    user = _silo_user(user_id)
    if user is None:
        return "not connected"
    try:
        return silo_lists.push(user, media_type, tmdb_id)
    except silo.SiloError as error:
        logger.warning("Could not send %s %s to Silo: %s", media_type, tmdb_id, error)
        return str(error)


@shared_task(name="Silo: refresh organization list")
def silo_org_refresh(path):
    """Read one Silo organization list again, for the admin pages."""
    from integrations import silo_org

    try:
        silo_org.refresh(path)
    except silo_org.OrgError as error:
        return f"failed: {error}"
    return "ok"


@shared_task(name="Silo: refresh new episodes")
def silo_refresh_new_episodes(user_id):
    """Build the user's "Nye afsnit" row for Home again, out of sight."""
    from integrations import silo_home

    user = _silo_user(user_id)
    try:
        if user is None:
            return "not connected"
        return len(silo_home.build_new_episodes(user))
    finally:
        cache.delete(silo_home.new_episodes_building_key(user_id))


@shared_task(name="Silo: build recommendations")
def silo_build_recommendations(user_id):
    """Build the user's "Fordi du så" rows for Home."""
    from integrations import silo_home

    user = _silo_user(user_id)
    try:
        if user is None:
            return "not connected"
        rows = silo_home.build_because_you_watched(user)
        return {row["seed"]: len(row["cards"]) for row in rows}
    finally:
        cache.delete(silo_home.because_building_key(user_id))


@shared_task(name="Silo: check keys")
def silo_check_keys():
    """Ask Silo whether every connected user's key still works."""
    from integrations import silo_health
    from users import mail_jobs

    if silo.is_rate_limited():
        return {"skipped": "rate_limited"}
    users = list(get_user_model().objects.exclude(silo_profile_id=""))
    states = {}
    for user in users:
        if silo.is_rate_limited():
            break
        states[user.id] = silo_health.check_key(user)["state"]
    reminded = mail_jobs.permission_reminders(states)
    admins = list(get_user_model().objects.filter(is_superuser=True, is_active=True))
    return {
        "backup_alarm": silo_health.backup_alarm(admins),
        "keys": {user.username: states[user.id] for user in users if user.id in states},
        "reminders_sent": reminded,
    }


@shared_task(name="Mail: weekly digest")
def mail_weekly_digest():
    """Send everyone with an email address their week on SiloTrack."""
    from users import mail_jobs

    return mail_jobs.weekly_digest()


@shared_task(name="Mail: SiloBooks announcement")
def mail_books_announcement():
    """Once: tell everyone with an email address about SiloBooks (no one twice)."""
    from users import mail_jobs

    return mail_jobs.books_announcement()


@shared_task(name="Silo: forget welcome-link passwords")
def silo_forget_onboarding_passwords():
    """Delete passwords kept for welcome links that no longer work."""
    from users import silo_onboarding

    return silo_onboarding.forget_old_passwords()


@shared_task(name="Silo: renew keys lacking scopes")
def silo_renew_keys_lacking_scopes():
    """Renew the keys that lack a scope, such as reading e-books."""
    from users import silo_onboarding

    return silo_onboarding.renew_keys_lacking_scopes()


@shared_task(name="Silo: apply start screen")
def silo_apply_preset(silo_username, encrypted_password, profile_ids=None):
    """Sign in to Silo as a user and give profiles the SiloTrack setup.

    The password comes encrypted, as it is stored for welcome links, so it
    is never in the task queue in plain text. The result is kept for the
    admin's Silo start screen page.
    """
    from users import silo_onboarding

    try:
        password = helpers.decrypt(encrypted_password)
    except Exception:  # noqa: BLE001 - saved under another SECRET
        silo_onboarding.remember_report(silo_username, None, "password unreadable")
        return "password unreadable"
    try:
        with silo_onboard.SiloSession(silo_username, password) as session:
            for user in get_user_model().objects.filter(
                silo_profile_id__in=profile_ids or [session.account.profile_id],
            ):
                silo_onboarding.ensure_key(user, session)
            for profile_id in profile_ids or [session.account.profile_id]:
                report = silo_onboarding.apply_preset(session, profile_id)
                silo_onboarding.remember_report(silo_username, report)
        # A fresh start screen: SiloTrack's rows back in, named in the user's language
        for user_id in (
            get_user_model()
            .objects.filter(
                silo_profile_id__in=profile_ids or [session.account.profile_id],
                silo_rows=True,
            )
            .values_list("id", flat=True)
        ):
            silo_collections_all_one.apply_async((user_id,), countdown=30)
    except (silo_onboard.SiloLoginError, silo.SiloRateLimited) as error:
        silo_onboarding.remember_report(silo_username, None, str(error))
        return str(error)
    return "done"


@shared_task(name="Push: Silo notifications", ignore_result=True)
def push_silo_notifications():
    """Push new Silo notifications to users who have the app's push on."""
    from integrations import silo_health, silo_notifications

    if silo.is_rate_limited():
        return 0
    users = (
        get_user_model()
        .objects.filter(push_subscriptions__isnull=False, push_silo=True)
        .exclude(silo_api_key="")
        .distinct()
    )
    users = silo_health.usable(users)
    results = _for_each(users, silo_notifications.push_new)
    return sum(result for result in results if isinstance(result, int))


@shared_task(name="Silo: new seasons")
def silo_new_seasons():
    """Look for new seasons in Silo of series each connected user finished."""
    from integrations import silo_health, silo_seasons

    if silo.is_rate_limited():
        return {}
    users = (
        get_user_model().objects.exclude(silo_api_key="").exclude(silo_profile_id="")
    )
    users = silo_health.usable(users)
    found = _for_each(users, lambda user: len(silo_seasons.check_user(user)))
    return dict(zip([user.id for user in users], found, strict=True))


FIRST_READ_LOCK = 3 * 60 * 60  # a first catalog read is queued again after this


@shared_task(name="Silo: catalog for one user")
def silo_catalog_user(user_id):
    """Read one user's Silo catalog in full (the first time), then fill in TMDB."""
    from integrations import catalog_store, silo_catalog

    user = _silo_user(user_id)
    try:
        if user is None:
            return "not connected"
        count = silo_catalog.refresh_user(user, full=True)
        silo_catalog.enrich()
        catalog_store.request_build(urgent=True)  # a new user's suggestions wait for it
        return count
    finally:
        cache.delete(silo_catalog.BUILDING_KEY.format(user_id=user_id))


@shared_task(name="Silo: catalog news")
@memory_guard.heavy()
def silo_catalog_news():
    """Add the newest Silo titles for each connected user; fill in TMDB."""
    from app import person_alerts
    from integrations import catalog_store, silo_catalog, silo_health
    from users.models import SiloVisible

    if silo.is_rate_limited():
        return {"skipped": "rate_limited"}
    connected = list(
        get_user_model().objects.exclude(silo_api_key="").exclude(silo_profile_id="")
    )
    read = set(
        SiloVisible.objects.filter(full_at__isnull=False).values_list(
            "user_id", flat=True
        )
    )
    # A first read takes a while: each gets a job of its own (resumable), so
    # one slow or cut-off read does not hold up the rest
    for user in connected:
        if user.id not in read and cache.add(
            silo_catalog.BUILDING_KEY.format(user_id=user.id),
            "1",
            FIRST_READ_LOCK,
        ):
            silo_catalog_user.delay(user.id)

    users = silo_health.usable([user for user in connected if user.id in read])
    started = timezone.now()
    found = silo_catalog.refresh_users_grouped(users, full=False)
    enriched = silo_catalog.enrich()
    alerts = person_alerts.check(started) if enriched else 0
    catalog_store.request_build()
    return {
        "users": found,
        "enriched": enriched,
        "person_alerts": alerts,
    }


@shared_task(name="Silo: catalog full")
@memory_guard.heavy()
def silo_catalog_full():
    """Read every connected user's whole Silo catalog; forget what went away."""
    from app import not_interested, person_alerts
    from integrations import catalog_store, silo_catalog, silo_health

    if silo.is_rate_limited():
        return {"skipped": "rate_limited"}
    users = silo_health.usable(
        get_user_model().objects.exclude(silo_api_key="").exclude(silo_profile_id="")
    )
    started = timezone.now()
    found = silo_catalog.refresh_users_grouped(users, full=True)
    if not silo.is_rate_limited():
        _for_each(
            users,
            lambda user: (
                0 if silo.is_rate_limited() else not_interested.pull_from_silo(user)
            ),
        )
    # Only drop gone titles when the full pass wasn't aborted by a rate limit
    gone = 0 if silo.is_rate_limited() else silo_catalog.forget_gone()
    enriched = silo_catalog.enrich(limit=silo_catalog.ENRICH_NIGHTLY)
    if enriched:
        person_alerts.check(started)
    catalog_store.request_build()
    return {
        "users": found,
        "gone": gone,
        "enriched": enriched,
    }


CATCH_UP_BUILD_EVERY = 60 * 60  # seconds


@shared_task(name="Silo: catalog catch-up")
def silo_catalog_catch_up():
    """Fill in TMDB details for nine minutes while many titles still wait."""
    from app import person_alerts
    from integrations import catalog_store, silo_catalog

    waiting = silo_catalog.waiting_count()
    if waiting < silo_catalog.ENRICH_PER_RUN:
        return {"waiting": waiting}  # the hourly run keeps up
    started = timezone.now()
    enriched = silo_catalog.enrich(
        limit=silo_catalog.ENRICH_CATCH_UP,
        seconds=silo_catalog.ENRICH_CATCH_UP_SECONDS,
    )
    if enriched:
        person_alerts.check(started)
        # A rebuild costs minutes of CPU and makes every page work out its
        # users' scores again: while a backlog lasts, once an hour, and once
        # more when it is done
        done = waiting - enriched < silo_catalog.ENRICH_PER_RUN
        if done or catalog_store.age() > CATCH_UP_BUILD_EVERY:
            catalog_store.request_build()
    return {"waiting": waiting, "enriched": enriched}


CATALOG_GAP_SLACK = 5 * 60  # a routine build this close to its time goes ahead


@shared_task(name="Silo: catalog file")
@memory_guard.heavy(build=True)
def silo_catalog_store(urgent=False):
    """Build the catalog file pages read (integrations.catalog_store)."""
    from integrations import catalog_store

    if not urgent and catalog_store.wait_for_gap() > CATALOG_GAP_SLACK:
        # An urgent build came first: this routine one waits for the gap again
        cache.delete(catalog_store.QUEUED_KEY)
        catalog_store.request_build()
        return "built a little while ago"
    found = catalog_store.build()
    if found is None:
        # Another build is running: look again when it is likely done
        silo_catalog_store.apply_async(kwargs={"urgent": urgent}, countdown=60)
        return "another build is running"
    # Opdag keeps its snapshots until 01:00 or 13:00 (app.opdag_snapshot): nothing to warm here
    return found


@shared_task(name="Silo: plot vectors")
@memory_guard.heavy(need=memory_guard.BUILD_FREE_MB)
def silo_plot_vectors():
    """Start reading new plots into vectors; rebuild the catalog after a run."""
    from integrations import plots

    return plots.tick()


@shared_task(name="Silo: plot neighbours")
@memory_guard.heavy(build=True)
def silo_plot_neighbours():
    """Each night: every title's nearest titles by plot, so new titles show up as neighbours too."""
    from integrations import catalog_store, plots

    found = plots.make_neighbours()
    if "titles" in found:
        catalog_store.request_build()
    return found


@shared_task(name="Silo: co-watch map")
@memory_guard.heavy(build=True)
def silo_cowatch_map():
    """Every 6 hours: every title placed by what it is watched alongside, then the catalog rebuilt with it."""
    from integrations import catalog_store, plots

    found = plots.make_cowatch()
    if found.get("titles"):
        catalog_store.request_build()
    return found


@shared_task(name="AI: Danish plot texts")
def danish_plots():
    """Hourly: Danish plot texts for shown titles TMDB has none for, within a daily share of the neurons."""
    from integrations import danish_plots as plots_da

    return plots_da.tick()


@shared_task(name="AI: fetch the local search model")
def fetch_local_embed():
    """Once (then each night a no-op): the models for when Cloudflare's allowance is used up.

    bge-m3 for searches, then Granite micro for tag checks.
    """
    from integrations import local_embed, local_llm

    found = {"search": local_embed.download()}
    if found["search"].get("ready"):
        found["tags"] = local_llm.download()
    return found


@shared_task(name="Silo: tag check")
def silo_tag_check():
    """Let the small language model settle close calls on popular titles' tags."""
    from integrations import tags

    return tags.check_close_calls()


@shared_task(name="Silo: tag check sprint")
def silo_tag_check_sprint():
    """On tags.SPRINT_DAY: every title's tags at full speed (a no-op after that day)."""
    from integrations import tags

    return tags.sprint()


@shared_task(name="Silo: tag picks")
def silo_tag_picks():
    """Titles left with no tag: the model picks shelves for them, each then checked.

    Once that pass is done, the larger model picks for the well-known titles still
    without one, on the day's spare included neurons.
    """
    from integrations import tags

    return tags.pick_untagged() or tags.pick_known()


@shared_task(name="Silo: requests follow-through", ignore_result=True)
def silo_requests_follow_up():
    """Put filled Silo requests on each user's Planlagt."""
    from integrations import silo_health, silo_requests

    if silo.is_rate_limited():
        return 0
    users = silo_health.usable(
        get_user_model().objects.exclude(silo_api_key="").exclude(silo_profile_id="")
    )
    results = _for_each(users, silo_requests.follow_up)
    return sum(result for result in results if isinstance(result, int))


@shared_task(name="Silo: SiloTrack rows and lists")
@memory_guard.heavy()
def silo_collections_all():
    """The shown lists in everyone's Silo, both ways (the rows are made on their own pace)."""
    from integrations import silo_collections, silo_health
    from users.models import SiloCollection

    if silo.is_rate_limited():
        return {}
    with_lists = set(
        SiloCollection.objects.filter(kind__in=("list", "smart")).values_list(
            "user_id", flat=True
        )
    )
    users = silo_health.usable(
        get_user_model().objects.exclude(silo_profile_id="").filter(id__in=with_lists)
    )
    users = [user for user in users if silo_collections.lists_need_sync(user)]
    results = _for_each(
        users, lambda user: silo_collections.sync_user(user, lists_only=True)
    )
    # A user that failed (the catalog was reopened after an error, say) gets one more go, alone
    results = [
        _in_thread(lambda one: silo_collections.sync_user(one, lists_only=True), user)
        if result == "failed" and not silo.is_rate_limited()
        else result
        for user, result in zip(users, results, strict=True)
    ]
    return {
        user.id: result for user, result in zip(users, results, strict=True) if result
    }


@shared_task(name="Silo: lists of one user")
def silo_collections_lists(user_id):
    """Sync one user's shown lists soon after they changed."""
    from integrations import silo_collections

    user = get_user_model().objects.filter(id=user_id).first()
    if user is None:
        return None
    cache.delete(silo_collections.LIST_QUEUED_KEY.format(user_id=user_id))
    return silo_collections.sync_user(user, lists_only=True)


@shared_task(name="Silo: remove SiloTrack rows")
def silo_collections_remove(user_id):
    """Delete the rows' collections of a user who turned them off."""
    from integrations import silo_collections

    user = get_user_model().objects.filter(id=user_id).first()
    if user is not None:
        silo_collections.remove_rows(user)


@shared_task(name="Silo: shown lists")
def silo_collections_lists_all():
    """Bring changes made in Silo to the shown lists, a few times a day."""
    from integrations import silo_collections, silo_health
    from users.models import SiloCollection

    if silo.is_rate_limited():
        return {}
    ids = set(
        SiloCollection.objects.filter(kind__in=("list", "smart")).values_list(
            "user_id", flat=True
        )
    )
    users = silo_health.usable(
        get_user_model().objects.exclude(silo_profile_id="").filter(id__in=ids)
    )
    users = [user for user in users if silo_collections.lists_need_sync(user)]
    results = _for_each(
        users, lambda user: silo_collections.sync_user(user, lists_only=True)
    )
    return {
        user.id: result for user, result in zip(users, results, strict=True) if result
    }


@shared_task(name="Silo: SiloTrack rows for one user")
def silo_collections_all_one(user_id):
    """Rows and lists for one user, right after they turned the rows on."""
    from integrations import silo_collections

    user = get_user_model().objects.filter(id=user_id).first()
    return silo_collections.sync_user(user) if user else None


@shared_task(name="Silo: Til dig rows")
@memory_guard.heavy()
def silo_collections_for_you():
    """Fill SiloTrack's rows again on each user's pace, right after Opdag's snapshots.

    Every row is worked out again from the taste as it is now, "Til dig"
    included, and the evening's row follows the hour. The first run of an
    hour does everyone due; the later one tries again for those whose run failed
    (Silo busy, a 502), so they do not wait for the next hour.
    """
    from app import discover_more
    from integrations import silo_collections

    if silo.is_rate_limited():
        return {"skipped": "rate_limited"}
    # One run at a time: a run started again after a restart would otherwise
    # overlap the hour's own and both take twice as long. A killed run's lock
    # runs out; the users it did are in done_key, so the next run goes on from there.
    if not cache.add(ROWS_RUNNING_KEY, 1, ROWS_RUNNING_SECONDS):
        return {"skipped": "already running"}
    try:
        return _rows_for_you(discover_more, silo_collections)
    finally:
        cache.delete(ROWS_RUNNING_KEY)


ROWS_RUNNING_KEY = "silo-rows-running"
ROWS_RUNNING_SECONDS = 50 * 60


def _rows_for_you(discover_more, silo_collections):
    from integrations import silo_health

    slot = discover_more.rotation_slot()
    everyone = silo_health.usable(
        get_user_model().objects.exclude(silo_profile_id="").filter(silo_rows=True)
    )
    # Each user's done mark is kept as soon as they are done: a run that is
    # stopped half way (a deploy) leaves the rest to the next
    done_keys = {user.id: f"silo-rows-done:{slot}:{user.id}" for user in everyone}
    cached_done = cache.get_many(list(done_keys.values())) if done_keys else {}
    done = {uid for uid, key in done_keys.items() if key in cached_done}
    active = silo_collections.active_users([user.id for user in everyone])
    recent = silo_collections.active_users(
        [user.id for user in everyone], days=silo_collections.PACE_QUIET_DAYS
    )
    # Each user at their own pace (silo_collections.sync_every); a row itself
    # is only made anew when its time is up or it has gone stale (ROW_LIFETIME)
    users = [
        user
        for user in everyone
        if user.id not in done and silo_collections.sync_due(user, active, recent)
    ]
    if not users:
        return None

    def one(user):
        if silo.is_rate_limited():
            return {"error": "Silo rate-limited"}
        result = silo_collections.sync_user(user, rotating_only=True)
        if result != "failed" and not (
            isinstance(result, dict) and result.get("error")
        ):
            cache.set(done_keys[user.id], 1, 2 * 60 * 60)
        return result

    started, cpu = time.monotonic(), time.process_time()
    results = _for_each(users, one)
    report = {
        user.id: result for user, result in zip(users, results, strict=True) if result
    }
    # How much of the run was this process' CPU (the rest: waiting for Silo, or for the CPU)
    report["seconds"] = {
        "wall": round(time.monotonic() - started),
        "cpu": round(time.process_time() - cpu),
    }
    return report


@shared_task(name="MovieLens: fetch and build")
@memory_guard.heavy(build=True)
def movielens_build(force=False):
    """MovieLens' ratings made into neighbours, ratings and tags for the catalog (once per version)."""
    from integrations import movielens

    return movielens.ensure(force=force)


@shared_task(name="Silo: Trakt related titles")
def trakt_related():
    """Read Trakt's "people also watch" for the next slice of the catalog."""
    from integrations import trakt

    return trakt.refresh()


@shared_task(name="Taste model: evaluation")
@memory_guard.heavy(build=True)
def taste_model_evaluate():
    """How often hidden favourites come back in the user's top; for the admin page."""
    from app import taste_model

    return taste_model.evaluate(list(get_user_model().objects.filter(is_active=True)))


@shared_task(name="Books: home rows")
def books_home_rows():
    """The "Lyt eller læs" row from SiloBooks, for every active user."""
    from integrations import book_home

    return book_home.refresh_all()


@shared_task(name="Books: home row for one user")
def books_home_row_one(user_id):
    """One user's "Lyt eller læs" row, when Home found none."""
    from integrations import book_home

    user = get_user_model().objects.filter(id=user_id).first()
    if user is None:
        return None
    cache.delete(f"bookhome:queued:{user_id}")
    return len(book_home.refresh_row(user) or [])


@shared_task(name="Books: adaptations")
def books_adaptations():
    """Films and series based on SiloBooks's books, and authors with a TMDB page."""
    from integrations import adaptations

    return adaptations.rebuild()
