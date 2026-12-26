"""Phase 1 tests: idempotent seed, auth, CSRF, MCP bearer tokens, and eval token."""

from datetime import timedelta
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.config import Settings, get_settings
from backend.models import ApiToken, Dish, Restaurant, User, utcnow
from backend.security import hash_token, rate_limiter
from backend.seed import seed_database


def test_seed_is_idempotent(db_session: Session) -> None:
    assert db_session.query(Restaurant).count() == 120
    assert db_session.query(Dish).count() == 3000

    # Re-running seed must keep exact counts and IDs without duplicating rows
    r_count, d_count = seed_database(db_session)
    assert (r_count, d_count) == (120, 3000)
    assert db_session.query(Restaurant).count() == 120
    assert db_session.query(Dish).count() == 3000

    r001 = db_session.query(Restaurant).filter(Restaurant.id == "R001").one()
    d0001 = db_session.query(Dish).filter(Dish.id == "D0001").one()
    assert r001.city == "Bengaluru"
    assert d0001.restaurant_id == "R001"
    assert isinstance(d0001.price, int)


def test_signup_login_cookie_and_csrf_protection(client: TestClient, db_session: Session) -> None:
    signup_resp = client.post(
        "/api/auth/signup",
        json={
            "email": "asha@example.com",
            "password": "StrongPassword!1",
            "name": "Asha",
            "city": "Bangalore",
            "address": "12 MG Road, Bengaluru",
            "diet": "veg",
            "allergens": ["Peanuts"],
            "default_budget": 450,
        },
    )
    assert signup_resp.status_code == 201, signup_resp.text
    body = signup_resp.json()
    assert body["user"]["city"] == "Bengaluru"
    assert body["user"]["allergens"] == ["peanut"]
    csrf = body["csrf_token"]
    assert "twiggy_session" in signup_resp.cookies

    set_cookie_hdr = signup_resp.headers.get("set-cookie", "")
    assert "HttpOnly" in set_cookie_hdr
    assert "SameSite=lax" in set_cookie_hdr

    # Password is never stored plaintext
    db_user = db_session.query(User).filter(User.email == "asha@example.com").one()
    assert db_user.password_hash != "StrongPassword!1"
    assert db_user.password_hash.startswith("$argon2")

    # Duplicate email rejected
    dup = client.post(
        "/api/auth/signup",
        json={
            "email": "asha@example.com",
            "password": "StrongPassword!1",
            "name": "Asha",
            "city": "Bengaluru",
            "address": "12 MG Road",
        },
    )
    assert dup.status_code == 409

    # Cookie-authenticated mutation WITHOUT CSRF header is rejected (403)
    no_csrf = client.patch("/api/profile", json={"default_budget": 600})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["detail"]["code"] == "CSRF_FAILED"

    # Cookie-authenticated mutation WITH CSRF header succeeds
    with_csrf = client.patch(
        "/api/profile",
        json={"default_budget": 600},
        headers={"X-CSRF-Token": csrf},
    )
    assert with_csrf.status_code == 200
    assert with_csrf.json()["default_budget"] == 600

    # Logout revokes session
    out = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert out.status_code == 200
    assert client.get("/api/profile").status_code == 401

    # Bad password fails; valid login works
    bad_login = client.post(
        "/api/auth/login",
        json={"email": "asha@example.com", "password": "wrong"},
    )
    assert bad_login.status_code == 401

    good_login = client.post(
        "/api/auth/login",
        json={"email": "asha@example.com", "password": "StrongPassword!1"},
    )
    assert good_login.status_code == 200
    assert client.get("/api/profile").status_code == 200


