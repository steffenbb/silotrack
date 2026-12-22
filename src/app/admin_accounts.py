"""Admin pages: one account (email, new password, mails) and the mail log."""

from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse

from integrations import silo_health
from users import mail, silo_onboarding
from users.models import MailMessage, SiloOnboarding

MAIL_LIMIT = 100


def account_view(request, user_id):
    """Brugere › Konti › one user: email, new password, digest, mails."""
    user = get_object_or_404(get_user_model(), id=user_id)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "email":
            _save_email(request, user)
        elif action == "password":
            _new_password(request, user)
            return redirect(
                reverse("admin:silotrack_account", args=[user.id]) + "#welcome"
            )
        elif action == "digest":
            user.weekly_digest_enabled = request.POST.get("weekly_digest") == "on"
            user.save(update_fields=["weekly_digest_enabled"])
            messages.success(request, "Gemt.")
        elif action == "send_digest":
            _send_digest(request, user)
        elif action == "welcome":
            _welcome(request, user)
            return redirect(
                reverse("admin:silotrack_account", args=[user.id]) + "#welcome"
            )
        return redirect("admin:silotrack_account", user.id)

    link = SiloOnboarding.objects.filter(user=user).first()
    context = {
        **admin.site.each_context(request),
        "title": user.username,
        "target": user,
        "link": link,
        "link_url": silo_onboarding.link_url(link) if link else "",
        "link_message": (
            silo_onboarding.share_message(link, silo_onboarding.link_url(link))
            if link and link.is_active
            else ""
        ),
        "welcome_mail": silo_onboarding.welcome_mail_sent(user),
        "target_language": _language_label(user),
        "has_password": bool(user.silo_password),
        "key": silo_health.key_state(user),
        "mails": MailMessage.objects.filter(user=user)[:20],
        "mail_enabled": mail.enabled(),
    }
    return TemplateResponse(request, "admin/silotrack_account.html", context)


def _send_digest(request, user):
    """Send the user last week's digest now, e.g. to see how it looks."""
    from users import mail_jobs

    if not (mail.enabled() and user.email):
        messages.error(
            request, "Kræver at mail er sat op og at brugeren har en e-mailadresse."
        )
        return
    start, end = mail_jobs.week_bounds()
    try:
        sent = mail_jobs.send_digest(user, start, end)
    except Exception as error:  # noqa: BLE001 - shown to the admin
        messages.error(request, f"Mailen kunne ikke sendes: {error}")
        return
    if sent.status == "failed":
        messages.error(request, f"Mailen kunne ikke sendes: {sent.detail}")
        return
    messages.success(request, f"Ugens overblik er sendt til {user.email}.")


def _language_label(user):
    """How the account's language reads in admin, e.g. "automatisk, lige nu dansk"."""
    names = {"da": "dansk", "en": "engelsk"}
    current = names.get(user.ui_language[:2], user.ui_language)
    if user.language == "auto":
        return f"automatisk, lige nu {current}"
    return current


def _welcome(request, user):
    """A new welcome link: mailed when the user has an address, else to copy."""
    _link, sent = silo_onboarding.welcome_existing(
        request.user,
        user,
        request.POST.get("language", ""),
    )
    if sent is None:
        messages.success(
            request,
            f"Der er lavet et nyt velkomstlink til {user.username}. Brugeren har "
            "ingen e-mailadresse, så kopiér linket eller beskeden herunder og send den selv.",
        )
    elif sent.status == "failed":
        messages.error(
            request,
            f"Linket er lavet, men mailen blev ikke sendt: {sent.detail}. Kopiér det herunder i stedet.",
        )
    else:
        messages.success(request, f"Velkomstmailen er sendt til {sent.to}.")


def _save_email(request, user):
    email = request.POST.get("email", "").strip().lower()
    if email and not silo_onboarding.EMAIL_PATTERN.match(email):
        messages.error(request, "Det ligner ikke en e-mailadresse.")
        return
    user.email = email
    user.save(update_fields=["email"])
    messages.success(
        request,
        f"E-mailadressen er gemt for {user.username}."
        if email
        else "E-mailadressen er fjernet.",
    )


def _new_password(request, user):
    try:
        _link, sent = silo_onboarding.reset_password(
            request.user,
            user,
            request.POST.get("password", ""),
            email=request.POST.get("email") if "email" in request.POST else None,
        )
    except silo_onboarding.SetupError as error:
        messages.error(request, str(error))
        return
    messages.success(
        request,
        f"{user.username} har fået den nye adgangskode her og et nyt velkomstlink. "
        + silo_onboarding.mail_note(sent),
    )


def mails_view(request):
    """Brugere › Mails: every mail sent, and what happened to it."""
    rows = MailMessage.objects.select_related("user")[:MAIL_LIMIT]
    context = {
        **admin.site.each_context(request),
        "title": "Mails",
        "rows": rows,
        "mail_enabled": mail.enabled(),
        "bad_count": sum(1 for row in rows if row.is_bad),
    }
    return TemplateResponse(request, "admin/silotrack_mails.html", context)
