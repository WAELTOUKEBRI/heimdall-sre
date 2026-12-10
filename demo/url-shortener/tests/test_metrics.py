import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from app import main
from app.metrics import LATENCY, REQUESTS


def count(method, route, status):
    return REQUESTS.labels(method, route, status)._value.get()


def observations(method, route):
    for metric in LATENCY.collect():
        for sample in metric.samples:
            if (
                sample.name.endswith("_count")
                and sample.labels.get("method") == method
                and sample.labels.get("route") == route
            ):
                return sample.value
    return 0.0


@pytest.fixture
def client():
    db = fakeredis.FakeRedis(decode_responses=True)
    main.app.dependency_overrides[main.get_redis] = lambda: db
    yield TestClient(main.app, follow_redirects=False)
    main.app.dependency_overrides.clear()


def test_metrics_endpoint_exposes_prometheus_text(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "http_requests_total" in response.text


def test_metrics_route_is_not_shadowed_by_short_codes(client):
    # "/{code}" would otherwise treat "metrics" as an unknown short code.
    assert "http_request_duration_seconds" in client.get("/metrics").text


def test_requests_are_counted_by_route_template(client):
    before = count("GET", "/{code}", "404")
    client.get("/abc123")
    client.get("/xyz789")
    assert count("GET", "/{code}", "404") == before + 2


def test_latency_is_observed(client):
    before = observations("POST", "/links")
    client.post("/links", json={"url": "https://example.com"})
    assert observations("POST", "/links") == before + 1


def test_probes_are_not_counted(client):
    before = count("GET", "/healthz", "200")
    client.get("/healthz")
    assert count("GET", "/healthz", "200") == before


def test_unhandled_error_is_counted_as_500():
    class BrokenRedis:
        def set(self, *args, **kwargs):
            raise redis.ConnectionError("Connection refused")

    main.app.dependency_overrides[main.get_redis] = lambda: BrokenRedis()
    before = count("POST", "/links", "500")
    try:
        response = TestClient(main.app, raise_server_exceptions=False).post(
            "/links", json={"url": "https://example.com"}
        )
    finally:
        main.app.dependency_overrides.clear()
    assert response.status_code == 500
    assert count("POST", "/links", "500") == before + 1


def test_error_series_exist_before_any_error(client):
    text = client.get("/metrics").text
    assert 'http_requests_total{method="POST",route="/links",status="500"}' in text
    assert 'http_requests_total{method="GET",route="/{code}",status="503"}' in text
    assert 'route="/healthz",status="500"' not in text
