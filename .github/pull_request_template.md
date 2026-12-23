## What does this change?

<!-- What changes and why. Link the issue it fixes, e.g. "Fixes #123". -->

## How was it tested?

<!-- Tests added or updated, and what you checked by hand. -->

## Checklist

- [ ] The pull request targets `main` (`dev` only mirrors upstream Yamtrack).
- [ ] `uv run ruff check src` and `uv run ruff format --check src` pass.
- [ ] The test suite passes (`uv run python src/manage.py test app users integrations lists events api --parallel`).
- [ ] New or changed user-facing text is translatable, with Danish and English translations.
- [ ] Docs or README updated, if setup, settings or behaviour changed.
- [ ] No secrets, real server URLs or personal data in the diff.
- [ ] If the change fixes something inherited unchanged from Yamtrack, I considered sending it upstream too.
