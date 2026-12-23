# Setup

This page covers running SiloTrack with Docker.

## Docker

The Docker setup uses the published SiloTrack image, `ghcr.io/steffenbb/silotrack`, so you do not need to clone the repository. Download a Compose file and the example environment file, fill in your values, and start the containers.

Image tags:

| Tag | Contents |
| --- | --- |
| `latest`, `main` | The current `main` branch |
| `1`, `1.0`, `1.0.0` | Releases (`v1.0.0` and later) |

## Prerequisites

- Docker and Docker Compose installed.
- A [Silo](https://github.com/Silo-Server/silo-server) server, if you want the Silo features (sign-in, watch sync, library rows).

## 1) Download a Compose file

For the default SQLite setup:

```bash
curl -LO https://raw.githubusercontent.com/steffenbb/silotrack/main/docker-compose.yml
```

SQLite is enough for most personal installs. It stores the database in the local `db` directory created beside the Compose file.

If you prefer PostgreSQL, download the PostgreSQL example instead:

```bash
curl -LO https://raw.githubusercontent.com/steffenbb/silotrack/main/docker-compose.postgres.yml
```

## 2) Create your `.env` file

Download the example environment file next to the Compose file and save it as `.env`:

```bash
curl -L -o .env https://raw.githubusercontent.com/steffenbb/silotrack/main/.env.example
```

Fill in at least:

- `SECRET`: a long random value, for example from `openssl rand -hex 32`.
- `URLS` and `SITE_URL`: the public URL of your tracker, for example `https://tracker.example.com`.
- `SILO_URL`: the URL of your Silo server.
- `APP_NAME`, `SERVER_NAME`: the names shown in the app.
- `ADMIN_USERNAMES`: users who get staff access.

`URLS` must include the protocol (`https` or `http`) and should not include a trailing slash or application path. Multiple origins can be separated with commas.

The Compose files set `REDIS_URL` (and the PostgreSQL connection) themselves, so they point at the containers they start. For the PostgreSQL setup, change the example database password in both places in `docker-compose.postgres.yml`.

For the full list of supported settings, see [Environment Variables](env-variables.md) and the comments in `.env.example`.

## 3) Start SiloTrack

For SQLite:

```bash
docker compose up -d
```

For PostgreSQL:

```bash
docker compose -f docker-compose.postgres.yml up -d
```

If your system uses the older Compose command, replace `docker compose` with `docker-compose`.

## 4) Open the app

Open SiloTrack at:

```text
http://localhost:8000
```

If you changed the port mapping in the Compose file, use the port you configured.

## Reverse Proxy Setup

When using a reverse proxy, `URLS` tells SiloTrack which public origins it should trust. This is required for CSRF protection, OAuth redirects, and webhook integrations.

Set it in `.env`, or directly in the Compose file:

```yaml
services:
  silotrack:
    environment:
      - URLS=https://tracker.example.com
```

If you see `403 Forbidden` behind a proxy, check that `URLS` exactly matches the public URL you use in the browser.

## Troubleshooting

Check the SiloTrack container logs:

```bash
docker logs -f silotrack
```

Check the Redis container logs:

```bash
docker logs -f silotrack-redis
```
