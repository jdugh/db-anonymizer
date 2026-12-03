# syntax=docker/dockerfile:1.7
# DB Anonymizer image: Python 3.12 + Oracle MySQL 8.4 client binaries (not MariaDB's).

ARG MYSQL_IMAGE=mysql:8.4.13
ARG PYTHON_IMAGE=python:3.12.16-slim-bookworm

FROM ${MYSQL_IMAGE} AS mysqlbin

FROM ${PYTHON_IMAGE} AS build
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
RUN pip install --no-cache-dir uv==0.13.12
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY plugins ./plugins
RUN uv sync --frozen --no-dev --no-editable \
    && /opt/venv/bin/python -c "import sqlite3; c=sqlite3.connect(':memory:'); \
c.execute('CREATE VIRTUAL TABLE t USING rtree(id,a,b,c,d)')"

FROM ${PYTHON_IMAGE} AS runtime
LABEL org.opencontainers.image.title="db-anonymizer" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.description="MySQL copy with anonymization (Pynonymizer + BAN geomasking)"
# Security updates of the base image are applied at build time (Trivy gate in CI).
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends libncurses6 age ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*
COPY --from=mysqlbin /usr/bin/mysql /usr/bin/mysqldump /usr/local/bin/
RUN mysql --version | grep -q "Ver 8.4" && mysqldump --version | grep -q "Ver 8.4"
COPY --from=build /opt/venv /opt/venv
COPY plugins /app/plugins
RUN groupadd --gid 10001 app && useradd --uid 10001 --gid app --home-dir /home/app \
        --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data/workspace/tmp /data/exports /data/backups /data/reports /data/datasets \
        /app/config /app/strategies \
    && chown -R app:app /data /home/app \
    && chmod 0700 /data/workspace /data/workspace/tmp /data/backups /data/exports
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app/plugins \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TMPDIR=/data/workspace/tmp \
    DBA_CONFIG=/app/config/config.yml
WORKDIR /app
USER 10001:10001
# tini reaps children (mysql/mysqldump/pynonymizer) and forwards SIGTERM; core dumps disabled.
ENTRYPOINT ["tini", "--", "sh", "-c", "ulimit -c 0 && umask 077 && exec db-anonymizer \"$@\"", "db-anonymizer"]
CMD ["--help"]

# ---------------------------------------------------------------------------------------
# Optional scheduler image (profile "scheduler"): Supercronic runs the configured CRON.
FROM runtime AS scheduler
USER root
ARG SUPERCRONIC_VERSION=v0.2.44
ARG SUPERCRONIC_SHA256=6feff7d5eba16a89cf229b7eb644cfae2f03a32c62ca320f17654659315275b6
ADD --chmod=0755 https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-amd64 /usr/local/bin/supercronic
RUN echo "${SUPERCRONIC_SHA256}  /usr/local/bin/supercronic" | sha256sum -c -
COPY --chmod=0755 docker/scheduler-entrypoint.sh /usr/local/bin/scheduler-entrypoint.sh
USER 10001:10001
ENTRYPOINT ["tini", "--", "/usr/local/bin/scheduler-entrypoint.sh"]
CMD []