def test_bearer_token_hashing_expiry_revocation_and_isolation(
    client: TestClient, db_session: Session
) -> None:
    # Create User A and mint a bearer token
    r_a = client.post(
        "/api/auth/signup",
        json={
            "email": "usera@example.com",
            "password": "Password123!",
            "name": "User A",
            "city": "Mumbai",
            "address": "Bandra West, Mumbai",
            "diet": "jain",
        },
    )
    assert r_a.status_code == 201
    csrf_a = r_a.json()["csrf_token"]

    tok_resp = client.post(
        "/api/tokens",
        json={"name": "cursor-mcp", "ttl_days": 10},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert tok_resp.status_code == 201
    raw_token = tok_resp.json()["token"]
    token_id = tok_resp.json()["id"]

    # Raw token is NOT stored in DB; only SHA-256 hash is stored
    db_tok = db_session.query(ApiToken).filter(ApiToken.id == token_id).one()
    assert db_tok.token_hash == hash_token(raw_token)
    assert db_tok.token_hash != raw_token

    # Bearer auth works without session cookie
    client.cookies.clear()
    prof = client.get("/api/profile", headers={"Authorization": f"Bearer {raw_token}"})
    assert prof.status_code == 200
    assert prof.json()["email"] == "usera@example.com"

    # User B cannot see or revoke User A's token
    r_b = client.post(
        "/api/auth/signup",
        json={
            "email": "userb@example.com",
            "password": "Password123!",
            "name": "User B",
            "city": "Delhi",
            "address": "CP, Delhi",
            "diet": "nonveg",
        },
    )
    csrf_b = r_b.json()["csrf_token"]
    assert client.get("/api/tokens").json() == []
    revoke_other = client.delete(f"/api/tokens/{token_id}", headers={"X-CSRF-Token": csrf_b})
    assert revoke_other.status_code == 404

    # User A can revoke their own token via bearer auth
    rev = client.delete(f"/api/tokens/{token_id}", headers={"Authorization": f"Bearer {raw_token}"})
    assert rev.status_code == 200
    assert rev.json()["revoked_at"] is not None

    # Revoked token is immediately rejected
    rejected = client.get("/api/profile", headers={"Authorization": f"Bearer {raw_token}"})
    assert rejected.status_code == 401

    # Expired token is rejected
    tok2 = client.post(
        "/api/tokens",
        json={"name": "short", "ttl_days": 1},
        headers={"X-CSRF-Token": csrf_b},
    ).json()
    db_tok2 = db_session.query(ApiToken).filter(ApiToken.id == tok2["id"]).one()
    db_tok2.expires_at = utcnow() - timedelta(minutes=1)
    db_session.commit()
    exp_resp = client.get("/api/profile", headers={"Authorization": f"Bearer {tok2['token']}"})
    assert exp_resp.status_code == 401


def test_eval_token_contract_validation_and_rate_limit(client: TestClient) -> None:
    # Works with NO auth header
    client.cookies.clear()
    resp = client.post(
        "/api/eval/token",
        json={
            "diet": "eggetarian",
            "allergens": ["Peanuts", "Tree Nuts"],
            "city": "Hyderabad",
            "budget": 500,
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["token"].startswith("twg_eval_")
    assert data["city"] == "Hyderabad"
    assert data["allergens"] == ["peanut", "tree_nut"]

    # Token authenticates the fresh eval user and has default city location
    prof = client.get("/api/profile", headers={"Authorization": f"Bearer {data['token']}"})
    assert prof.status_code == 200
    p = prof.json()
    assert p["is_eval"] is True
    assert p["diet"] == "eggetarian"
    assert p["default_budget"] == 500
    assert 17.3 <= p["lat"] <= 17.5

    # Invalid diet or unknown city fails validation
    bad_diet = client.post(
        "/api/eval/token",
        json={"diet": "keto", "allergens": [], "city": "Mumbai", "budget": 400},
    )
    assert bad_diet.status_code == 422

    bad_city = client.post(
        "/api/eval/token",
        json={"diet": "veg", "allergens": [], "city": "Atlantis", "budget": 400},
    )
    assert bad_city.status_code == 422

    # Supports repeated automated runs (e.g. 40 intents) without hitting default rate limit
    rate_limiter.reset()
    for _ in range(45):
        r = client.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": [], "city": "Pune"},
        )
        assert r.status_code == 201

    # Rate limit triggers once per-minute threshold is exceeded, and cannot be bypassed via X-Forwarded-For
    limit = get_settings().eval_rate_limit_per_min
    hit_429 = False
    for idx in range(limit):
        r = client.post(
            "/api/eval/token",
            headers={"X-Forwarded-For": f"203.0.113.{idx % 250 + 1}"},
            json={"diet": "veg", "allergens": [], "city": "Pune"},
        )
        if r.status_code == 429:
            hit_429 = True
            break
    assert hit_429 is True


def test_database_url_strips_quotes_and_normalizes_driver() -> None:
    s1 = Settings(database_url='"postgresql://user:p%40ss@ep-test.neon.tech/neondb?sslmode=require"')
    assert s1.database_url == "postgresql+psycopg://user:p%40ss@ep-test.neon.tech/neondb?sslmode=require"

    s2 = Settings(database_url="  'postgres://user:pass@host/db'  ")
    assert s2.database_url == "postgresql+psycopg://user:pass@host/db"
