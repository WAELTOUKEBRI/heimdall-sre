"""Prometheus metrics for the API: request count and latency per route and status.

Labels use the route template ("/{code}"), never the raw path, so the number of
series stays bounded whatever URLs clients send. Probe endpoints are not counted:
they measure the kubelet, not users, and would hide real errors in the SLO.
"""

import time

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

EXCLUDED_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})
UNMATCHED_ROUTE = "<unmatched>"

registry = CollectorRegistry()

REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests handled, by method, route template and status code.",
    ["method", "route", "status"],
    registry=registry,
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "Time spent handling HTTP requests, by method and route template.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2),
    registry=registry,
)


def route_template(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", UNMATCHED_ROUTE)


class MetricsMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.url.path in EXCLUDED_PATHS:
            return await call_next(request)

        start = time.perf_counter()
        status = 500  # an exception that escapes the app becomes a 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = route_template(request)
            REQUESTS.labels(request.method, route, str(status)).inc()
            LATENCY.labels(request.method, route).observe(time.perf_counter() - start)


def init_error_series(app) -> None:
    """Creates the 5xx series of every route at 0.

    A counter series only appears with its first increment, and Prometheus cannot
    compute a rate from a single sample: without this, the first burst of errors
    after a deploy would be invisible to the error-rate alert.
    """
    for route in app.routes:
        path = getattr(route, "path", None)
        if path is None or path in EXCLUDED_PATHS:
            continue
        for method in getattr(route, "methods", None) or ():
            if method == "HEAD":
                continue
            for status in ("500", "503"):
                REQUESTS.labels(method, path, status)


def metrics_response() -> Response:
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
