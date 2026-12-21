# Both stages must use the same Python version, otherwise the virtualenv copied
# from the builder ends up in a site-packages path the runtime Python ignores.
ARG PYTHON_VERSION=3.12
ARG DEBIAN_VERSION=bookworm

# --- Builder stage: build the virtualenv with uv ---
FROM ghcr.io/astral-sh/uv:python${PYTHON_VERSION}-${DEBIAN_VERSION}-slim AS builder

# Disable development dependencies
ENV UV_NO_DEV=1
# Enable bytecode compilation
ENV UV_COMPILE_BYTECODE=1
# Copy from cache instead of symlinking (cache is discarded with the builder)
ENV UV_LINK_MODE=copy

WORKDIR /yamtrack

COPY ./pyproject.toml ./pyproject.toml
COPY ./uv.lock ./uv.lock

RUN uv sync --locked

# llama.cpp for the small tag-check model used when Cloudflare's allowance is out
# (integrations/local_llm.py). Built from source; outside the lock file since
# the tests and local runs do without it.
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake git \
    && CMAKE_ARGS="-DGGML_NATIVE=OFF -DGGML_BLAS=OFF" \
       uv pip install --python /yamtrack/.venv/bin/python llama-cpp-python==0.3.38

# --- Final stage: minimal runtime image ---
FROM python:${PYTHON_VERSION}-slim-${DEBIAN_VERSION}

# https://stackoverflow.com/questions/58701233/docker-logs-erroneously-appears-empty-until-container-stops
ENV PYTHONUNBUFFERED=1

# Define build argument with default value
ARG VERSION=dev
# Set it as an environment variable
ENV VERSION=$VERSION
# Put the virtualenv on PATH so python/gunicorn/celery/supervisord resolve directly
ENV PATH="/yamtrack/.venv/bin:$PATH"

WORKDIR /yamtrack

# Debian rather than Alpine: DuckDB ships no musl builds after 1.3, and the
# newer ones fixed the crashes the score query met
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nginx gettext libgomp1 wget \
    && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled \
    # create user abc for later PUID/PGID mapping
    && useradd -U -M -s /bin/sh abc \
    # Create required nginx directories and set permissions
    && mkdir -p /var/log/nginx \
    && mkdir -p /var/lib/nginx/body

COPY --chmod=755 ./entrypoint.sh /entrypoint.sh
COPY ./supervisord.conf /etc/supervisord.conf
COPY ./nginx.conf /etc/nginx/nginx.conf
# Generate a copy of the nginx config with IPv6 support.
RUN sed 's/listen 8000;/listen 8000; listen [::]:8000;/' /etc/nginx/nginx.conf > /etc/nginx/nginx.ipv6.conf

# Copy the pre-built virtualenv from the builder stage
COPY --from=builder /yamtrack/.venv /yamtrack/.venv

# Django app
COPY src ./
# Skip .venv: dependencies ship compiled catalogs, and running msgfmt over all of
# them hangs arm64 builds under QEMU
RUN python manage.py collectstatic --noinput \
  && python manage.py compilemessages --ignore=.venv

# Default nginx listen port; overridden at runtime with YAMTRACK_INTERNAL_PORT
EXPOSE 8000

CMD ["/entrypoint.sh"]

HEALTHCHECK --interval=45s --timeout=15s --start-period=30s --retries=5 \
    CMD wget --no-verbose --tries=1 --spider http://127.0.0.1:${YAMTRACK_INTERNAL_PORT:-8000}/health/ || exit 1
