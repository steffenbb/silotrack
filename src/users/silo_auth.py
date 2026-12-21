"""Sign in to TrackHyggeren with the Silo password.

Accounts set up from a Silo login know their Silo username. This backend
comes first: it asks Silo whether the password is right. If Silo accepts
it, TrackHyggeren takes that password too, so the two never drift apart,
and while signed in to Silo it renews a key that stopped working or lacks
the request and notification scopes. If Silo refuses or cannot be
reached, the next backend checks the TrackHyggeren password as usual.
"""

import logging

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend

from integrations import silo, silo_onboard

logger = logging.getLogger(__name__)


class SiloPasswordBackend(ModelBackend):
    """Check a password with Silo for accounts linked to a Silo login."""

    def authenticate(self, request, username=None, password=None, **kwargs):  # noqa: ARG002
        """Return the user if Silo accepts the password, else None."""
        if not username or not password:
            return None
        user = (
            get_user_model()
            .objects.filter(username__iexact=username)
            .exclude(silo_username="", silo_profile_id="")
            .first()
        )
        if user is None or not self.user_can_authenticate(user):
            return None
        # Accounts connected with an API key may not know their Silo login
        # name yet; their TrackHyggeren username is the best guess
        silo_username = user.silo_username or username
        try:
            with silo_onboard.SiloSession(silo_username, password) as session:
                profile_ids = {str(p["id"]) for p in session.profiles}
                if user.silo_profile_id and user.silo_profile_id not in profile_ids:
                    # Not this Silo login's profile: do not treat it as theirs
                    return None
                if not user.silo_username:
                    user.silo_username = session.account.username
                    user.save(update_fields=["silo_username"])
                _repair_key(user, session)
        except silo.SiloError:
            return None
        # Silo accepted it: this is the password now, here too
        if not user.check_password(password):
            user.set_password(password)
            user.save(update_fields=["password"])
        _remember(user, password)
        logger.info("%s signed in with their Silo password", user.username)
        return user


def _repair_key(user, session):
    """Replace the user's Silo key if it no longer works or lacks scopes."""
    # Imported here: users.silo_onboarding imports the user model
    from users import silo_onboarding  # noqa: PLC0415

    silo_onboarding.ensure_key(user, session)


def _remember(user, password):
    """Keep the Silo password for admin changes to the user's Silo setup."""
    from users import silo_onboarding  # noqa: PLC0415

    silo_onboarding.remember_password(user, password)
