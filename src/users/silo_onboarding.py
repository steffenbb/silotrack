"""Welcome links for Silo users, made by an admin from their Silo login.

The admin types in a Silo user's username and password. SiloTrack signs
in to Silo as them, creates their Silo API key, makes (or finds) their
SiloTrack account, connects it, and returns a link to a welcome page that
works for 7 days.
"""

import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_GET, require_http_methods

from integrations import silo, silo_onboard, silo_preset
from integrations import tasks as integration_tasks
from integrations.imports import helpers as import_helpers
from users.models import SiloOnboarding, SiloPreset

logger = logging.getLogger(__name__)

LINK_DAYS = 7

# The welcome page's questions and answers (Danish, our own fixed text)
WELCOME_FAQ = [
    (
        gettext_noop("Hvad er Silo?"),
        gettext_noop(
            "Silo er den medieserver, din server kører på. Den samler film og serier i "
            "ét bibliotek, som du kan se fra din telefon, dit tv og din computer.",
        ),
    ),
    (
        gettext_noop("Hvorfor skal jeg bruge Jellyfin-appen på mit tv?"),
        gettext_noop(
            "Silo Media Player findes ikke til alle tv, fx LG (webOS) og Samsung "
            "(Tizen). Silo kan også tale med Jellyfin-appen, så du kan bruge den som "
            "afspiller til det samme bibliotek. Siden <b>Forbind apps</b> i Silo "
            "viser præcis den serveradresse og det login, Jellyfin-appen skal bruge.",
        ),
    ),
    (
        gettext_noop("Kan andre i min husstand få deres egen profil?"),
        gettext_noop(
            "Ja. I Silos indstillinger kan du oprette profiler til andre i din "
            "husstand, så hver får sin egen historik, forside og huskeliste.",
        ),
    ),
    (
        gettext_noop("Hvad gør SiloTrack?"),
        gettext_noop(
            "SiloTrack følger med i, hvad du ser i Silo, og registrerer det inden "
            "for cirka et minut. Du kan se din historik, statistik og bedømmelser, og "
            "du har en kopi af det hele, hvis noget ændres på serveren.",
        ),
    ),
    (
        gettext_noop("Kan jeg skifte adgangskode?"),
        gettext_noop(
            "Ja, i Silos indstillinger. Næste gang du logger ind på SiloTrack "
            "med den nye adgangskode, skifter SiloTrack automatisk til den.",
        ),
    ),
    (
        gettext_noop("Hvad gør jeg, hvis noget ikke virker?"),
        gettext_noop(
            "Skriv til den, der har inviteret dig, så hjælper vi.",
        ),
    ),
]


@dataclass
class SetupResult:
    """The new link and what the setup did, to tell the admin."""

    onboarding: SiloOnboarding
    notes: list = field(default_factory=list)


class SetupError(Exception):
    """The setup could not be done. The message is shown to the admin."""


def _find_account(username, profile_id):
    """Return the SiloTrack user for this Silo profile or username, if any."""
    user_model = get_user_model()
    by_profile = user_model.objects.filter(silo_profile_id=profile_id).first()
    if by_profile:
        return by_profile
    return user_model.objects.filter(username__iexact=username).first()


def connect(user, api_key, profile_id, profile_name, silo_username, *, history=True):
    """Store a Silo connection on the account; copy its history if asked."""
    user.silo_api_key = import_helpers.encrypt(api_key)
    user.silo_profile_id = profile_id
    user.silo_profile_name = profile_name
    user.silo_username = silo_username
    user.silo_last_error = ""
    fields = [
        "silo_api_key",
        "silo_profile_id",
        "silo_profile_name",
        "silo_username",
        "silo_last_error",
    ]
    if history:
        user.silo_connected_at = timezone.now()
        user.silo_last_sync_at = None
        user.silo_synced_until = user.silo_connected_at
        fields += ["silo_connected_at", "silo_last_sync_at", "silo_synced_until"]
    user.save(update_fields=fields)
    if history:
        transaction.on_commit(
            lambda: integration_tasks.silo_import_history.delay(user.id),
        )


