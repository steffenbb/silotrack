"""Mail to users through Resend, and Resend's delivery webhook.

Every mail is logged as a MailMessage. Resend reports what happened to it
(delivered, bounced, ...) to the webhook, which updates the log, so the
admin pages can show whether a welcome mail arrived.
"""

import base64
import hashlib
import hmac
import json
import logging
import time

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.core import signing
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.html import strip_tags
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from users.models import MailMessage

logger = logging.getLogger(__name__)

RESEND_URL = "https://api.resend.com/emails"
TIMEOUT = 15
WEBHOOK_TOLERANCE = 5 * 60
UNSUBSCRIBE_SALT = "weekly-digest-unsubscribe"

# Later states never go back to earlier ones; bad states always win
STATUS_RANK = {
    "queued": 0,
    "sent": 1,
    "delivery_delayed": 2,
    "delivered": 3,
    "opened": 4,
    "clicked": 5,
}


def enabled():
    """Whether mails can be sent."""
    return bool(settings.RESEND_API_KEY)


def absolute(path):
    """A full link to a SiloTrack page, for mails."""
    return f"{settings.SITE_URL}{path}"


def send(to, kind, subject, template, context=None, *, user=None, onboarding=None):
    """Render a mail template and send it; return the logged MailMessage."""
    context = {
        "site_url": settings.SITE_URL,
        "silo_url": settings.SILO_URL,
        "books_url": settings.BOOKS_URL,
        "subject": subject,
        "user": user,
        **(context or {}),
    }
    # A mail to a user is in their language; others in the one active now
    language = user.ui_language if user is not None else translation.get_language()
    with translation.override(language):
        html = render_to_string(template, context)
        subject = str(subject)
    text = _plain(html)
    message = MailMessage.objects.create(
        user=user,
        onboarding=onboarding,
        to=to,
        kind=kind,
        subject=subject,
    )
    if not enabled():
        message.status = "failed"
        message.detail = "Der er ingen Resend-nøgle (RESEND_API_KEY) på serveren."
        message.status_at = timezone.now()
        message.save(update_fields=["status", "detail", "status_at"])
        logger.warning("Mail not sent, no Resend key: %s to %s", kind, to)
        return message
    body = {
        "from": settings.MAIL_FROM,
        "to": [to],
        "subject": subject,
        "html": html,
        "text": text,
        "tags": [{"name": "kind", "value": kind}],
    }
    if settings.MAIL_REPLY_TO:
        body["reply_to"] = settings.MAIL_REPLY_TO
    headers = {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Idempotency-Key": f"silotrack-{message.id}",
    }
    unsubscribe = context.get("unsubscribe_url")
    if unsubscribe:
        body["headers"] = {"List-Unsubscribe": f"<{unsubscribe}>"}
    try:
        response = requests.post(
            RESEND_URL, json=body, headers=headers, timeout=TIMEOUT
        )
    except requests.RequestException as error:
        _failed(message, f"Kunne ikke nå Resend: {error}")
        return message
    if not response.ok:
        try:
            detail = response.json().get("message") or response.text
        except ValueError:
            detail = response.text
        _failed(message, f"Resend svarede {response.status_code}: {detail[:500]}")
        return message
    message.resend_id = response.json().get("id", "")
    message.status = "sent"
    message.status_at = timezone.now()
    message.save(update_fields=["resend_id", "status", "status_at"])
    return message


def _failed(message, detail):
    logger.warning("Mail %s to %s failed: %s", message.kind, message.to, detail)
    message.status = "failed"
    message.detail = detail
    message.status_at = timezone.now()
    message.save(update_fields=["status", "detail", "status_at"])


def _plain(html):
    """A readable plain-text version of a mail."""
    text = strip_tags(html.replace("<br>", "\n").replace("</p>", "</p>\n"))
    lines = [line.strip() for line in text.splitlines()]
    out = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


# Webhook ------------------------------------------------------------------


def verify(secret, headers, payload):
    """Check a Resend (Svix) webhook signature; return True when it is valid."""
    msg_id = headers.get("svix-id", "")
    stamp = headers.get("svix-timestamp", "")
    signatures = headers.get("svix-signature", "")
    if not (secret and msg_id and stamp and signatures):
        return False
    try:
        if abs(time.time() - int(stamp)) > WEBHOOK_TOLERANCE:
            return False
        key = base64.b64decode(secret.removeprefix("whsec_"))
    except ValueError:
        return False
    signed = f"{msg_id}.{stamp}.".encode() + payload
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    for part in signatures.split():
        _version, _sep, signature = part.partition(",")
        if hmac.compare_digest(signature, expected):
            return True
    return False


def record_event(event):
    """Update the logged mail from one Resend event; return it or None."""
    kind = (event.get("type") or "").removeprefix("email.")
    data = event.get("data") or {}
    email_id = data.get("email_id") or data.get("id")
    if not email_id or kind not in set(STATUS_RANK) | set(MailMessage.BAD):
        return None
    message = MailMessage.objects.filter(resend_id=email_id).first()
    if message is None:
        return None
    if message.status in MailMessage.BAD:
        return message
    if kind not in MailMessage.BAD and STATUS_RANK.get(kind, 0) <= STATUS_RANK.get(
        message.status,
        0,
    ):
        return message
    message.status = kind
    message.status_at = timezone.now()
    bounce = data.get("bounce") or {}
    if kind in MailMessage.BAD:
        message.detail = (
            bounce.get("message") or bounce.get("subType") or data.get("reason") or kind
        )[:1000]
    message.save(update_fields=["status", "status_at", "detail"])
    return message


@login_not_required
@csrf_exempt
@require_POST
def webhook(request):
    """Resend posts delivery events here."""
    if not verify(settings.RESEND_WEBHOOK_SECRET, request.headers, request.body):
        return HttpResponseBadRequest("bad signature")
    try:
        event = json.loads(request.body)
    except ValueError:
        return HttpResponseBadRequest("bad json")
    record_event(event)
    return HttpResponse("ok")


# Weekly digest unsubscribe -------------------------------------------------


def unsubscribe_url(user):
    """A link that turns the weekly digest off without signing in."""
    token = signing.dumps(user.id, salt=UNSUBSCRIBE_SALT)
    return absolute(reverse("mail_unsubscribe", args=[token]))


@login_not_required
@csrf_exempt
def unsubscribe(request, token):
    """Turn the weekly digest off (GET shows, POST confirms; mail apps POST)."""
    from django.contrib.auth import get_user_model

    try:
        user_id = signing.loads(token, salt=UNSUBSCRIBE_SALT)
    except signing.BadSignature:
        return render(request, "mail/unsubscribed.html", {"ok": False}, status=400)
    user = get_user_model().objects.filter(id=user_id).first()
    if user is not None and request.method == "POST":
        user.weekly_digest_enabled = False
        user.save(update_fields=["weekly_digest_enabled"])
    return render(
        request,
        "mail/unsubscribed.html",
        {"ok": user is not None, "done": request.method == "POST", "token": token},
    )


def latest_by_onboarding(onboardings):
    """The newest mail of each welcome link, by link id."""
    found = {}
    for message in MailMessage.objects.filter(onboarding__in=onboardings).order_by(
        "created_at",
    ):
        found[message.onboarding_id] = message
    return found
