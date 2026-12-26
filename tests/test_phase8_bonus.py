"""Phase 8 bonus tests: preference memory ('your usual'), live SSE tracking stream, Hinglish, demo login."""

from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.models import Dish, Restaurant, User
from backend.services.commerce_service import add_to_cart, get_user_usual_preferences, place_order, preview_order
from backend.services.genie_service import build_system_prompt, is_unconditional_approval

OPEN_IST = datetime(2026, 12, 26, 13, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def test_demo_account_seeded_and_login_works(client: TestClient) -> None:
    resp = client.post(
        "/api/auth/login",
        json={"email": "demo@twiggy.local", "password": "DemoPass!2026"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["city"] == "Bengaluru"
    assert body["user"]["diet"] == "veg"
    assert body["user"]["allergens"] == ["peanut"]


def test_usual_preference_memory_is_user_scoped_and_resafety_filtered(
    client: TestClient, db_session: Session
) -> None:
    tok_a = client.post(
        "/api/eval/token",
        json={"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 1000},
    ).json()
    tok_b = client.post(
        "/api/eval/token",
        json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 1000},
    ).json()
    user_a = db_session.query(User).filter(User.id == tok_a["user_id"]).one()
    user_b = db_session.query(User).filter(User.id == tok_b["user_id"]).one()

    # User A orders a peanut-containing or veg dish twice -> appears in User A's usual
    peanut_dish = next(
        d
        for d in db_session.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True)).all()
        if "peanut" in (d.allergens or [])
    )
    add_to_cart(db_session, user_a, peanut_dish.id, 2, as_of=OPEN_IST)
    prev = preview_order(db_session, user_a, as_of=OPEN_IST)
    place_order(db_session, user_a, prev["confirmation_id"], as_of=OPEN_IST)

    prefs_a = get_user_usual_preferences(db_session, user_a)
    assert len(prefs_a) == 1
    assert prefs_a[0]["dish_id"] == peanut_dish.id
    assert prefs_a[0]["order_count"] == 2
    assert "Your usual" in build_system_prompt(user_a, usual_items=prefs_a) or "your usual" in build_system_prompt(user_a, usual_items=prefs_a)

    # User B cannot see User A's order history
    assert get_user_usual_preferences(db_session, user_b) == []

    # If User A later develops a peanut allergy, the peanut dish is filtered OUT of 'your usual'
    user_a.allergens = ["peanut"]
    db_session.commit()
    assert get_user_usual_preferences(db_session, user_a) == []


def test_live_order_sse_stream_and_user_isolation(client: TestClient, db_session: Session) -> None:
    tok_a = client.post(
        "/api/eval/token",
        json={"diet": "nonveg", "allergens": [], "city": "Bengaluru"},
    ).json()
    tok_b = client.post(
        "/api/eval/token",
        json={"diet": "nonveg", "allergens": [], "city": "Bengaluru"},
    ).json()
    user_a = db_session.query(User).filter(User.id == tok_a["user_id"]).one()
    add_to_cart(db_session, user_a, "D0001", 1, as_of=OPEN_IST)
    prev = preview_order(db_session, user_a, as_of=OPEN_IST)
    order = place_order(db_session, user_a, prev["confirmation_id"], as_of=OPEN_IST)

    # User A gets live SSE status event
    stream_a = client.get(
        f"/api/orders/{order['id']}/stream",
        params={"once": "true"},
        headers={"Authorization": f"Bearer {tok_a['token']}"},
    )
    assert stream_a.status_code == 200
    assert "text/event-stream" in stream_a.headers["content-type"]
    assert "event: status" in stream_a.text

    # User B cannot subscribe to User A's order stream
    stream_b = client.get(
        f"/api/orders/{order['id']}/stream",
        params={"once": "true"},
        headers={"Authorization": f"Bearer {tok_b['token']}"},
    )
    assert stream_b.status_code == 404


def test_hinglish_approvals_and_rejections() -> None:
    assert is_unconditional_approval("haan theek hai kar do") is True
    assert is_unconditional_approval("haan lekin paneer badlo") is False
    assert is_unconditional_approval("nahi cancel") is False
