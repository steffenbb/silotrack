from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import Group
from django.db.models import Field

from users.models import User


class CustomUserCreationForm(UserCreationForm):
    """A custom user creation form that only includes the username field."""

    class Meta:
        """Meta class for the custom user creation form."""

        model = User
        fields = ("username",)


# The user's many settings, grouped by the start of the field name
SECTION_ORDER = ("Konto", "Silo", "Medietyper", "Visning", "Beskeder", "Forbindelser")
SECTION_BY_PREFIX = {
    **dict.fromkeys(("first", "last", "email", "is", "date", "profile"), "Konto"),
    "silo": "Silo",
    **dict.fromkeys(
        (
            "home",
            "tv",
            "season",
            "movie",
            "anime",
            "manga",
            "game",
            "book",
            "comic",
            "boardgame",
            "lists",
            "list",
            "calendar",
        ),
        "Medietyper",
    ),
    **dict.fromkeys(
        (
            "clickable",
            "obfuscate",
            "quick",
            "time",
            "week",
            "language",
            "progress",
            "hide",
            "show",
            "watch",
        ),
        "Visning",
    ),
    **dict.fromkeys(
        ("notification", "release", "daily", "weekly", "permission"),
        "Beskeder",
    ),
    **dict.fromkeys(("token", "plex", "jellyfin"), "Forbindelser"),
}


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    """Custom admin interface for the User model."""

    add_form = CustomUserCreationForm
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("username", "password1", "password2"),
            },
        ),
    )
    list_display = ("username", "is_staff", "is_active", "is_demo", "last_login")
    list_filter = ("is_staff", "is_active", "is_demo")

    def get_fieldsets(self, _, obj=None):
        """Customize the fieldsets for the User model in the admin interface."""
        if not obj:
            return self.add_fieldsets

        fieldsets = [
            (None, {"fields": ("username", "password")}),
            ("Adgang", {"fields": ("is_staff", "is_active")}),
        ]

        field_groups = {}
        for field in User._meta.get_fields():
            if not isinstance(field, Field):
                continue

            # Skip fields already included
            if field.name in {"username", "password", "is_staff", "is_active", "id"}:
                continue

            prefix = field.name.split("_")[0]
            section = SECTION_BY_PREFIX.get(prefix, "Andet")
            field_groups.setdefault(section, []).append(field.name)

        # Closed by default: the user's page is otherwise very long
        for section in (*SECTION_ORDER, "Andet"):
            if section in field_groups:
                fieldsets.append(
                    (
                        section,
                        {
                            "fields": tuple(field_groups[section]),
                            "classes": ("collapse",),
                        },
                    ),
                )

        return fieldsets

    search_fields = ("username",)
    ordering = ("username",)


admin.site.unregister(Group)
