FROM python:3.12-alpine AS builder

WORKDIR /app

# Install build dependencies for packages that require compilation (like psutil).
# This stage is discarded entirely, only /opt/venv is copied forward, so there is
# no point in uninstalling the toolchain again afterwards.
RUN apk add --no-cache \
  gcc \
  python3-dev \
  musl-dev \
  linux-headers && \
  rm -rf /var/cache/apk/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements-docker.txt .
RUN pip install --no-cache-dir -r requirements-docker.txt

FROM python:3.12-alpine

WORKDIR /app

RUN apk add --no-cache \
  chromium \
  chromium-chromedriver \
  udev \
  ttf-freefont \
  su-exec && \
  rm -rf /var/cache/apk/*

COPY --from=builder /opt/venv /opt/venv

COPY main.py .
COPY modules/ ./modules/
COPY config.example.json .
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

ENV PATH="/opt/venv/bin:$PATH"
ENV CHROMEDRIVER_PATH="/usr/bin/chromedriver"
# The Chrome profile lives at /profile in the image (docker-compose bind-mounts
# a host directory there). This is set here rather than as a default in
# modules/config.py so a local install is not pushed towards a path at the
# filesystem root that it cannot create.
# NOTE: PROFILE_PATH is deliberately NOT set here. The environment ranks above
# config.json in resolution, so setting it would override a user who points
# profile_path at their own bind mount. modules/config.py already defaults to
# /profile when the key is absent, which is the behaviour this image wants.

# The entrypoint drops privileges to PUID:PGID when those are set, and runs the
# command as root (the historical behaviour) when they are not.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# No HEALTHCHECK is defined on purpose. In cron mode the container is idle
# between scheduled runs and the application exposes no readiness signal, no
# port, and no heartbeat file, so any check would either duplicate what Docker
# already knows (the main process exited) or always report healthy regardless of
# the actual state. A check that cannot fail is worse than none.

CMD ["python", "-u", "main.py"]
