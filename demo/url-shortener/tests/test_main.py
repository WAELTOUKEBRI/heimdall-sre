import fakeredis
import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture
def db():
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def client(db):
    main.app.dependency_overrides[main.get_redis] = lambda: db
    yield TestClient(main.app, follow_redirects=False)
    main.app.dependency_overrides.clear()


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_readyz_when_redis_answers(client):
    assert client.get("/readyz").status_code == 200


def test_readyz_when_redis_is_down():
    class DownRedis:
        def ping(self):
            import redis

            raise redis.ConnectionError("down")

    main.app.dependency_overrides[main.get_redis] = lambda: DownRedis()
    try:
        response = TestClient(main.app).get("/readyz")
    finally:
        main.app.dependency_overrides.clear()
    assert response.status_code == 503


def test_create_then_resolve(client, db):
    created = client.post("/links", json={"url": "https://example.com/page"})
    assert created.status_code == 201
    code = created.json()["code"]
    assert db.get("link:" + code) == "https://example.com/page"

    resolved = client.get(f"/{code}")
    assert resolved.status_code == 301
    assert resolved.headers["location"] == "https://example.com/page"


@pytest.mark.parametrize(
    "url", ["ftp://example.com", "not a url", "https://", "https://example.com/" + "a" * 2048]
)
def test_invalid_urls_are_rejected(client, db, url):
    assert client.post("/links", json={"url": url}).status_code == 400
    assert db.keys("*") == []


def test_missing_url_is_rejected(client):
    assert client.post("/links", json={}).status_code == 422


def test_code_collision_never_overwrites(client, db, monkeypatch):
    db.set("link:taken01", "https://old.example")
    codes = iter(["taken01", "fresh01"])
    monkeypatch.setattr(main.secrets, "token_urlsafe", lambda _n: next(codes))

    created = client.post("/links", json={"url": "https://new.example"})

    assert created.json()["code"] == "fresh01"
    assert db.get("link:taken01") == "https://old.example"


def test_gives_up_after_max_attempts(client, db, monkeypatch):
    db.set("link:taken01", "https://old.example")
    monkeypatch.setattr(main.secrets, "token_urlsafe", lambda _n: "taken01")
    assert client.post("/links", json={"url": "https://new.example"}).status_code == 503


@pytest.mark.parametrize("code", ["unknown1", "a" * 17, "bad.code"])
def test_unknown_or_malformed_code(client, code):
    assert client.get(f"/{code}").status_code == 404
