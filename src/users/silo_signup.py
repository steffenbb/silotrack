"""Sign-up for Silo users: a working Silo API key is the invitation.

Open registration stays off (REGISTRATION=False). Anyone with an account on
the Silo server can still join by pasting a key from it, which also connects
their Silo profile in the same step.
"""

import logging

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model, login, password_validation
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods

from integrations import silo
from integrations.imports import helpers as import_helpers
from users import views as user_views

logger = logging.getLogger(__name__)

# Sign-up attempts allowed per address per hour. Each attempt calls Silo.
ATTEMPTS_PER_HOUR = 10


class SiloSignupForm(forms.Form):
    """Account details plus the Silo API key that proves Silo membership."""

    username = forms.CharField(label=gettext_lazy("Username"), max_length=150)
    password1 = forms.CharField(
        label=gettext_lazy("Password"),
        widget=forms.PasswordInput,
    )
    password2 = forms.CharField(
        label=gettext_lazy("Password (again)"),
        widget=forms.PasswordInput,
    )
    silo_api_key = forms.CharField(
        label=gettext_lazy("Silo API key"),
        widget=forms.PasswordInput,
    )

    def clean_username(self):
        """Refuse names that are taken or invalid."""
        username = self.cleaned_data["username"].strip()
        user_model = get_user_model()
        user_model.username_validator(username)
        if user_model.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError(_("That username is taken."))
        return username

    def clean(self):
        """Check that both passwords match and are strong enough."""
        cleaned = super().clean()
        password1 = cleaned.get("password1")
        if password1 and password1 != cleaned.get("password2"):
            self.add_error("password2", _("The passwords do not match."))
        elif password1:
            try:
                password_validation.validate_password(
                    password1,
                    get_user_model()(username=cleaned.get("username", "")),
                )
            except forms.ValidationError as error:
                self.add_error("password1", error)
        return cleaned


def _too_many_attempts(request):
    from django.conf import settings  # noqa: PLC0415

    address = (
        (request.META.get("HTTP_X_REAL_IP") if getattr(settings, "IS_PROD", False) else None)
        or request.META.get("REMOTE_ADDR", "unknown")
    )
    key = f"silo-signup-attempts-{address}"
    attempts = cache.get_or_set(key, 0, timeout=60 * 60)
    if attempts >= ATTEMPTS_PER_HOUR:
        return True
    cache.incr(key)
    return False


def _check_key(form, api_key):
    """Return the key's profiles if it can back a new account, else None."""
    try:
        profiles = silo.list_profiles(api_key)
        if not profiles:
            form.add_error(
                "silo_api_key",
                _("This API key cannot act as any Silo profile."),
            )
            return None
        missing = silo.missing_scopes(api_key, profiles[0].id)
    except silo.SiloError as error:
        form.add_error("silo_api_key", str(error))
        return None

    if missing:
        form.add_error(
            "silo_api_key",
            _("This API key is missing the %(scopes)s scope(s).")
            % {"scopes": ", ".join(missing)},
        )
        return None

    taken = get_user_model().objects.filter(
        silo_profile_id__in=[profile.id for profile in profiles],
    )
    if len(profiles) == 1 and taken.exists():
        form.add_error(
            "silo_api_key",
            _(
                "This Silo profile already has an account here. Sign in instead, "
                "or reset your password.",
            ),
        )
        return None
    return profiles


@login_not_required
@require_http_methods(["GET", "POST"])
def silo_signup(request):
    """Create an account for a Silo user and connect their profile."""
    if not settings.SILO_SIGNUP:
        raise Http404
    if request.user.is_authenticated:
        return redirect("home")

    form = SiloSignupForm(request.POST or None)
    if request.method == "POST":
        if _too_many_attempts(request):
            form.add_error(None, _("Too many attempts. Try again in an hour."))
        elif form.is_valid():
            api_key = form.cleaned_data["silo_api_key"].strip()
            profiles = _check_key(form, api_key)
            if profiles is not None:
                user = get_user_model().objects.create_user(
                    username=form.cleaned_data["username"],
                    password=form.cleaned_data["password1"],
                )
                login(
                    request,
                    user,
                    backend="django.contrib.auth.backends.ModelBackend",
                )
                logger.info("Created account %s from a Silo API key", user.username)
                choices = [{"id": p.id, "name": p.name} for p in profiles]
                if len(choices) == 1:
                    user_views.save_silo_connection(request, api_key, choices[0])
                    return redirect("home")
                # An account-wide key: the user picks their profile next.
                request.session[user_views.SILO_PENDING_SESSION_KEY] = {
                    "api_key": import_helpers.encrypt(api_key),
                    "profiles": choices,
                }
                return redirect("integrations")

    return render(request, "account/silo_signup.html", {"form": form})
