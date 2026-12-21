"""Example FAQ in English for a Yamtrack + Silo deployment.

Replace these example questions and answers with text tailored to your own
server. Keeps the same structure as app/faq.py.
"""

from django.conf import settings
from django.urls import reverse


def sections(integrations, latest, wrapped, app_name="MediaTracker"):
    """Return example user FAQ sections in English."""
    silo_url = settings.SILO_URL
    server_name = getattr(settings, "SERVER_NAME", "Silo") or "Silo"
    silo_link = (
        f'<a href="{silo_url}" target="_blank" rel="noopener">{server_name}</a>'
        if silo_url
        else server_name
    )
    return [
        {
            "id": "kom-i-gang",
            "title": "Getting started",
            "items": [
                (
                    f"What is {app_name}?",
                    f"{app_name} is an example personal media diary connected to "
                    f"{silo_link}. Films and episodes you watch in Silo are "
                    "recorded automatically so you can view your history, "
                    "statistics, ratings and planned titles. It is built on the "
                    "open-source Yamtrack project and adapted for Silo.",
                ),
                (
                    "How do I create an account?",
                    "On the sign-in page, users with a Silo account can register "
                    "using a Silo API key created in Silo (Settings → API keys). "
                    "Paste the key, choose a username and password, and select "
                    "your Silo profile.",
                ),
                (
                    "What happens after connecting Silo?",
                    f"Once connected, {app_name} automatically tracks what you "
                    "watch going forward. To import earlier history, use "
                    f'<b>Import history from Silo</b> under <a href="{integrations}">'
                    "Settings → Integrations</a>.",
                ),
                (
                    "Which media types are supported?",
                    "The server administrator configures visible media types via "
                    "environment settings (by default films, series, anime and "
                    "books).",
                ),
            ],
        },
        {
            "id": "synkronisering",
            "title": "Syncing with Silo",
            "items": [
                (
                    "How does Silo activity sync?",
                    "An optional bridge service relays watch activity continuously, "
                    f"and {app_name} also runs periodic catch-up syncs for watch "
                    "history, ratings and your watchlist.",
                ),
                (
                    "What does “Import history from Silo” do?",
                    "It imports your existing Silo watch history in one pass "
                    "without creating duplicates. You can also export tracked "
                    "history back to Silo.",
                ),
                (
                    "Are ratings and watchlists synced?",
                    "Yes, in both directions when rating and watchlist sync are "
                    "enabled under Integrations.",
                ),
                (
                    "What if my Silo key expires or is rejected?",
                    "A notice appears under Integrations and syncing pauses until "
                    "you reconnect with a new key. Existing tracked history is "
                    "preserved.",
                ),
            ],
        },
        {
            "id": "forsiden",
            "title": "Home, Discover and friends",
            "items": [
                (
                    "What is shown on Home and Discover?",
                    "Home surfaces what you are watching now, upcoming episodes "
                    "and personalised suggestions from your Silo catalog. Visit "
                    f'<a href="{latest}">Latest tracked</a> to verify recently '
                    "synced watches.",
                ),
                (
                    "How do friends and sharing work?",
                    f'Under <a href="{reverse("friends")}">Friends</a> you can '
                    "connect with other users, share lists and recommend titles. "
                    "Activity sharing can be turned off at any time.",
                ),
                (
                    "How do notifications, email and language work?",
                    "Push notifications, weekly digest emails and interface "
                    "language (Danish or English) can be configured under Settings.",
                ),
                (
                    "What is the yearly summary (Wrapped)?",
                    f'<a href="{wrapped}">Year Wrapped</a> summarises the films, '
                    "episodes, estimated hours and favourite genres you watched "
                    "during the year.",
                ),
            ],
        },
    ]