def remember_password(user, password):
    """Keep the user's Silo password (encrypted) for later Silo changes."""
    if not password:
        return
    try:
        if (
            user.silo_password
            and import_helpers.decrypt(user.silo_password) == password
        ):
            return
    except Exception:  # noqa: BLE001, S110 - saved under another SECRET
        pass
    user.silo_password = import_helpers.encrypt(password)
    user.save(update_fields=["silo_password"])


def working_connection(user, profile_id):
    """Whether the user is connected to this profile with a key that works."""
    if user.silo_profile_id != profile_id or user.silo_last_error:
        return False
    client = silo.client_for(user)
    if client is None:
        return False
    try:
        client.get("/progress", limit=1)
    except silo.SiloError:
        return False
    return True


def _profile_username(silo_username, profile_name):
    """A SiloTrack username for a household profile, like 'anton-kids'."""
    user_model = get_user_model()
    base = slugify(f"{silo_username} {profile_name}")[:140] or silo_username
    candidate = base
    number = 2
    while user_model.objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}-{number}"
        number += 1
    return candidate


def _set_up_account(session, profile, username, password, notes):
    """Make or connect the SiloTrack account of one Silo profile.

    Return (user, created, connected): connected when a new key was stored.
    A new account's password is the Silo password.
    """
    profile_id = str(profile["id"])
    profile_name = profile.get("name") or username
    silo_username = session.account.username
    user = _find_account(username, profile_id)
    if user and user.silo_profile_id not in ("", profile_id):
        raise SetupError(
            _(
                "The username %(username)s here belongs to another Silo profile "
                "(%(profile)s).",
            )
            % {"username": user.username, "profile": user.silo_profile_name},
        )
    if user and working_connection(user, profile_id):
        if not user.silo_username:
            user.silo_username = silo_username
            user.save(update_fields=["silo_username"])
        remember_password(user, password)
        notes.append(
            _("%(username)s already uses SiloTrack with a working Silo key.")
            % {"username": user.username},
        )
        return user, False, False

    try:
        api_key = session.create_key(profile_id)
    except silo_onboard.SiloLoginError as error:
        raise SetupError(f"{profile_name}: {error}") from error
    created = user is None
    with transaction.atomic():
        if created:
            user = get_user_model().objects.create_user(
                username=username,
                password=password,
            )
            notes.append(
                _(
                    "Created the SiloTrack account %(username)s with the "
                    "same password as in Silo.",
                )
                % {"username": user.username},
            )
        else:
            notes.append(
                _(
                    "%(username)s already had a SiloTrack account; it is "
                    "now connected to Silo. Its password is unchanged.",
                )
                % {"username": user.username},
            )
        connect(user, api_key, profile_id, profile_name, silo_username)
        remember_password(user, password)
    logger.info("Set up %s from a Silo login", user.username)
    return user, created, True


def set_up(
    admin,
    username,
    password,
    *,
    show_password=True,
    profiles=False,
    preset=True,
    language="",
):
    """Set a Silo user up in SiloTrack and return their welcome link.

    With profiles=True, the login's other household profiles get their own
    SiloTrack accounts too (same password), named after the profile.
    With preset=True, each profile set up gets the configured Silo start screen.
    language ("da" or "en") fixes the accounts' language first, so the
    start screen and the welcome mail use it; empty leaves it as it is.
    """
    username = username.strip()
    if not username or not password:
        raise SetupError(_("Enter the Silo username and password."))

    notes = []
    extra_accounts = []
    try:
        with silo_onboard.SiloSession(
            username, password, with_jellyfin=True
        ) as session:
            account = session.account
            primary, *others = session.profiles
            user, account_created, connected = _set_up_account(
                session,
                primary,
                account.username,
                password,
                notes,
            )
            for profile in others if profiles else []:
                if profile.get("has_pin"):
                    notes.append(
                        _("Skipped the profile %(profile)s: it has a PIN.")
                        % {"profile": profile.get("name")},
                    )
                    continue
                existing = (
                    get_user_model()
                    .objects.filter(
                        silo_profile_id=str(profile["id"]),
                    )
                    .first()
                )
                name = (
                    existing.username
                    if existing
                    else _profile_username(account.username, profile.get("name", ""))
                )
                extra_user, _created, extra_connected = _set_up_account(
                    session,
                    profile,
                    name,
                    password,
                    notes,
                )
                connected = connected or extra_connected
                extra_accounts.append(
                    {"username": extra_user.username, "profile": profile.get("name")},
                )
    except (silo_onboard.SiloLoginError, silo.SiloRateLimited) as error:
        raise SetupError(str(error)) from error

    set_language(user, language)
    for extra in extra_accounts:
        set_language(get_user_model().objects.get(username=extra["username"]), language)
    if connected:
        notes.append(_("Their Silo history is being copied now."))
    if preset:
        profile_ids = [account.profile_id] + [
            get_user_model().objects.get(username=extra["username"]).silo_profile_id
            for extra in extra_accounts
        ]
        queue_preset(account.username, password, profile_ids)
        notes.append(
            _(
                "Their Silo start screen is being set up in the background; the "
                "result shows on the Silo start screen page.",
            ),
        )

    jellyfin = account.jellyfin or {}
    onboarding = SiloOnboarding.objects.create(
        token=secrets.token_urlsafe(24),
        jellyfin_url=jellyfin.get("url", ""),
        jellyfin_server_name=jellyfin.get("server_name", ""),
        jellyfin_username=jellyfin.get("username") or account.username,
        jellyfin_uses_silo_password=jellyfin.get("silo_password", True),
        user=user,
        silo_username=account.username,
        password=import_helpers.encrypt(password) if show_password else "",
        account_created=account_created,
        extra_accounts=extra_accounts,
        created_by=admin,
        expires_at=timezone.now() + timedelta(days=LINK_DAYS),
    )
    return SetupResult(onboarding=onboarding, notes=notes)


