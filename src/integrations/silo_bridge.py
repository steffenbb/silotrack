"""Endpoints the Silo bridge uses to read connected users and report status.

They are guarded by SILO_BRIDGE_SECRET, sent as a bearer token, and answer
404 while the secret is unset so the routes stay invisible.
"""

import hmac
import json
import logging

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.http import Http404, HttpResponse, JsonResponse
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from integrations import silo_health, tasks
from integrations.imports import helpers
from users.models import User

logger = logging.getLogger(__name__)

MAX_ERROR_LENGTH = 1000


def _check_bridge_secret(request):
    expected = settings.SILO_BRIDGE_SECRET
    if not expected:
        raise Http404
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    return scheme == "Bearer" and hmac.compare_digest(token.encode(), expected.encode())


@login_not_required
@require_GET
def connected_users(request):
    """List users with a Silo connection, with what the bridge needs to sync."""
    if not _check_bridge_secret(request):
        return HttpResponse(status=401)

    users = []
    connected = User.objects.exclude(silo_api_key="").exclude(silo_profile_id="")
    # Keys Silo refused stay out until they change: the bridge would retry them
    for user in silo_health.usable(connected):
        try:
            api_key = helpers.decrypt(user.silo_api_key)
        except InvalidToken:
            # The SECRET changed since the key was saved; the user must reconnect.
            logger.warning("Could not decrypt the Silo API key of user %s", user.id)
            continue
        users.append(
            {
                "user_id": user.id,
                "username": user.username,
                "yamtrack_token": user.token,
                "silo_api_key": api_key,
                "silo_profile_id": user.silo_profile_id,
                "silo_profile_name": user.silo_profile_name,
                "sync_mark_played": user.jellyfin_mark_played_enabled,
                "sync_mark_unplayed": user.jellyfin_mark_unplayed_enabled,
                "connected_at": user.silo_connected_at.isoformat()
                if user.silo_connected_at
                else None,
            },
        )
    return JsonResponse({"silo_url": settings.SILO_URL, "users": users})


@login_not_required
@csrf_exempt
@require_POST
def report_status(request, user_id):
    """Store the bridge's last sync time and error for a user's Integrations page."""
    if not _check_bridge_secret(request):
        return HttpResponse(status=401)

    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON", status=400)

    user = User.objects.filter(id=user_id).exclude(silo_api_key="").first()
    if user is None:
        return HttpResponse(status=404)

    update_fields = []
    if "last_sync_at" in body:
        value = body["last_sync_at"]
        parsed = parse_datetime(value) if value else None
        if value and parsed is None:
            return HttpResponse("last_sync_at must be an ISO 8601 datetime", status=400)
        user.silo_last_sync_at = parsed
        update_fields.append("silo_last_sync_at")
    if "error" in body:
        user.silo_last_error = str(body["error"] or "")[:MAX_ERROR_LENGTH]
        update_fields.append("silo_last_error")

    if update_fields:
        user.save(update_fields=update_fields)
    return HttpResponse(status=204)


MAX_EVENTS_PER_REQUEST = 100


@login_not_required
@csrf_exempt
@require_POST
def relay_events(request, user_id):
    """Queue Silo realtime events the bridge received for a user."""
    if not _check_bridge_secret(request):
        return HttpResponse(status=401)

    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON", status=400)
    events = body.get("events")
    if not isinstance(events, list) or len(events) > MAX_EVENTS_PER_REQUEST:
        return HttpResponse("events must be a list of at most 100", status=400)

    user = User.objects.filter(id=user_id).exclude(silo_api_key="").first()
    if user is None:
        return HttpResponse(status=404)

    queued = 0
    for event in events:
        if isinstance(event, dict) and event.get("event") == "user_state.changed":
            tasks.silo_process_event.delay(user.id, event)
            queued += 1
    return JsonResponse({"queued": queued}, status=202)


@login_not_required
@csrf_exempt
@require_POST
def request_sync(request, user_id):
    """Queue a catch-up sync for a user whose realtime connection is unavailable."""
    if not _check_bridge_secret(request):
        return HttpResponse(status=401)
    user = User.objects.filter(id=user_id).exclude(silo_api_key="").first()
    if user is None:
        return HttpResponse(status=404)
    # Marked here and picked up by one job a minute for everyone who asked
    # ("Silo: sync requested users"); repeated requests just keep the mark.
    cache.set(tasks.silo_sync_queued_key(user.id), "1", timeout=10 * 60)
    return HttpResponse(status=202)
