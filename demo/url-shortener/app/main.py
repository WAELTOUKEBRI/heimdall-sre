"""URL shortener API (FastAPI + Redis), built to run on Kubernetes.

Routes:
    GET  /healthz  -> liveness: the process is up
    GET  /readyz   -> readiness: Redis answers
    GET  /metrics  -> Prometheus metrics (requests and latency per route)
    POST /links    -> 201 {"code": ..., "path": "/<code>"}   body: {"url": "https://..."}
    GET  /{code}   -> 301 redirect, or 404
"""

import os
import re
import secrets
from typing import Annotated
from urllib.parse import urlparse

import redis
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app.metrics import MetricsMiddleware, init_error_series, metrics_response

MAX_URL_LENGTH = 2048
CODE_BYTES = 5  # secrets.token_urlsafe(5) gives a 7-character code
MAX_ATTEMPTS = 3
CODE_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,16}")
KEY_PREFIX = "link:"

app = FastAPI(title="url-shortener")
app.add_middleware(MetricsMiddleware)
_client = None


def get_redis():
    """One Redis client per process, configured from the environment."""
    global _client
    if _client is None:
        _client = redis.Redis(
            host=os.environ.get("REDIS_HOST", "localhost"),
            port=int(os.environ.get("REDIS_PORT", "6379")),
            socket_timeout=2,
            decode_responses=True,
        )
    return _client


Redis = Annotated[redis.Redis, Depends(get_redis)]


class LinkIn(BaseModel):
    url: str


def is_valid_url(url):
    if len(url) > MAX_URL_LENGTH:
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz(db: Redis):
    try:
        db.ping()
    except redis.RedisError as err:
        raise HTTPException(status_code=503, detail="redis unavailable") from err
    return {"status": "ready"}


@app.get("/metrics", include_in_schema=False)
def metrics():
    return metrics_response()


@app.post("/links", status_code=201)
def create_link(link: LinkIn, db: Redis):
    if not is_valid_url(link.url):
        raise HTTPException(status_code=400, detail="url must be an http(s) URL of at most 2048 characters")
    for _ in range(MAX_ATTEMPTS):
        code = secrets.token_urlsafe(CODE_BYTES)
        # NX: never overwrite an existing code
        if db.set(KEY_PREFIX + code, link.url, nx=True):
            return {"code": code, "path": f"/{code}"}
    raise HTTPException(status_code=503, detail="could not allocate a unique code, please retry")


@app.get("/{code}")
def resolve_link(code: str, db: Redis):
    if not CODE_PATTERN.fullmatch(code):
        raise HTTPException(status_code=404, detail="unknown code")
    url = db.get(KEY_PREFIX + code)
    if url is None:
        raise HTTPException(status_code=404, detail="unknown code")
    return RedirectResponse(url, status_code=301)


init_error_series(app)