def ensure_key(user, session):
    """Give the user a working key with every scope, while signed in to Silo.

    Replaces a key that stopped working or lacks the request and
    notification scopes, and deletes the profile's older SiloTrack keys.
    Return True when a new key was made.
    """
    profile_ids = {str(profile["id"]) for profile in session.profiles}
    if user.silo_profile_id not in profile_ids:
        return False
    if working_connection(user, user.silo_profile_id) and silo.has_optional_scopes(
        user,
    ):
        return False
    try:
        api_key = session.create_key(user.silo_profile_id)
    except (silo_onboard.SiloLoginError, silo.SiloRateLimited) as error:
        logger.warning("Could not renew the Silo key of %s: %s", user.username, error)
        return False
    connect(
        user,
        api_key,
        user.silo_profile_id,
        user.silo_profile_name,
        user.silo_username or session.account.username,
        history=False,
    )
    silo.forget_scopes(user)
    session.delete_old_keys(user.silo_profile_id)
    logger.info("Renewed the Silo key of %s", user.username)
    if not silo.has_optional_scopes(user):
        # Even a new key lacks a scope, so Silo does not offer it: stop asking
        logger.warning("A new Silo key still lacks a scope; not renewing for it")
        silo.remember_reading_scopes(offered=False)
        silo.forget_scopes(user)
    return True


LANGUAGE_CHOICES = ("da", "en")


def set_language(user, language):
    """Give the account a fixed language ("da" or "en"); anything else leaves it."""
    if language in LANGUAGE_CHOICES and user.language != language:
        user.language = language
        user.save(update_fields=["language"])


def profile_language(profile_id):
    """The language of the SiloTrack user on a Silo profile, else the default."""
    from app.middleware import default_language

    user = get_user_model().objects.filter(silo_profile_id=str(profile_id)).first()
    return user.ui_language if user else default_language()


def apply_preset(session, profile_id=None):
    """Give a profile the saved start screen, library rows and badges."""
    profile_id = profile_id or session.account.profile_id
    try:
        report = silo_preset.apply(
            session,
            profile_id,
            SiloPreset.current(),
            profile_language(profile_id),
        )
    except silo.SiloError as error:
        return [("silo", False, str(error))]
    # A reset: the rows get a new order again from the next sync, also when
    # the user had arranged them by hand
    from integrations import silo_layout

    for user in get_user_model().objects.filter(silo_profile_id=str(profile_id)):
        silo_layout.forget(user)
    return report


REPORTS_KEY = "silo-preset-reports"
REPORTS_KEPT = 50
REPORTS_SECONDS = 7 * 24 * 60 * 60


