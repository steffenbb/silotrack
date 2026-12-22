"""Tidy Django's own admin pages: Danish titles, no unused tables.

Runs from AppConfig.ready, after the admin has found every app's tables
(django.contrib.admin comes before "app" in INSTALLED_APPS).
"""

import contextlib

from django.contrib import admin
from django.contrib.admin.exceptions import NotRegistered

# Tables SiloTrack never uses: hidden media types and unused schedules
UNUSED = (
    ("app", "boardgame"),
    ("app", "book"),
    ("app", "comic"),
    ("app", "game"),
    ("app", "manga"),
    ("django_celery_beat", "clockedschedule"),
    ("django_celery_beat", "solarschedule"),
    ("django_celery_results", "groupresult"),
    ("socialaccount", "socialtoken"),
)

# Danish names (singular, plural) for the tables that stay
NAMES = {
    ("app", "item"): ("titel", "Titler"),
    ("app", "movie"): ("film", "Film"),
    ("app", "tv"): ("serie", "Serier"),
    ("app", "season"): ("sæson", "Sæsoner"),
    ("app", "episode"): ("afsnit", "Afsnit"),
    ("app", "anime"): ("anime", "Anime"),
    ("app", "usermessage"): ("besked", "Beskeder"),
    ("events", "event"): ("udgivelse", "Udgivelser i kalenderen"),
    ("lists", "customlist"): ("liste", "Lister"),
    ("lists", "customlistitem"): ("listepunkt", "Listepunkter"),
    ("users", "user"): ("bruger", "Brugere (alle felter)"),
    ("django_celery_beat", "periodictask"): ("planlagt job", "Planlagte job"),
    ("django_celery_beat", "crontabschedule"): ("tidsplan", "Tidsplaner"),
    ("django_celery_beat", "intervalschedule"): ("interval", "Intervaller"),
    ("django_celery_results", "taskresult"): ("jobresultat", "Jobresultater"),
    ("account", "emailaddress"): ("e-mailadresse", "E-mailadresser"),
    ("socialaccount", "socialapp"): ("login-app", "Login-apps"),
    ("socialaccount", "socialaccount"): ("ekstern konto", "Eksterne konti"),
}

# The groups the Database page shows them in, in order
SECTIONS = (
    (
        "Titler og historik",
        (
            ("app", "item"),
            ("app", "movie"),
            ("app", "tv"),
            ("app", "season"),
            ("app", "episode"),
            ("app", "anime"),
        ),
    ),
    (
        "Brugere",
        (
            ("users", "user"),
            ("account", "emailaddress"),
            ("socialaccount", "socialaccount"),
            ("socialaccount", "socialapp"),
        ),
    ),
    (
        "Lister, kalender og beskeder",
        (
            ("lists", "customlist"),
            ("lists", "customlistitem"),
            ("events", "event"),
            ("app", "usermessage"),
        ),
    ),
    (
        "Baggrundsjob",
        (
            ("django_celery_beat", "periodictask"),
            ("django_celery_beat", "crontabschedule"),
            ("django_celery_beat", "intervalschedule"),
            ("django_celery_results", "taskresult"),
        ),
    ),
)


def _name(opts):
    return NAMES.get((opts.app_label, opts.model_name))


class DanishTitles:
    """Page titles from NAMES instead of Django's English table names."""

    def changelist_view(self, request, extra_context=None):
        names = _name(self.opts)
        if names:
            extra_context = {"title": names[1], **(extra_context or {})}
        return super().changelist_view(request, extra_context)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        names = _name(self.opts)
        if names:
            verb = "Ret" if object_id else "Tilføj"
            extra_context = {"title": f"{verb} {names[0]}", **(extra_context or {})}
        return super().changeform_view(request, object_id, form_url, extra_context)


# Tables too big for a dropdown on an edit page
BIG_TABLES = {"app", "events", "lists"}


def search_big_relations(model_admin, site=admin.site):
    """Pick big related rows with a search box instead of a huge dropdown.

    A dropdown listing every title made each edit page 1.5 MB and 6-8 s.
    Relations to a table with a searchable admin get an autocomplete box,
    others a plain id field with a lookup button.
    """
    autocomplete = list(model_admin.autocomplete_fields)
    raw_id = list(model_admin.raw_id_fields)
    for field in model_admin.model._meta.get_fields():
        if field.auto_created or not (field.many_to_one or field.many_to_many):
            continue
        related = field.related_model
        if related is None or related._meta.app_label not in BIG_TABLES:
            continue
        if field.name in autocomplete or field.name in raw_id:
            continue
        related_admin = site._registry.get(related)
        if related_admin is not None and related_admin.search_fields:
            autocomplete.append(field.name)
        else:
            raw_id.append(field.name)
    model_admin.autocomplete_fields = tuple(autocomplete)
    model_admin.raw_id_fields = tuple(raw_id)


def tidy(site=admin.site):
    """Unregister unused tables, give the rest Danish titles and search boxes."""
    for model_admin in site._registry.values():
        search_big_relations(model_admin, site)
    for model in list(site._registry):
        key = (model._meta.app_label, model._meta.model_name)
        if key in UNUSED:
            with contextlib.suppress(NotRegistered):
                site.unregister(model)
            continue
        model_admin = site._registry[model]
        if key in NAMES and not isinstance(model_admin, DanishTitles):
            # A subclass of the admin's own class with the titles mixed in
            model_admin.__class__ = type(
                f"Danish{type(model_admin).__name__}",
                (DanishTitles, type(model_admin)),
                {},
            )


def sections(site=admin.site):
    """The Database page: [(heading, [{name, url, add_url}])]."""
    from django.urls import NoReverseMatch, reverse

    by_key = {(m._meta.app_label, m._meta.model_name): m for m in site._registry}
    result = []
    for heading, keys in SECTIONS:
        rows = []
        for key in keys:
            if key not in by_key:
                continue
            try:
                url = reverse(f"admin:{key[0]}_{key[1]}_changelist")
            except NoReverseMatch:
                continue
            rows.append({"name": NAMES[key][1], "url": url})
        if rows:
            result.append((heading, rows))
    return result
