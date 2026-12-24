"""Tests for category ownership, date filtering, logout cookie and auth rate limiting."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from main import app


def _signup_and_login(client, name):
    client.post(
        "/signup",
        json={
            "full_name": name,
            "birth_date": "2000-01-15",
            "location": "NYC",
            "savings_goal": 1000.0,
            "password": "SecurePass123!",
        },
    )
    client.post("/login", data={"username": name, "password": "SecurePass123!"})


def _create_category(client, name="Food"):
    return client.post("/categories", json={"name": name}).json()["id"]


def _expense(category_id, day="2024-03-10", amount=10.0):
    return {"description": "x", "amount": amount, "date": day, "category_id": category_id}


class TestCategoryOwnership:
    def test_cannot_use_other_users_category(self, client):
        _signup_and_login(client, "alice")
        alice_cat = _create_category(client)

        other = TestClient(app)
        _signup_and_login(other, "bob")

        r = other.post("/expenses", json=_expense(alice_cat))
        assert r.status_code == 400

    def test_can_use_own_category(self, client):
        _signup_and_login(client, "alice")
        cat = _create_category(client)
        assert client.post("/expenses", json=_expense(cat)).status_code == 200

    def test_cannot_delete_category_in_use(self, client):
        _signup_and_login(client, "alice")
        cat = _create_category(client)
        client.post("/expenses", json=_expense(cat))
        assert client.delete(f"/categories/{cat}").status_code == 409


class TestDateFilter:
    def test_end_date_is_inclusive(self, client):
        _signup_and_login(client, "alice")
        cat = _create_category(client)
        client.post("/expenses", json=_expense(cat, "2024-03-10"))
        client.post("/expenses", json=_expense(cat, "2024-03-11"))

        r = client.get("/expenses", params={"start_date": "2024-03-10", "end_date": "2024-03-10"})
        assert [e["date"] for e in r.json()] == ["2024-03-10"]

    def test_invalid_date_returns_422(self, client):
        _signup_and_login(client, "alice")
        assert client.get("/expenses", params={"start_date": "not-a-date"}).status_code == 422

    def test_update_keeps_date(self, client):
        _signup_and_login(client, "alice")
        cat = _create_category(client)
        exp_id = client.post("/expenses", json=_expense(cat)).json()["id"]
        r = client.put(f"/expenses/{exp_id}", json=_expense(cat, "2024-04-01", 20.0))
        assert r.status_code == 200
        assert r.json()["date"] == "2024-04-01"


class TestAuthHardening:
    def test_login_is_rate_limited(self, client):
        from app.api.routes import endpoints

        statuses = [
            client.post("/login", data={"username": "nobody", "password": "x"}).status_code
            for _ in range(endpoints.AUTH_RATE_LIMIT + 1)
        ]
        assert statuses[:-1] == [401] * endpoints.AUTH_RATE_LIMIT
        assert statuses[-1] == 429

    def test_logout_clears_cookie(self, client):
        _signup_and_login(client, "alice")
        client.post("/logout")
        assert client.get("/users/me").status_code == 401

    def test_429_includes_retry_after(self, client):
        from app.api.routes import endpoints

        for _ in range(endpoints.AUTH_RATE_LIMIT):
            client.post("/login", data={"username": "nobody", "password": "x"})
        r = client.post("/login", data={"username": "nobody", "password": "x"})
        assert r.status_code == 429
        assert 1 <= int(r.headers["Retry-After"]) <= endpoints.AUTH_RATE_WINDOW_SECONDS

    def test_login_and_signup_have_separate_buckets(self, client):
        from app.api.routes import endpoints

        for _ in range(endpoints.AUTH_RATE_LIMIT + 1):
            client.post("/login", data={"username": "nobody", "password": "x"})
        r = client.post(
            "/signup",
            json={
                "full_name": "alice",
                "birth_date": "2000-01-15",
                "location": "NYC",
                "savings_goal": 1000.0,
                "password": "SecurePass123!",
            },
        )
        assert r.status_code == 200

    def test_spoofed_leftmost_forwarded_for_does_not_evade_limit(self, client):
        from app.api.routes import endpoints

        statuses = [
            client.post(
                "/login",
                data={"username": "nobody", "password": "x"},
                headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.7"},
            ).status_code
            for i in range(endpoints.AUTH_RATE_LIMIT + 1)
        ]
        assert statuses[-1] == 429

    def test_different_proxy_seen_clients_have_own_limit(self, client):
        from app.api.routes import endpoints

        for _ in range(endpoints.AUTH_RATE_LIMIT + 1):
            client.post("/login", data={"username": "n", "password": "x"}, headers={"X-Forwarded-For": "203.0.113.7"})
        r = client.post("/login", data={"username": "n", "password": "x"}, headers={"X-Forwarded-For": "203.0.113.8"})
        assert r.status_code == 401


class TestLimiterInternals:
    @staticmethod
    def _request(ip, path="/login"):
        from types import SimpleNamespace

        return SimpleNamespace(
            headers={}, client=SimpleNamespace(host=ip), url=SimpleNamespace(path=path)
        )

    def test_idle_entries_are_purged_above_threshold(self, monkeypatch):
        from app.api.routes import endpoints

        monkeypatch.setattr(endpoints, "AUTH_PURGE_THRESHOLD", 2)
        monkeypatch.setattr(endpoints, "AUTH_RATE_WINDOW_SECONDS", 0)
        for i in range(3):
            endpoints.auth_rate_limit(self._request(f"192.0.2.{i}"))
        time.sleep(0.01)
        endpoints.auth_rate_limit(self._request("192.0.2.99"))
        assert len(endpoints._auth_attempts) == 1

    def test_concurrent_calls_do_not_raise(self):
        from app.api.routes import endpoints

        def hit(i):
            try:
                endpoints.auth_rate_limit(self._request(f"198.51.100.{i % 50}"))
            except HTTPException:
                pass

        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(hit, range(2000)))


class TestSecretKeyGuard:
    @pytest.mark.parametrize("secret", ["", "   ", "dev-secret-key"])
    def test_rejects_weak_key_in_production(self, secret):
        from app.api.routes.endpoints import validate_secret_key

        with pytest.raises(RuntimeError):
            validate_secret_key(secret, cookie_secure=True)

    def test_allows_private_key_or_dev_mode(self):
        from app.api.routes.endpoints import validate_secret_key

        validate_secret_key("a-private-value", cookie_secure=True)
        validate_secret_key("dev-secret-key", cookie_secure=False)