def queue_preset(silo_username, password, profile_ids=None):
    """Apply the preset in the background (it takes a few seconds a profile)."""
    encrypted = import_helpers.encrypt(password)
    ids = list(profile_ids) if profile_ids is not None else None
    transaction.on_commit(
        lambda: integration_tasks.silo_apply_preset.delay(
            silo_username,
            encrypted,
            ids,
        ),
    )


def remember_report(name, report, error=""):
    """Keep a background preset result for the admin page."""
    reports = cache.get(REPORTS_KEY) or []
    reports.insert(
        0,
        {
            "name": name,
            "when": timezone.now(),
            "error": error,
            "steps": report or [],
            "summary": summarize(name, report) if report else error,
        },
    )
    cache.set(REPORTS_KEY, reports[:REPORTS_KEPT], REPORTS_SECONDS)


def recent_reports():
    """Return the latest background preset results, newest first."""
    return cache.get(REPORTS_KEY) or []


def summarize(name, report):
    """One line for the admin: how many preset steps worked, and what failed."""
    failed = [f"{step} ({detail})" for step, ok, detail in report if not ok]
    worked = len(report) - len(failed)
    line = _("Silo setup for %(name)s: %(worked)s of %(total)s steps done.") % {
        "name": name,
        "worked": worked,
        "total": len(report),
    }
    if failed:
        line += " " + _("Failed: %(steps)s") % {"steps": "; ".join(failed)}
    return line


def reset_with_login(username, password, profile_id=None):
    """Sign in as a Silo user and apply the preset to one profile.

    Return the report, or raise SetupError when Silo refuses the login.
    """
    try:
        with silo_onboard.SiloSession(username, password) as session:
            # While signed in, also renew the matching accounts' keys
            profile_ids = [str(p["id"]) for p in session.profiles]
            for user in get_user_model().objects.filter(
                silo_profile_id__in=profile_ids,
            ):
                if not user.silo_username:
                    user.silo_username = session.account.username
                    user.save(update_fields=["silo_username"])
                ensure_key(user, session)
            return apply_preset(session, profile_id)
    except (silo_onboard.SiloLoginError, silo.SiloRateLimited) as error:
        raise SetupError(str(error)) from error


def renew_keys_lacking_scopes():
    """Give every account whose Silo key lacks a scope a new key.

    Signs in once per Silo account with the password kept for it. Accounts
    without a kept password get theirs at their next SiloTrack sign-in.
    Return counts of renewed, current (fine after all), waiting (no password)
    and failed accounts.
    """
    counts = {"renewed": 0, "current": 0, "waiting": 0, "failed": 0}
    if silo.is_rate_limited():
        return counts
    lacking = [
        user
        for user in get_user_model()
        .objects.exclude(silo_api_key="")
        .exclude(
            silo_profile_id="",
        )
        if not silo.has_optional_scopes(user)
    ]
    by_login = {}
    for user in lacking:
        kept = stored_password(user)
        if kept is None:
            counts["waiting"] += 1
            continue
        password, name = kept
        by_login.setdefault((name.lower(), password), (name, []))[1].append(user)
    for (_key, password), (name, users) in by_login.items():
        if silo.is_rate_limited():
            break
        try:
            with silo_onboard.SiloSession(name, password) as session:
                for user in users:
                    if ensure_key(user, session):
                        counts["renewed"] += 1
                    elif silo.has_optional_scopes(user):
                        counts["current"] += 1  # fine once e-books stopped counting
                    else:
                        counts["failed"] += 1
        except (silo_onboard.SiloLoginError, silo.SiloRateLimited) as error:
            logger.warning("Could not sign in to Silo as %s: %s", name, error)
            counts["failed"] += len(users)
    logger.info("Silo keys lacking scopes: %s", counts)
    return counts


def stored_password(user):
    """Return (password, silo_username) kept for the user, or None.

    The password kept on the account comes first; an active welcome link's
    password is the fallback for accounts set up before it was kept.
    """
    if user.silo_password:
        try:
            return (
                import_helpers.decrypt(user.silo_password),
                user.silo_username or user.username,
            )
        except Exception:  # noqa: BLE001, S110 - saved under another SECRET
            pass
    base_qs = SiloOnboarding.objects.filter(
        revoked=False,
        expires_at__gt=timezone.now(),
    ).exclude(password="")
    link = base_qs.filter(user=user).first()
    if link is None and user.silo_username:
        link = base_qs.filter(silo_username__iexact=user.silo_username).first()
    if link is None:
        return None
    try:
        return import_helpers.decrypt(link.password), link.silo_username
    except Exception:  # noqa: BLE001 - saved under another SECRET
        return None


