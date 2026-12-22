import ipaddress
import socket
from urllib.parse import urlsplit

import apprise
from allauth.account.forms import LoginForm, SignupForm
from django import forms
from django.conf import settings
from django.contrib.auth.forms import PasswordChangeForm
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from users.push import _is_private_or_reserved_ip

from .models import User

DISALLOWED_APPRISE_SCHEMES = frozenset(
    {
        "file",
        "dbus",
        "gnome",
        "kde",
        "macosx",
        "windows",
        "growl",
        "syslog",
        "rsyslog",
    }
)
_HTTP_LIKE_APPRISE_SCHEMES = frozenset(
    {"http", "https", "json", "jsons", "xml", "xmls", "form", "forms"}
)


def validate_apprise_url(url):
    """Reject dangerous/local Apprise schemes and private/loopback/metadata targets."""
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    base_scheme = scheme.split("+", 1)[0]
    if (
        scheme in DISALLOWED_APPRISE_SCHEMES
        or base_scheme in DISALLOWED_APPRISE_SCHEMES
    ):
        msg = _("URL scheme '%(scheme)s' is not allowed.") % {"scheme": scheme}
        raise ValidationError(msg)

    if getattr(settings, "APPRISE_ALLOW_PRIVATE", False):
        return

    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        return

    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        msg = _("'%(url)s' targets a disallowed local or private address.") % {
            "url": url
        }
        raise ValidationError(msg)

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if _is_private_or_reserved_ip(ip):
            msg = _("'%(url)s' targets a disallowed local or private address.") % {
                "url": url
            }
            raise ValidationError(msg)
        return

    if "." in host or base_scheme in _HTTP_LIKE_APPRISE_SCHEMES:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return
        for _family, _socktype, _proto, _canonname, sockaddr in infos:
            try:
                resolved = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                continue
            if _is_private_or_reserved_ip(resolved):
                msg = _("'%(url)s' targets a disallowed local or private address.") % {
                    "url": url,
                }
                raise ValidationError(msg)


class CustomLoginForm(LoginForm):
    """Custom login form for django-allauth."""

    def __init__(self, *args, **kwargs):
        """Remove email field and change password2 label."""
        super().__init__(*args, **kwargs)

        self.fields["login"].widget.attrs["placeholder"] = _("Enter your username")

        self.fields["password"].widget.attrs["placeholder"] = _("Enter your password")


class CustomSignupForm(SignupForm):
    """Custom signup form for django-allauth."""

    def __init__(self, *args, **kwargs):
        """Remove email field and change password2 label."""
        super().__init__(*args, **kwargs)

        del self.fields["email"]

        # Change label and placeholder for password2 field
        self.fields["password2"].label = _("Confirm Password")
        self.fields["password2"].widget.attrs["placeholder"] = _(
            "Confirm your password"
        )


class UserUpdateForm(forms.ModelForm):
    """Custom form for updating username."""

    def clean(self):
        """Check if the user is demo before changing the password."""
        cleaned_data = super().clean()
        if self.instance.is_demo:
            msg = _("Changing the username is not allowed for the demo account.")
            self.add_error("username", msg)
        return cleaned_data

    def __init__(self, *args, **kwargs):
        """Add crispy form helper to add submit button."""
        super().__init__(*args, **kwargs)
        self.fields["username"].help_text = None

    class Meta:
        """Username, email and profile privacy."""

        model = User
        fields = ["username", "email", "profile_private"]


class PasswordChangeForm(PasswordChangeForm):
    """Custom form for changing password."""

    def clean(self):
        """Check if the user is demo before changing the password."""
        cleaned_data = super().clean()
        if self.user.is_demo:
            msg = _("Changing the password is not allowed for the demo account.")
            self.add_error("new_password2", msg)
        return cleaned_data

    def __init__(self, *args, **kwargs):
        """Remove autofocus from password change form."""
        super().__init__(*args, **kwargs)
        self.fields["old_password"].widget.attrs.pop("autofocus", None)
        self.fields["new_password1"].help_text = None


class NotificationSettingsForm(forms.ModelForm):
    """Form for notification settings."""

    class Meta:
        """Form fields for notification settings."""

        model = User
        fields = [
            "notification_urls",
            "daily_digest_enabled",
            "release_notifications_enabled",
            "weekly_digest_enabled",
        ]
        widgets = {
            "notification_urls": forms.Textarea(
                attrs={
                    "rows": 5,
                    "wrap": "off",
                    "placeholder": "discord://webhook_id/webhook_token\ntgram://bot_token/chat_id",
                },
            ),
        }

    def clean_notification_urls(self):
        """Validate that each URL is a valid, safe Apprise URL."""
        notification_urls = self.cleaned_data.get("notification_urls", "")

        if not notification_urls.strip():
            return notification_urls

        # Create Apprise instance for validation
        apobj = apprise.Apprise()

        # Check each URL
        urls = [url.strip() for url in notification_urls.splitlines() if url.strip()]

        for url in urls:
            validate_apprise_url(url)
            if not apobj.add(url):
                message = _("'%(url)s' is not a valid Apprise URL.") % {"url": url}
                raise ValidationError(message)

        return notification_urls
