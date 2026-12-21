"""Sidebar badges rendered into the page, so it needs no extra requests."""

from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def friend_requests_badge(context):
    """Unanswered friend requests: one cheap count in the database."""
    from friends import services  # noqa: PLC0415

    return services.requests_badge_html(context["request"].user)


@register.simple_tag(takes_context=True)
def silo_unread_badge(context):
    """Unread Silo messages if already known, else None (fetched after load)."""
    from integrations import silo_notifications as notes  # noqa: PLC0415

    count = notes.cached_unread_count(context["request"].user)
    if count is None:
        return None
    return notes.badge_html(count)
