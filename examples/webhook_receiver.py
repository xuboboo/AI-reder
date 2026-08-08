"""Reference receiver for PC Software Radar signed webhooks.

Run:
    export RADAR_WEBHOOK_SECRET='replace-me'
    uvicorn examples.webhook_receiver:app --host 0.0.0.0 --port 9000

Production note: replace the in-memory replay cache with Redis or a database table
that has a unique key on delivery_id and an expiry/retention policy.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections import OrderedDict

from fastapi import FastAPI, Header, HTTPException, Request

app = FastAPI(title="PC Software Radar Webhook Receiver Example")
SECRET = os.environ.get("RADAR_WEBHOOK_SECRET", "")
MAX_CLOCK_SKEW_SECONDS = int(os.environ.get("RADAR_WEBHOOK_MAX_SKEW", "300"))
MAX_REPLAY_CACHE = 10000
_seen: OrderedDict[str, int] = OrderedDict()


def _prune(now: int) -> None:
    cutoff = now - MAX_CLOCK_SKEW_SECONDS
    while _seen:
        key, created = next(iter(_seen.items()))
        if created >= cutoff and len(_seen) <= MAX_REPLAY_CACHE:
            break
        _seen.pop(key, None)


@app.post("/radar-webhook")
async def radar_webhook(
    request: Request,
    x_radar_timestamp: str = Header(alias="X-Radar-Timestamp"),
    x_radar_delivery: str = Header(alias="X-Radar-Delivery"),
    x_radar_signature: str = Header(alias="X-Radar-Signature"),
):
    if not SECRET:
        raise HTTPException(503, "RADAR_WEBHOOK_SECRET is not configured")
    try:
        timestamp = int(x_radar_timestamp)
    except ValueError as exc:
        raise HTTPException(400, "invalid timestamp") from exc
    now = int(time.time())
    if abs(now - timestamp) > MAX_CLOCK_SKEW_SECONDS:
        raise HTTPException(401, "expired webhook")

    raw = await request.body()
    expected = hmac.new(
        SECRET.encode("utf-8"),
        x_radar_timestamp.encode("ascii") + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    if not x_radar_signature.startswith("v1=") or not hmac.compare_digest(
        x_radar_signature[3:], expected
    ):
        raise HTTPException(401, "invalid signature")

    _prune(now)
    if x_radar_delivery in _seen:
        raise HTTPException(409, "replayed delivery")
    _seen[x_radar_delivery] = now

    payload = await request.json()
    # Process payload here. Return only after durable handling when appropriate.
    return {"accepted": True, "delivery_id": x_radar_delivery, "type": payload.get("type")}
