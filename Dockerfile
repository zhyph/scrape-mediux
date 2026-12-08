FROM python:3.12-alpine AS builder

WORKDIR /app

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM python:3.12-alpine

WORKDIR /app

RUN apk add --no-cache su-exec

COPY --from=builder /opt/venv /opt/venv

COPY main.py .
COPY modules/ ./modules/
COPY config.example.json .
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

ENV PATH="/opt/venv/bin:$PATH"

# The entrypoint drops privileges to PUID:PGID when those are set, and runs the
# command as root (the historical behaviour) when they are not.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# No HEALTHCHECK is defined on purpose. In cron mode the container is idle
# between scheduled runs and the application exposes no readiness signal, no
# port, and no heartbeat file, so any check would either duplicate what Docker
# already knows (the main process exited) or always report healthy regardless of
# the actual state. A check that cannot fail is worse than none.

CMD ["python", "-u", "main.py"]
