"""Give every account whose Silo key lacks a scope a new key."""

from django.core.management.base import BaseCommand

from users import silo_onboarding


class Command(BaseCommand):
    """Renew the Silo keys that lack a scope."""

    help = "Give every account whose Silo key lacks a scope a new key."

    def handle(self, *_args, **_options):
        """Renew the keys and print the counts."""
        counts = silo_onboarding.renew_keys_lacking_scopes()
        self.stdout.write(
            "Renewed {renewed}, already fine {current}, waiting for sign-in "
            "{waiting}, failed {failed}".format(
                **counts,
            ),
        )
