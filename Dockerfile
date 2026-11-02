FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/home/radar/.local/bin:${PATH}"

WORKDIR /app

# DEBIAN_MIRROR is overridable at build time for regions where the default
# mirror is slow or unreachable (e.g. --build-arg DEBIAN_MIRROR=mirrors.tuna.tsinghua.edu.cn).
ARG DEBIAN_MIRROR=deb.debian.org
RUN sed -i "s|deb.debian.org|$DEBIAN_MIRROR|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin radar

# Complete, exact Python 3.12 runtime pins; test packages live in requirements-dev.txt.
COPY requirements.txt requirements.lock.txt ./
# PIP_INDEX_URL is overridable at build time so mirrors can be used where the
# default index is slow or unreachable (e.g. --build-arg PIP_INDEX_URL=...).
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir --no-deps -i "$PIP_INDEX_URL" -r requirements.lock.txt && pip check

# Allowlist runtime assets. Even newly created development/secret files cannot
# accidentally enter a layer through a broad COPY . . operation.
COPY --chown=radar:radar app/ ./app/
COPY --chown=radar:radar alembic/ ./alembic/
COPY --chown=radar:radar alembic.ini ./
RUN mkdir -p /app/data/snapshots /app/data/imports /app/data/artifacts \
    && chown -R radar:radar /app

USER radar
EXPOSE 8000

ENTRYPOINT ["/usr/bin/tini", "--"]
# PROXY_TRUSTED_IPS must name ONLY the reverse proxy in front of this
# container: trusting every source ('*') lets any client forge
# X-Forwarded-For, which defeats the per-IP login throttle and the audit log.
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.entrypoint:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips=\"${PROXY_TRUSTED_IPS:-127.0.0.1}\""]
