from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import translation
from django.utils.html import escape

from app.providers import services


class AutoLoginMiddleware:
    """Middleware to auto-login with a specific user."""

    def __init__(self, get_response):
        """Initialize the middleware."""
        self.get_response = get_response

    def __call__(self, request):
        """Handle authorization request."""
        auto_login_username = settings.YAMTRACK_AUTO_LOGIN_USERNAME
        if auto_login_username and not request.user.is_authenticated:
            user_model = get_user_model()
            try:
                user = user_model.objects.get(username=auto_login_username)
                if user.is_active:
                    login(
                        request,
                        user,
                        backend="django.contrib.auth.backends.ModelBackend",
                    )
            except user_model.DoesNotExist:
                pass

        return self.get_response(request)


def default_language():
    """The server's language (Danish on SiloTrack), as "da" or "en"."""
    return "da" if settings.LANGUAGE_CODE.lower().startswith("da") else "en"


def browser_language(request):
    """Danish when the browser's first choice is Danish, else English.

    A request that names no language gets the server's (Danish on SiloTrack).
    """
    header = request.META.get("HTTP_ACCEPT_LANGUAGE", "")
    first = header.split(",")[0].split(";")[0].strip().lower()
    if not first or first == "*":
        return default_language()
    if first.startswith("da"):
        return "da"
    return "en"


class UserLanguageMiddleware:
    """Middleware to pick the language for the request.

    Runs after LocaleMiddleware and replaces its choice. A language the user
    picked in their settings wins; otherwise ("auto", and for visitors) the
    browser decides: Danish when it asks for Danish, else English. The
    browser's language is remembered on the user for mails and pushes.
    """

    def __init__(self, get_response):
        """Initialize the middleware."""
        self.get_response = get_response

    def __call__(self, request):
        """Activate the language for the request."""
        detected = browser_language(request)
        user = request.user
        if user.is_authenticated:
            if user.language == "auto":
                language = detected
                if user.browser_language != detected:
                    user.browser_language = detected
                    get_user_model().objects.filter(pk=user.pk).update(
                        browser_language=detected
                    )
            else:
                language = user.language
        else:
            language = detected
        translation.activate(language)
        request.LANGUAGE_CODE = translation.get_language()

        return self.get_response(request)


class ProviderAPIErrorMiddleware:
    """Middleware to handle ProviderAPIError exceptions."""

    def __init__(self, get_response):
        """Initialize the middleware with the get_response callable."""
        self.get_response = get_response

    def __call__(self, request):
        """Process the request and handle exceptions."""
        return self.get_response(request)

    def process_exception(self, request, exception):
        """Handle exceptions raised during request processing."""
        if isinstance(exception, services.ProviderAPIError):
            return render(
                request,
                "500.html",
                {
                    "error_message": str(exception),
                    "provider": exception.provider,
                },
                status=500,
            )
        return None


BUSY_TRIES = 3  # a row asks again this many times when the catalog is busy


class CatalogBusyMiddleware:
    """A row that could not be worked out in time asks again shortly, instead of an error.

    The catalog store gives up (catalog_store.Busy) rather than let a slow
    query hold a web thread; rows are loaded with htmx, so they retry by
    themselves a few seconds later, and say so when they keep failing.
    """

    def __init__(self, get_response):
        """Initialize the middleware."""
        self.get_response = get_response

    def __call__(self, request):
        """Pass the request on."""
        return self.get_response(request)

    def process_exception(self, request, exception):
        """Turn catalog_store.Busy into a retry (rows) or a short 503 (pages)."""
        from integrations import catalog_store

        if not isinstance(exception, catalog_store.Busy):
            return None
        if not request.headers.get("HX-Request"):
            return HttpResponse(
                translation.gettext("Siden har travlt lige nu. Prøv igen om lidt."),
                status=503,
                content_type="text/plain; charset=utf-8",
            )
        tries = int(request.GET.get("busy", "0") or 0) + 1
        if tries > BUSY_TRIES:
            return HttpResponse(
                '<p class="text-sm text-gray-400 py-2">'
                + escape(
                    translation.gettext("Kunne ikke hentes lige nu. Prøv igen om lidt.")
                )
                + "</p>",
            )
        query = request.GET.copy()
        query["busy"] = str(tries)
        url = f"{request.path}?{query.urlencode()}"
        return HttpResponse(
            # th-skel: a placeholder, so a row kept from last visit stays until this answers
            f'<div class="th-skel h-40 rounded-2xl" hx-get="{escape(url)}" '
            f'hx-trigger="load delay:{4 * tries}s" hx-swap="outerHTML"></div>',
        )
