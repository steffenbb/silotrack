"""Offline stand-in for the Hardcover GraphQL API used in tests.

Tests must not depend on the live Hardcover API: the shared default token is
rate limited, and a long Retry-After would also leave the provider blocked in
the cache for the rest of the run. ``mock_hardcover_api`` swaps
``services.api_request`` for Hardcover calls only, answering from the fixture
in ``mock_data/hardcover.json`` with the same response shapes the GraphQL API
returns. Requests to every other provider still go to the real function.
"""

import json
import re
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache

from app.models import Sources
from app.providers import hardcover, services

FIXTURE = Path(__file__).resolve().parent / "mock_data" / "hardcover.json"

_real_api_request = services.api_request


def _load_fixture():
    with FIXTURE.open(encoding="utf-8") as file:
        return json.load(file)


def _tokens(text):
    """Lowercase word tokens, ignoring single characters like "s" or "3"."""
    return {token for token in re.findall(r"\w+", text.lower()) if len(token) > 1}


def _document_tokens(document):
    fields = [document["title"]]
    fields += document.get("author_names", [])
    fields += document.get("series_names", [])
    fields += document.get("isbns", [])
    return _tokens(" ".join(fields))


def _search_response(fixture, variables):
    """Answer a SearchBooks query like Hardcover's Typesense-backed search."""
    query_tokens = _tokens(variables["query"])
    matches = []
    if query_tokens:
        matches = [
            document
            for document in fixture["documents"]
            if query_tokens <= _document_tokens(document)
        ]

    per_page = variables["per_page"]
    page = variables["page"]
    start = (page - 1) * per_page
    return {
        "data": {
            "search": {
                "results": {
                    "found": len(matches),
                    "hits": [
                        {"document": document}
                        for document in matches[start : start + per_page]
                    ],
                    "out_of": len(fixture["documents"]),
                    "page": page,
                    "search_time_ms": 1,
                },
            },
        },
    }


def _book_response(fixture, variables):
    """Answer a GetBookDetails query; unknown ids return null like the API."""
    book = fixture["books"].get(str(variables["book_id"]))
    return {"data": {"books_by_pk": book}}


def fake_api_request(provider, method, url, **kwargs):
    """Answer Hardcover requests from the fixture; pass others through."""
    if provider != Sources.HARDCOVER.value:
        return _real_api_request(provider, method, url, **kwargs)

    if method != "POST" or url != hardcover.base_url:
        msg = f"Unexpected Hardcover request: {method} {url}"
        raise AssertionError(msg)
    if not kwargs.get("headers", {}).get("Authorization"):
        msg = "Hardcover request sent without an Authorization header"
        raise AssertionError(msg)

    params = kwargs["params"]
    fixture = _load_fixture()
    if "SearchBooks" in params["query"]:
        return _search_response(fixture, params["variables"])
    if "GetBookDetails" in params["query"]:
        return _book_response(fixture, params["variables"])

    msg = f"Unexpected Hardcover GraphQL query: {params['query']}"
    raise AssertionError(msg)


def mock_hardcover_api(test_case):
    """Serve Hardcover from fixtures for the rest of ``test_case``.

    Hardcover responses are cached in a private in-memory cache, so results
    cached by other runs (or by live requests) can neither leak in nor out, and
    any provider block left behind by a real 429 is cleared.
    """
    cache.delete(services.BLOCKED_KEY.format(provider=Sources.HARDCOVER.value))

    api_patch = patch(
        "app.providers.services.api_request",
        side_effect=fake_api_request,
    )
    hardcover_cache = LocMemCache("hardcover-tests", {})
    hardcover_cache.clear()
    cache_patch = patch("app.providers.hardcover.cache", hardcover_cache)
    mock_api_request = api_patch.start()
    cache_patch.start()
    test_case.addCleanup(api_patch.stop)
    test_case.addCleanup(cache_patch.stop)
    return mock_api_request