def reset_user(user):
    """Apply the preset to a user's Silo profile with a stored password.

    Return the report, or None when no password is available.
    """
    login = stored_password(user)
    if login is None:
        return None
    password, silo_username = login
    return reset_with_login(silo_username, password, user.silo_profile_id or None)


def add_household(user, password):
    """Make SiloTrack accounts for the other profiles of the user's Silo login.

    Return (accounts, notes): accounts is a list of {"username", "profile",
    "created"} for the household's profiles. Raises SetupError when Silo
    refuses the password.
    """
    notes = []
    accounts = []
    try:
        with silo_onboard.SiloSession(
            user.silo_username or user.username, password
        ) as session:
            new_profiles = []
            for profile in session.profiles:
                profile_id = str(profile["id"])
                if profile_id == user.silo_profile_id:
                    continue
                if profile.get("has_pin"):
                    notes.append(
                        _("Skipped the profile %(profile)s: it has a PIN.")
                        % {"profile": profile.get("name")},
                    )
                    continue
                existing = (
                    get_user_model()
                    .objects.filter(
                        silo_profile_id=profile_id,
                    )
                    .first()
                )
                name = (
                    existing.username
                    if existing
                    else _profile_username(
                        session.account.username,
                        profile.get("name", ""),
                    )
                )
                account, created, connected = _set_up_account(
                    session,
                    profile,
                    name,
                    password,
                    notes,
                )
                accounts.append(
                    {
                        "username": account.username,
                        "profile": profile.get("name"),
                        "created": created,
                    },
                )
                if connected:
                    new_profiles.append(profile_id)
    except (silo_onboard.SiloLoginError, silo.SiloRateLimited) as error:
        raise SetupError(str(error)) from error
    if new_profiles:
        queue_preset(user.silo_username or user.username, password, new_profiles)
    return accounts, notes


def extend(onboarding):
    """Make a link work for another LINK_DAYS days from now."""
    onboarding.expires_at = timezone.now() + timedelta(days=LINK_DAYS)
    onboarding.revoked = False
    onboarding.save(update_fields=["expires_at", "revoked"])


def share_message(onboarding, url):
    """The Danish message an admin can paste into SMS or Messenger."""
    return (
        f"Hej! Du er nu oprettet på Silo. Her er dit login, hvilke apps du "
        f"skal bruge, og hjælp til at komme i gang: {url}\n"
        f"Linket virker til {timezone.localtime(onboarding.expires_at):%d.%m.%Y}."
    )


def parse_bulk(text):
    """Return (username, password) pairs from lines of 'username password'."""
    pairs = []
    for line in text.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) == 2:
            pairs.append((parts[0], parts[1].strip()))
    return pairs


def forget_old_passwords():
    """Delete stored passwords of links that no longer work; return how many."""
    return (
        SiloOnboarding.objects.exclude(password="")
        .filter(
            Q(revoked=True) | Q(expires_at__lte=timezone.now()),
        )
        .update(password="")
    )


# Official Jellyfin apps, as listed on jellyfin.org/downloads/clients/all
JELLYFIN_APPS = [
    ("LG (webOS)", "https://us.lgappstv.com/main/tvapp/detail?appId=1030579"),
    (
        "Samsung (Tizen)",
        "https://www.samsung.com/us/tvs/smart-tv/samsung-tv-apps-detail/"
        "?appId=3202007021208",
    ),
    (
        "Android TV",
        "https://play.google.com/store/apps/details?id=org.jellyfin.androidtv",
    ),
    ("Fire TV", "https://www.amazon.com/gp/aw/d/B07TX7Z725"),
    ("Roku", "https://channelstore.roku.com/details/592369/jellyfin"),
    ("Xbox", "https://apps.microsoft.com/detail/9P2DRTG62QF8"),
    ("Andre", "https://jellyfin.org/downloads/clients/all"),
]


