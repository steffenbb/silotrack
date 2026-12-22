"""Opdag's templates only use classes the built stylesheet has.

static/css/main.css is built ahead and checked in, so a Tailwind class used
in a template for the first time does nothing until it is built (gap-9 left
Opdag's rows without space between them).
"""

import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

TEMPLATES = Path(settings.BASE_DIR) / "templates" / "app"
CSS = Path(settings.BASE_DIR) / "static" / "css" / "main.css"
TAG = re.compile(r"\{[%{].*?[%}]\}", re.DOTALL)
TOKEN = re.compile(r"^-?[a-z][a-z0-9\-]*(?::[a-z0-9\-]+)*(?:-\[[^\]]+\]|/[0-9]+)?$")
UTILITY = re.compile(
    r"^(?:[a-z]+:)*-?(?:gap|m[trblxy]?|p[trblxy]?|bg|text|ring|max-w|min-w|w|h|rounded|space-[xy])-"
)


def _escape(name):
    return re.sub(r"([\[\]#/:.%()!,])", r"\\\1", name)


class CssClassTests(SimpleTestCase):
    def test_opdag_classes_are_built(self):
        css = CSS.read_text()
        missing = {}
        for path in [
            TEMPLATES / "discover.html",
            *TEMPLATES.glob("components/discover_*.html"),
        ]:
            for value in re.findall(r'class="([^"]*)"', TAG.sub(" ", path.read_text())):
                for name in value.split():
                    if (
                        TOKEN.match(name)
                        and UTILITY.match(name)
                        and f".{_escape(name)}" not in css
                    ):
                        missing.setdefault(path.name, set()).add(name)
        self.assertEqual(missing, {})
