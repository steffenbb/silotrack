# Contributing to SiloTrack

Thanks for helping out! SiloTrack is a customized fork of
[Yamtrack](https://github.com/FuzzyGrim/Yamtrack) for
[Silo](https://github.com/Silo-Server/silo-server) media servers. Bug reports,
fixes, translations and documentation improvements are all welcome.

By taking part you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).
Please report security problems privately, as described in
[SECURITY.md](SECURITY.md), not in public issues.

## Branches: `main` and `dev`

- **`main`** is SiloTrack. Open every pull request against `main`. Images
  (`ghcr.io/steffenbb/silotrack`) and the documentation are built from it.
- **`dev`** mirrors upstream Yamtrack, untouched. It is only used to bring
  upstream changes into `main`; please don't open pull requests against it.

### Upstream or here?

If a bug or improvement concerns something SiloTrack inherits unchanged from
Yamtrack (and it also happens in plain Yamtrack), consider fixing it
[upstream](https://github.com/FuzzyGrim/Yamtrack) instead: every Yamtrack user
benefits, and SiloTrack picks it up with the next upstream sync. Anything about
Silo, discovery, friends, the staff admin, SiloBooks or the bridge belongs here.

## Development setup

You need [uv](https://docs.astral.sh/uv/), Redis, GNU gettext and, for CSS
changes, the Tailwind CSS CLI. The full guide is in
[docs/development.md](docs/development.md); the short version:

```bash
git clone https://github.com/steffenbb/silotrack.git
cd silotrack
uv sync                       # app + lint + test dependencies
uv run pre-commit install     # optional, runs the checks before each commit
cp .env.example .env          # then set at least SECRET and DEBUG=True
cd src
uv run manage.py migrate
uv run manage.py compilemessages
uv run manage.py runserver
```

## Checks to run before opening a pull request

CI runs these on every pull request; please run them locally first.

Lint and formatting (the same commands as the Lint workflow):

```bash
uv sync --locked --only-group lint
uv run ruff check src
uv run ruff format --check src
```

`uv run ruff check --fix src` and `uv run ruff format src` fix most findings.

Tests (the same suite as the App Tests workflow):

```bash
uv sync --locked --no-default-groups --group test
uv run playwright install        # once, for the browser tests
cd src && uv run manage.py compilemessages && cd ..
uv run python src/manage.py test app users integrations lists events api --parallel
```

New tests should use fixtures and mocks rather than live third-party APIs.
Some inherited tests read API keys such as `TMDB_API` from the environment;
CI provides them from repository secrets.

If you change models, add the migration (`uv run python src/manage.py
makemigrations`). If you change dependencies, edit `pyproject.toml`, run
`uv lock`, and regenerate `requirements.txt` with the command recorded at its
top. `uv lock --check` must pass.

## Pull requests

- Keep each pull request focused on one change and describe what it changes and
  why. Link the issue it fixes, if there is one.
- Add or update tests for behaviour changes, and update the docs in `docs/` or
  the README when you change setup, settings or user-facing behaviour.
- Put user-facing text through Django's translation functions and add the
  Danish and English translations (see [docs/localization.md](docs/localization.md)).
- Pull requests that change `.github/workflows/` should not touch other files;
  the test workflow refuses mixed changes.
- Never commit secrets, real server URLs or personal data. Use the anonymous
  placeholders from `.env.example`.
- All checks must pass before a pull request is merged.

## License

SiloTrack is licensed under the
[GNU Affero General Public License v3.0](LICENSE), like Yamtrack. By
contributing you agree that your contributions are licensed under the same
license. The companion projects
[silo-track-bridge](https://github.com/steffenbb/silo-track-bridge) and
[silobooks](https://github.com/steffenbb/silobooks) are AGPL-3.0 as well.
