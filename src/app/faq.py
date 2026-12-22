"""Example FAQ page for a Yamtrack + Silo deployment.

Replace these example questions and answers with text tailored to your own
server. Answers are fixed server-side strings and may contain simple HTML
(links, lists, bold). The admin section is only shown to staff.
"""

from email.utils import parseaddr

from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils import translation

from app import faq_en


def _app_name():
    return getattr(settings, "APP_NAME", "MediaTracker") or "MediaTracker"


def sections(user):
    """Return the FAQ as a list of sections, each with questions and answers."""
    integrations = reverse("integrations")
    latest = reverse("latest_tracked")
    app_name = _app_name()
    if not (translation.get_language() or "da").startswith("da"):
        faq = faq_en.sections(
            integrations, latest, reverse("wrapped"), app_name=app_name
        )
    else:
        faq = _danish(integrations, latest, app_name)
    _add_admin(user, faq, app_name)
    return faq


def _server_name():
    return getattr(settings, "SERVER_NAME", "Silo") or "Silo"


def _danish(integrations, latest, app_name):
    """Example user FAQ sections in Danish."""
    silo_url = settings.SILO_URL
    server_name = _server_name()
    silo_link = (
        f'<a href="{silo_url}" target="_blank" rel="noopener">{server_name}</a>'
        if silo_url
        else server_name
    )
    return [
        {
            "id": "kom-i-gang",
            "title": "Kom i gang",
            "items": [
                (
                    f"Hvad er {app_name}?",
                    f"{app_name} er et eksempel på en personlig mediedagbog til "
                    f"{silo_link}. Film og afsnit, du ser i Silo, registreres "
                    "automatisk, så du kan følge din historik, statistik, "
                    "bedømmelser og planlagte titler. Projektet bygger på det "
                    "åbne projekt Yamtrack og er tilpasset til Silo.",
                ),
                (
                    "Hvordan opretter jeg en konto?",
                    "På login-siden kan brugere med en Silo-konto oprette sig med "
                    "en Silo API-nøgle fra Silo (Indstillinger → API-nøgler). "
                    "Indsæt nøglen, vælg brugernavn og adgangskode, og vælg din "
                    "Silo-profil.",
                ),
                (
                    "Hvad sker der, når jeg har forbundet Silo?",
                    f"Når forbindelsen er sat op, følger {app_name} automatisk med "
                    "i det, du ser fremover. Vil du også hente tidligere historik, "
                    f'kan du bruge <b>Importér historik fra Silo</b> under <a href="{integrations}">'
                    "Indstillinger → Integrationer</a>.",
                ),
                (
                    "Hvilke medietyper kan følges?",
                    "Administratoren vælger via serverindstillingerne, hvilke "
                    "medietyper der er synlige (som udgangspunkt film, serier, "
                    "anime og bøger).",
                ),
            ],
        },
        {
            "id": "synkronisering",
            "title": "Synkronisering med Silo",
            "items": [
                (
                    "Hvordan synkroniseres visninger fra Silo?",
                    "En separat bro-tjeneste kan sende nye visninger løbende, og "
                    f"{app_name} laver desuden en periodisk gennemgang for at fange "
                    "visninger, bedømmelser og huskeliste.",
                ),
                (
                    "Hvad gør “Importér historik fra Silo”?",
                    "Knappen henter din eksisterende visningshistorik fra Silo på "
                    "én gang uden at oprette dubletter. Du kan også eksportere din "
                    "historik tilbage til Silo den anden vej.",
                ),
                (
                    "Bliver bedømmelser og huskeliste synkroniseret?",
                    "Ja, begge veje, når indstillingerne for bedømmelser og "
                    "huskeliste er slået til under Integrationer.",
                ),
                (
                    "Hvad hvis min Silo-nøgle udløber eller afvises?",
                    "Der vises en besked under Integrationer, og synkroniseringen "
                    "sættes på pause, indtil du forbinder igen med en ny nøgle. "
                    "Din eksisterende historik bliver liggende.",
                ),
            ],
        },
        {
            "id": "forsiden",
            "title": "Forside, Opdag og venner",
            "items": [
                (
                    "Hvad vises på forsiden og under Opdag?",
                    "Forsiden samler det, du ser lige nu, næste afsnit, kommende "
                    "udsendelser og personlige anbefalinger ud fra Silo-kataloget. "
                    f'Under <a href="{latest}">Senest registreret</a> kan du se '
                    "dine nyeste registrerede visninger.",
                ),
                (
                    "Hvordan fungerer venner og deling?",
                    f'Under <a href="{reverse("friends")}">Venner</a> kan brugere '
                    "finde hinanden, dele lister og anbefale titler. Du kan til "
                    "enhver tid skjule din aktivitet under Venner.",
                ),
                (
                    "Hvordan fungerer notifikationer, mail og sprog?",
                    "Push-notifikationer, ugentlig mail-oversigt og sprogvalg "
                    "(dansk eller engelsk) kan tilpasses under Indstillinger.",
                ),
                (
                    "Hvad er årsoversigten (Wrapped)?",
                    f'<a href="{reverse("wrapped")}">Årsoversigten</a> viser en '
                    "opsummering af årets sete film, serier, timer og topgenrer.",
                ),
            ],
        },
    ]


def _add_admin(user, faq, app_name):
    """Example staff-only admin FAQ section."""
    try:
        admin = reverse("admin:index")
    except NoReverseMatch:
        admin = None
    if user.is_staff and admin:
        mail_from = parseaddr(settings.MAIL_FROM)[1] or "noreply@example.com"
        faq.append(
            {
                "id": "admin",
                "title": "For administratorer",
                "admin": True,
                "items": [
                    (
                        "Adgang til admin",
                        f'Åbn <a href="{admin}">{admin}</a>. Adgang styres via '
                        "miljøvariablen <code>ADMIN_USERNAMES</code>.",
                    ),
                    (
                        "Systemhelbred og drift",
                        "Under <b>Drift › Systemhelbred</b> ses status for "
                        "baggrundsjob, broen, Silo-nøgler og seneste backup. "
                        "Under <b>Drift › Statistik</b> og <b>Ser nu</b> vises "
                        "samlet aktivitetsoversigt.",
                    ),
                    (
                        "Brugere, grupper og mails",
                        f"Under <b>Brugere</b> og <b>Silo</b> kan administratorer "
                        "oprette velkomstlinks, styre Silo-grupper og startskærm-"
                        f"skabeloner samt se mail-log (afsender: <code>{mail_from}</code>).",
                    ),
                    (
                        "Sikkerhedskopi",
                        f"En database-backup af {app_name} kan hentes via "
                        "<code>/api/v1/backup/</code>, når <code>BACKUP_TOKEN</code> "
                        "eller et administrator-API-token er konfigureret.",
                    ),
                ],
            },
        )