def _silo_apps():
    """Return the Silo app store links that are set, as (name, url) pairs."""
    links = [
        ("App Store (iPhone, iPad, Apple TV)", settings.SILO_APP_STORE_URL),
        ("Google Play (Android, Android TV)", settings.SILO_PLAY_STORE_URL),
    ]
    return [(name, url) for name, url in links if url]


@login_not_required
@require_GET
def welcome(request, token):
    """Show a Silo user their login and how to get started."""
    onboarding = (
        SiloOnboarding.objects.select_related("user").filter(token=token).first()
    )
    if onboarding is None or onboarding.revoked:
        raise Http404
    onboarding.forget_password_if_done()
    if onboarding.is_active and onboarding.first_opened_at is None:
        onboarding.first_opened_at = timezone.now()
        onboarding.save(update_fields=["first_opened_at"])
    if not onboarding.is_active:
        response = render(request, "account/silo_welcome_expired.html", status=410)
    else:
        password = ""
        if onboarding.password:
            try:
                password = import_helpers.decrypt(onboarding.password)
            except Exception:  # noqa: BLE001 - saved under another SECRET
                logger.warning("Could not decrypt an onboarding password")
        response = render(
            request,
            "account/silo_welcome.html",
            {
                "onboarding": onboarding,
                "password": password,
                "faq": WELCOME_FAQ,
                "silo_apps": _silo_apps(),
                "jellyfin_apps": JELLYFIN_APPS,
                "benefits": SILOTRACK_BENEFITS,
            },
        )
    # The page holds a password: never cache it, never send it on as a referrer
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@require_http_methods(["GET", "POST"])
def getting_started(request):
    """The welcome page's guide, kept for good: apps, Jellyfin and settings.

    A POST with the Silo password gives the user's Silo profile the configured
    start screen, library rows and poster badges again.
    """
    user = request.user
    if request.method == "POST" and request.POST.get("action") == "household":
        try:
            accounts, _notes = add_household(user, request.POST.get("password", ""))
        except SetupError as error:
            messages.error(request, str(error))
        else:
            if not accounts:
                messages.info(request, _("Din Silo-konto har ingen andre profiler."))
            for account in accounts:
                if account["created"]:
                    messages.success(
                        request,
                        _(
                            "%(profile)s har fået en SiloTrack-konto: "
                            "brugernavn %(username)s, samme adgangskode som din.",
                        )
                        % account,
                    )
                else:
                    messages.info(
                        request,
                        _("%(profile)s har allerede kontoen %(username)s.") % account,
                    )
        return redirect("getting_started")
    if request.method == "POST":
        try:
            report = reset_with_login(
                user.silo_username or user.username,
                request.POST.get("password", ""),
                user.silo_profile_id or None,
            )
        except SetupError as error:
            messages.error(request, str(error))
        else:
            failed = [step for step, ok, _detail in report if not ok]
            if failed:
                messages.warning(
                    request,
                    _(
                        "Your Silo start screen was mostly reset; these parts failed: %(steps)s"
                    )
                    % {"steps": ", ".join(failed)},
                )
            else:
                messages.success(
                    request,
                    _("Your Silo start screen, library pages and posters are reset."),
                )
            if user.silo_rows:
                # The reset gave a fresh start screen: put the configured rows back
                from integrations import tasks

                tasks.silo_collections_all_one.delay(user.id)
        return redirect("getting_started")
    onboarding = SiloOnboarding.objects.filter(user=user).first()
    if onboarding is None and user.silo_username:
        onboarding = SiloOnboarding.objects.filter(
            silo_username__iexact=user.silo_username,
        ).first()
    jellyfin = onboarding.jellyfin_details if onboarding else {}
    return render(
        request,
        "app/getting_started.html",
        {
            "jellyfin": jellyfin,
            "silo_apps": _silo_apps(),
            "jellyfin_apps": JELLYFIN_APPS,
            "faq": WELCOME_FAQ,
            "silo_name": user.silo_username or user.username,
            "silo_can_rows": bool(user.silo_profile_id)
            and stored_password(user) is not None,
        },
    )


EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def parse_emails(text):
    """Email addresses from a box: one per line, or separated by commas."""
    found = []
    for part in re.split(r"[\s,;]+", text or ""):
        part = part.strip().lower()
        if part and part not in found:
            found.append(part)
    return found


