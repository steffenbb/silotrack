"""The TrackHyggeren admin's tabs: one place that says where every page lives."""

import functools
import hashlib
from pathlib import Path

from django import template
from django.conf import settings
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.urls import NoReverseMatch, reverse

register = template.Library()

# Each tab: its pages as (admin URL name, label). The first page is where the
# tab goes. "also" lists pages that belong to the tab without a sub-tab.
TABS = (
    {
        "key": "overview",
        "label": "Oversigt",
        "icon": "🏠",
        "pages": (("index", "Oversigt"),),
    },
    {
        "key": "users",
        "label": "Brugere",
        "icon": "👤",
        "pages": (
            ("trackhyggeren_onboarding", "Opret bruger"),
            ("trackhyggeren_links", "Velkomstlinks"),
            ("trackhyggeren_users", "Konti"),
            ("trackhyggeren_mails", "Mails"),
        ),
        "also": ("trackhyggeren_account",),
    },
    {
        "key": "silo",
        "label": "Silo",
        "icon": "🎬",
        "pages": (
            ("trackhyggeren_silo_groups", "Grupper"),
            ("trackhyggeren_silo_preset", "Startskærm"),
            ("trackhyggeren_silo_connection", "Forbindelse"),
        ),
        "also": ("trackhyggeren_silo_person",),
    },
    {
        "key": "ops",
        "label": "Drift",
        "icon": "📈",
        "pages": (
            ("trackhyggeren_now_watching", "Ser nu"),
            ("trackhyggeren_statistics", "Statistik"),
            ("trackhyggeren_health", "Systemhelbred"),
        ),
    },
    {
        "key": "more",
        "label": "Mere",
        "icon": "⋯",
        "pages": (("trackhyggeren_database", "Database"),),
        "links": (("faq", "FAQ ↗", "#admin"),),
    },
)


def _url(name):
    try:
        return reverse(f"admin:{name}")
    except NoReverseMatch:
        return ""


def _active(url_name):
    for tab in TABS:
        names = [name for name, _label in tab["pages"]] + list(tab.get("also", ()))
        if url_name in names:
            return tab["key"]
    # Django's own pages (tables, password change) belong under More
    return "more"


@register.inclusion_tag("admin/partials/th_nav.html", takes_context=True)
def th_admin_nav(context):
    """Render the tabs and the current tab's sub-tabs."""
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    url_name = match.url_name if match else ""
    active = _active(url_name)
    tabs = []
    for tab in TABS:
        pages = [
            {"url": _url(name), "label": label, "active": name == url_name}
            for name, label in tab["pages"]
        ]
        for name, label, anchor in tab.get("links", ()):
            try:
                pages.append(
                    {"url": reverse(name) + anchor, "label": label, "active": False},
                )
            except NoReverseMatch:
                continue
        tabs.append(
            {
                "label": tab["label"],
                "icon": tab["icon"],
                "url": pages[0]["url"],
                "active": tab["key"] == active,
                "pages": pages,
            },
        )
    current = next(tab for tab in tabs if tab["active"])
    return {"tabs": tabs, "current": current}


@register.simple_tag
def th_static(path):
    """A static file's URL with a short hash of its content.

    The server tells browsers to keep static files for 30 days, so without
    this a phone keeps showing the old admin styles after a deploy.
    """
    return f"{static(path)}?v={_file_hash(path)}"


@functools.lru_cache(maxsize=32)
def _file_hash(path):
    found = finders.find(path) or Path(settings.STATIC_ROOT) / path
    if not Path(found).is_file():
        return "0"
    with open(found, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()[:10]
