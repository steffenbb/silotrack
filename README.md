# SiloTrack

<!-- --8<-- [start:docs-index-intro] -->
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)](LICENSE)

A heavily customized fork of [FuzzyGrim/Yamtrack](https://github.com/FuzzyGrim/Yamtrack) built for [Silo](https://github.com/Silo-Server/silo-server) media servers.

> **Upstream & License Notice (AGPL-3.0):**
> This project is a modified derivative of [Yamtrack](https://github.com/FuzzyGrim/Yamtrack) by FuzzyGrim and its contributors, licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](LICENSE). The untouched upstream base is kept on the `dev` branch, and all fork modifications live on `main`.
<!-- --8<-- [end:docs-index-intro] -->

---

<!-- --8<-- [start:docs-index-body] -->
## Companion Repositories

SiloTrack works standalone with Silo and optionally pairs with two companion services:

- **[silo-track-bridge](https://github.com/steffenbb/silo-track-bridge)** — lightweight Python sidecar that relays Silo watch activity (realtime WebSocket or 1-minute polling fallback) into SiloTrack.
- **[silobooks](https://github.com/steffenbb/silobooks)** — audiobook and e-book PWA for Silo that syncs reading/listening progress, wish lists, ratings, friends, recommendations, and screen-adaptation links with SiloTrack.

---

## What This Fork Adds on Top of Yamtrack

Everything from upstream Yamtrack (tracking movies, series, seasons, episodes, anime, books, custom lists, statistics, CSV import/export, Trakt/Simkl/MAL/AniList/Kitsu imports, Apprise notifications, OIDC/allauth) is preserved, plus:

### 1. Deep Silo Media Server Integration
- **Silo-gated signup & authentication (`SILO_SIGNUP`):** Users can create accounts with a Silo API key while open registration stays off, sign in using their Silo password (with automatic password sync and API key scope renewal), and add household profiles from the same Silo account.
- **Two-way watch history, ratings & watchlist sync:** Continuous sync via the bridge + 15-minute catch-up jobs, one-time full import from Silo, and one-time export back to Silo. Rewatches, in-progress tracking, and optional mark-watched / mark-unwatched propagation.
- **Live Home widgets:** *Now Playing* (updates every 15s), *Continue in Silo*, *New episodes ready*, *Upcoming episodes*, *Did you finish it?* (for movies stopped during credits), *What did you think?* quick-rate prompts, *Stalled series* tidy-up, and *Milestones*.
- **In-Silo title details, requests & notifications:** Title pages display available Silo versions (4K, HDR, audio & subtitle languages), direct *Open in Silo* links, one-click title requests with automatic *Planned* follow-through once fulfilled, and an in-app Silo notifications inbox.
- **Dynamic Silo home-screen rows & presets:** Pushes personalized taste rows (*For you*, *Because you watched…*, *Friends recommend*, *Best on server*, seasonal/occasion rows) and shared custom lists directly onto users' Silo start screens and library pages, with admin-configurable start-screen presets and poster overlay badges.

### 2. Personalized Discovery Engine ("Opdag") & Taste Model
- **Local DuckDB catalog mirror:** Keeps a read-only local catalog of Silo titles enriched with TMDB, Trakt public popularity/co-watch stats, and **MovieLens 32M** ratings (GroupLens, University of Minnesota) so discovery pages load without waiting on Silo.
- **Taste ranking & match percentages:** Scores every unwatched title in a user's accessible Silo libraries by directors, writers, cast, genres, themes, languages, countries, decades, friend ratings, and co-watch similarity — with *Surprise me*, multi-filter browsing, *Not interested* (synced with Silo), actor/director pages with follow alerts, and film-collection progress.
- **Semantic mood search & AI mood tags (optional):** Embeds plots with `BAAI/bge-m3` and checks mood/theme tags via Cloudflare Workers AI (with configurable daily/monthly neuron budgets, AI Gateway support, and optional local `bge-m3` + `IBM Granite 4.0 H Micro` fallback when cloud allowance is exhausted, plus keyword fallbacks when AI is disabled).

### 3. Social, Friends & Year Wrapped
- **Friends:** Friend requests, privacy toggle for activity visibility, friend profiles with taste-compatibility scores, *You both want to watch* intersections, collaborative lists, and friend title recommendations with personal notes.
- **Year Wrapped & insights:** Shareable annual Wrapped page (estimated hours, films, episodes, streaks, biggest binge, favourite genres, language share, and book stats when connected to SiloBooks) alongside time-of-day and month-over-month statistics.

### 4. SiloBooks Companion Integration
- Authenticated `/bridge/books/*` API (`SILOTRACK_BOOK_SECRET`) syncing audiobook and e-book listening/reading progress, wish lists (as *Planned* books), ratings, friends, recommendations, home *Listen or read* cards, and Wikidata/TMDB book-to-screen adaptation links.

### 5. Email, Web Push & Onboarding
- **Resend email integration:** Weekly digest emails, friend request notifications, Silo permission reminders, and onboarding/password-reset emails with Resend delivery-webhook tracking.
- **Built-in Web Push:** Zero-external-service Web Push notifications encrypted directly with `cryptography` for new episodes, Silo alerts, and friend activity.
- **7-day onboarding welcome links:** Admins can create Silo accounts, assign groups, apply start-screen presets, and generate expiring welcome pages with Silo & Jellyfin TV setup guides.

### 6. Custom Staff Admin Suite & REST API
- **Staff dashboard (`ADMIN_ENABLED`, `ADMIN_USERNAMES`):** Live *Watching now*, server-wide viewing stats, *System health* (Celery jobs, bridge status, Silo API key checks, memory, AI usage, page timings, backup freshness), Silo organization/group management, preset editor, and email logs.
- **REST API & backup endpoint:** Draft OpenAPI `/api/v1/` endpoints (`drf-spectacular`, `openapi.yaml`) and `GET /api/v1/backup/` guarded by `BACKUP_TOKEN` (header `X-Backup-Token`) or staff API token.
- **Bilingual Danish & English UI:** Auto-detected from browser language or selectable per user, with a mobile bottom navigation bar and configurable `APP_NAME`, `SERVER_NAME`, and `HIDDEN_MEDIA_TYPES`.

---

## Quick Start (Docker)

SiloTrack is published as `ghcr.io/steffenbb/silotrack` (`latest` follows `main`; releases are tagged `1.0.0`, `1.0`, `1`).

1. **Download the Compose file and the anonymous `.env` template** into an empty directory:

   ```bash
   curl -LO https://raw.githubusercontent.com/steffenbb/silotrack/main/docker-compose.yml
   curl -L -o .env https://raw.githubusercontent.com/steffenbb/silotrack/main/.env.example
   ```

   For PostgreSQL, use `docker-compose.postgres.yml` instead.

2. **Edit `.env`** and fill in at minimum:
   - `SECRET` (generate with `openssl rand -hex 32`)
   - `URLS` and `SITE_URL` (your public tracker URL, e.g. `https://tracker.example.com`)
   - `SILO_URL` (your Silo server URL, e.g. `https://silo.example.com`)
   - `APP_NAME` and `SERVER_NAME` (your custom tracker and media server display names)
   - `ADMIN_USERNAMES` (comma-separated usernames granted staff access)

3. **Start it:**

   ```bash
   docker compose up -d
   ```

   SiloTrack is then served on `http://localhost:8000`. See the [setup guide](docs/setup.md) for PostgreSQL, reverse proxies and troubleshooting; upstream options are also described in the [Yamtrack documentation](https://fuzzygrim.github.io/Yamtrack/).

To build the image yourself instead, run `docker build -t silotrack .` in a clone of this repository and replace the `image:` line in the Compose file with `silotrack`.

---

## Configuration Overview

All settings are configured via environment variables — see [`.env.example`](.env.example) for the complete list with anonymous placeholder values.

| Group | Key Variables | Purpose |
| --- | --- | --- |
| **Core** | `SECRET`, `URLS`, `SITE_URL`, `REDIS_URL`, `TZ`, `LANGUAGE_CODE` | App secret, allowed hosts/CSRF, Redis, timezone, default language |
| **Branding** | `APP_NAME`, `SERVER_NAME`, `HIDDEN_MEDIA_TYPES`, `TRACK_TIME` | Custom app/server names and visible media types |
| **Admin & Backup** | `ADMIN_ENABLED`, `ADMIN_USERNAMES`, `BACKUP_TOKEN` | Staff admin access and optional `GET /api/v1/backup/` token |
| **Silo** | `SILO_URL`, `SILO_JELLYFIN_URL`, `SILO_SIGNUP`, `SILO_ONBOARDING`, `SILO_DANISH_LIBRARIES` | Silo server endpoints, signup/onboarding toggles, optional library IDs for Danish preset rows |
| **Bridge** | `SILO_BRIDGE_SECRET`, `SILO_BRIDGE_STATUS_URL` | Shared secret and status URL for `silo-track-bridge` |
| **SiloBooks** | `BOOKS_URL`, `SILOTRACK_BOOK_SECRET` | Companion audiobook/e-book app URL and shared secret |
| **Discovery & AI** | `TMDB_API`, `TRAKT_CLIENT_ID`, `WORKER_ID`, `WORKER_API`, `WORKER_GATEWAY`, `WORKER_DAILY_NEURONS`, `WORKER_MONTHLY_USD`, `TAGS_SPRINT_DAY` | Metadata providers and optional Cloudflare Workers AI embeddings/tagging |
| **Email (Resend)** | `RESEND_API_KEY`, `RESEND_WEBHOOK_SECRET`, `MAIL_FROM`, `MAIL_REPLY_TO` | Transactional emails, weekly digests, and delivery webhooks |

### Customizing the FAQ

The FAQ page ([`src/app/faq.py`](src/app/faq.py) and [`src/app/faq_en.py`](src/app/faq_en.py)) ships with generic example text that reads `APP_NAME`, `SERVER_NAME`, `SILO_URL`, and `MAIL_FROM` from your environment. Edit those two files if you want server-specific FAQ copy.

---

## Development

```bash
uv sync --dev
cd src
python manage.py migrate
python manage.py test
```

See [`docs/development.md`](docs/development.md) for Tailwind CSS builds, localization (`makemessages` / `compilemessages`), and local Celery worker setup, and [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening a pull request. Security issues: see [`SECURITY.md`](SECURITY.md).

---

## License & Attribution

- **License:** [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE).
- **Upstream project:** [Yamtrack](https://github.com/FuzzyGrim/Yamtrack) by FuzzyGrim and contributors.
- **Companion repositories:** [silo-track-bridge](https://github.com/steffenbb/silo-track-bridge) and [silobooks](https://github.com/steffenbb/silobooks) are also licensed under the AGPL-3.0.
- **MovieLens data:** F. Maxwell Harper and Joseph A. Konstan (2015), *The MovieLens Datasets: History and Context*, ACM TiiS 5(4), GroupLens, University of Minnesota.
- **Streaming provider data:** [JustWatch](https://www.justwatch.com/).
<!-- --8<-- [end:docs-index-body] -->