def create_users(admin, emails, group_id, *, show_password=True, language=""):
    """Create a Silo account for each email and set it up like set_up.

    Each gets a generated password. Returns one result dict per email:
    {"email", "username", "url"/"onboarding", "notes"} or {"email", "error"}.
    """
    # Imported here: integrations imports this module's models
    from integrations import silo_org

    if not emails:
        return [{"email": "", "error": "Skriv mindst én e-mailadresse."}]
    results = []
    try:
        with silo_org.OrgSession() as org:
            for email in emails:
                results.append(
                    _create_one(admin, org, email, group_id, show_password, language),
                )
    except silo_org.OrgError as error:
        done = {result["email"] for result in results}
        results += [
            {"email": email, "error": str(error)}
            for email in emails
            if email not in done
        ]
    return results


def _create_one(admin, org, email, group_id, show_password, language=""):
    from integrations import silo_org

    if not EMAIL_PATTERN.match(email):
        return {"email": email, "error": "Det ligner ikke en e-mailadresse."}
    password = silo_org.generate_password()
    try:
        username = org.create_account(email, password, group_id)
    except silo_org.OrgError as error:
        return {"email": email, "error": str(error)}
    logger.info("Created the Silo account %s for a new user", username)
    try:
        result = set_up(
            admin,
            username,
            password,
            show_password=show_password,
            language=language,
        )
    except SetupError as error:
        return {
            "email": email,
            "username": username,
            "error": (
                f"Silo-kontoen {username} blev oprettet med adgangskoden "
                f"{password}, men resten fejlede: {error} Brug “Eksisterende "
                "Silo-bruger” med dette login for at prøve igen."
            ),
        }
    notes = list(result.notes)
    set_email(result.onboarding.user, email)
    sent = mail_link(result.onboarding, email)
    notes.append(mail_note(sent))
    return {
        "email": email,
        "username": username,
        "password": password,
        "onboarding": result.onboarding,
        "mail": sent,
        "notes": notes,
    }


# Mail ------------------------------------------------------------------------


def set_email(user, email):
    """Give the account this email address if it has none or another."""
    if email and user.email.lower() != email.lower():
        user.email = email
        user.save(update_fields=["email"])


def link_url(onboarding):
    """The full address of a welcome link."""
    from users import mail

    return mail.absolute(reverse("silo_welcome", args=[onboarding.token]))


# What SiloTrack gives a new user, for the welcome mail
SILOTRACK_BENEFITS = (
    (
        "📺",
        gettext_noop("Fortsæt, hvor du slap"),
        gettext_noop(
            "Se hvad der kører, og hop direkte tilbage i Silo fra din forside."
        ),
    ),
    (
        "✨",
        gettext_noop("Nyt på Silo til dig"),
        gettext_noop("Nye film og serier, valgt ud fra det, du plejer at se."),
    ),
    (
        "🔔",
        gettext_noop("Nye afsnit og kalender"),
        gettext_noop(
            "Se når der er nye afsnit af dine serier, og hvad der kommer snart."
        ),
    ),
    (
        "📊",
        gettext_noop("Statistik og SiloTrack Wrapped"),
        gettext_noop(
            "Hvor meget du har set, dine favoritter og dit år i film og serier."
        ),
    ),
    (
        "🎬",
        gettext_noop("Ønsk film og serier"),
        gettext_noop("Bed om titler, serveren ikke har endnu, og følg dine ønsker."),
    ),
    (
        "💌",
        gettext_noop("Ugens overblik på mail"),
        gettext_noop("Hvad du så, hvad der er populært, og nyt til dig. Kan slås fra."),
    ),
    (
        "🛟",
        gettext_noop("Din historik er gemt"),
        gettext_noop(
            "En kopi af alt, du har set og bedømt, også hvis noget går galt i Silo."
        ),
    ),
)


def mail_link(onboarding, email=None, kind="welcome"):
    """Mail a welcome link to the user; return the logged mail or None."""
    from users import mail
    from users.models import MailMessage

    email = email or onboarding.user.email
    if not email:
        return None
    password_mail = kind == MailMessage.Kind.PASSWORD
    return mail.send(
        email,
        kind,
        "Dit nye login til Silo" if password_mail else "Velkommen til Silo",
        "mail/password.html" if password_mail else "mail/welcome.html",
        {
            "url": link_url(onboarding),
            "username": onboarding.silo_username,
            "expires": timezone.localtime(onboarding.expires_at),
            "preheader": "Dit login og hjælp til at komme i gang",
        },
        user=onboarding.user,
        onboarding=onboarding,
    )


