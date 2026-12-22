"""Turning push notifications on and off for a device."""

import json

from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext
from django.views.decorators.http import require_POST

from users import push
from users.models import PushSubscription


@require_POST
def subscribe(request):
    """Save the device's push subscription (JSON from the browser)."""
    try:
        data = json.loads(request.body)
        endpoint = data["endpoint"]
        keys = data["keys"]
        p256dh, auth = keys["p256dh"], keys["auth"]
    except (ValueError, KeyError, TypeError):
        return HttpResponseBadRequest("bad subscription")
    if not push.is_valid_endpoint(endpoint):
        return HttpResponseBadRequest("bad endpoint")
    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            "user": request.user,
            "p256dh": p256dh[:200],
            "auth": auth[:100],
            "user_agent": request.headers.get("User-Agent", "")[:300],
        },
    )
    return JsonResponse(
        {"ok": True, "devices": request.user.push_subscriptions.count()}
    )


@require_POST
def unsubscribe(request):
    """Forget the device's push subscription."""
    try:
        endpoint = json.loads(request.body)["endpoint"]
    except (ValueError, KeyError, TypeError):
        return HttpResponseBadRequest("bad request")
    PushSubscription.objects.filter(user=request.user, endpoint=endpoint).delete()
    return JsonResponse({"ok": True})


@require_POST
def test(request):
    """Send a test notification to the user's devices now."""
    sent = push.deliver(
        request.user,
        {
            "title": "SiloTrack",
            "body": gettext("Sådan ser dine notifikationer ud. 🎬"),
            "url": reverse("home"),
        },
    )
    return JsonResponse({"sent": sent})


@require_POST
def settings_view(request):
    """Which kinds of push the user wants."""
    for field in push.KINDS.values():
        setattr(request.user, field, request.POST.get(field) == "on")
    request.user.save(update_fields=list(push.KINDS.values()))
    if request.headers.get("HX-Request"):
        return HttpResponse(
            '<span class="text-sm" style="color:#34d399;">✓ Gemt</span>'
        )
    return redirect(reverse("notifications"))
