"""Tests for category ownership, date filtering, logout cookie and auth rate limiting."""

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