def mail_note(sent):
    if sent is None:
        return "Der blev ikke sendt nogen mail: brugeren har ingen e-mailadresse."
    if sent.status == "failed":
        return f"Mailen blev ikke sendt: {sent.detail}"
    return f"Velkomstlinket er sendt til {sent.to}."


def welcome_existing(admin, user, language=""):
    """A new welcome link for a user who already has an account; mail it if possible.

    Used for users who never got a welcome mail. The page shows the Silo
    password when SiloTrack has it saved, and the Jellyfin details from
    an earlier link. Older links stop working. Return (onboarding, mail or None).
    """
    set_language(user, language)
    login = stored_password(user)
    last = SiloOnboarding.objects.filter(user=user).first()
    SiloOnboarding.objects.filter(user=user, revoked=False).update(
        revoked=True, password=""
    )
    silo_username = (login[1] if login else "") or user.silo_username or user.username
    onboarding = SiloOnboarding.objects.create(
        token=secrets.token_urlsafe(24),
        user=user,
        silo_username=silo_username,
        password=import_helpers.encrypt(login[0]) if login else "",
        account_created=True,
        jellyfin_url=last.jellyfin_url if last else "",
        jellyfin_server_name=last.jellyfin_server_name if last else "",
        jellyfin_username=(last.jellyfin_username if last else "") or silo_username,
        jellyfin_uses_silo_password=last.jellyfin_uses_silo_password if last else True,
        extra_accounts=last.extra_accounts if last else [],
        created_by=admin,
        expires_at=timezone.now() + timedelta(days=LINK_DAYS),
    )
    sent = mail_link(onboarding) if user.email else None
    logger.info("%s made a welcome link for %s", admin, user.username)
    return onboarding, sent


def welcome_mail_sent(user):
    """The latest welcome mail that reached the user's mail server, or None."""
    from users.models import MailMessage

    return (
        MailMessage.objects.filter(
            Q(user=user) | Q(onboarding__user=user),
            kind=MailMessage.Kind.WELCOME,
        )
        .exclude(status="failed")
        .order_by("-created_at")
        .first()
    )


def reset_password(admin, user, password, *, email=None):
    """Give the user a new password here and a new welcome link with it.

    The admin has already set the same password in Silo. The account takes
    it at once, it is kept for Silo changes, older links stop working, and
    the new link is mailed when the user has an address.
    Return (onboarding, mail or None).
    """
    from users.models import MailMessage

    if len(password) < 8:
        raise SetupError("Adgangskoden skal være mindst 8 tegn.")
    if email is not None:
        email = email.strip().lower()
        if email and not EMAIL_PATTERN.match(email):
            raise SetupError("Det ligner ikke en e-mailadresse.")
        set_email(user, email)
    user.set_password(password)
    user.save(update_fields=["password"])
    remember_password(user, password)
    SiloOnboarding.objects.filter(user=user, revoked=False).update(
        revoked=True,
        password="",
    )
    last = SiloOnboarding.objects.filter(user=user).first()
    onboarding = SiloOnboarding.objects.create(
        token=secrets.token_urlsafe(24),
        user=user,
        silo_username=user.silo_username or user.username,
        password=import_helpers.encrypt(password),
        account_created=True,
        jellyfin_url=last.jellyfin_url if last else "",
        jellyfin_server_name=last.jellyfin_server_name if last else "",
        jellyfin_username=(last.jellyfin_username if last else "")
        or user.silo_username
        or user.username,
        jellyfin_uses_silo_password=last.jellyfin_uses_silo_password if last else True,
        extra_accounts=last.extra_accounts if last else [],
        created_by=admin,
        expires_at=timezone.now() + timedelta(days=LINK_DAYS),
    )
    sent = mail_link(onboarding, kind=MailMessage.Kind.PASSWORD)
    logger.info("%s gave %s a new password", admin, user.username)
    return onboarding, sent
