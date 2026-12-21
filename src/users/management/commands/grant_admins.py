"""Give the accounts named in ADMIN_USERNAMES access to the admin site."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    """Make the ADMIN_USERNAMES accounts staff and superusers.

    Runs at every container start, after migrations. It only grants access;
    removing a name from ADMIN_USERNAMES does not take access away (do that
    from the admin's user page).
    """

    help = "Give the accounts in ADMIN_USERNAMES admin access."

    def handle(self, *args, **options):  # noqa: ARG002
        """Promote each listed account that exists."""
        user_model = get_user_model()
        for username in settings.ADMIN_USERNAMES:
            user = user_model.objects.filter(username=username).first()
            if user is None:
                self.stdout.write(f"grant_admins: no account named {username!r}")
                continue
            if user.is_staff and user.is_superuser:
                continue
            user.is_staff = True
            user.is_superuser = True
            user.save(update_fields=["is_staff", "is_superuser"])
            self.stdout.write(f"grant_admins: {username} now has admin access")
