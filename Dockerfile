FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/home/radar/.local/bin:${PATH}"

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin radar

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /app/data/snapshots /app/data/imports \
    && chown -R radar:radar /app

USER radar
EXPOSE 8000


ENTRYPOINT ["/usr/bin/tini", "--"]
# PROXY_TRUSTED_IPS must name ONLY the reverse proxy in front of this
# container: trusting every source ('*') lets any client forge
# X-Forwarded-For, which defeats the per-IP login throttle and the audit log.
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips=\"${PROXY_TRUSTED_IPS:-127.0.0.1}\""]
