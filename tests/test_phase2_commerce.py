"""Phase 2 commerce tests: filters, ETA, cart rules, confirmation failures, concurrency, lifecycle."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.db import get_engine, get_session_factory
from backend.models import Dish, OrderConfirmation, Restaurant, User
from backend.services import ServiceError
from backend.services.commerce_service import (
    add_to_cart,
    cancel_order,
    get_menu,
    place_order,
    preview_order,
    search_restaurants,
    track_order,
)

IST = ZoneInfo("Asia/Kolkata")
OPEN_IST = datetime(2026, 12, 26, 13, 0, tzinfo=IST)


def _new_user(client: TestClient, *, diet: str = "veg", allergens: list[str] | None = None, city: str = "Bengaluru", budget: int | None = 500) -> tuple[dict[str, str], str]:
    resp = client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": allergens or [], "city": city, "budget": budget},
    )
    assert resp.status_code == 201
    data = resp.json()
    return {"Authorization": f"Bearer {data['token']}"}, data["user_id"]


def test_search_filters_pagination_and_eta_formula(client: TestClient, db_session: Session) -> None:
    hdr, uid = _new_user(client, diet="veg", city="Bengaluru")
    user = db_session.query(User).filter(User.id == uid).one()

    res = search_restaurants(
        db_session,
        user,
        cuisine="South Indian",
        veg_only=True,
        max_price=350,
        min_rating=4.0,
        max_eta=30,
        open_only=True,
        page=1,
        page_size=5,
        as_of=OPEN_IST,
    )
    assert res["page"] == 1
    assert res["page_size"] == 5
    assert len(res["items"]) <= 5
    assert len(res["items"]) >= 1
    for item in res["items"]:
        assert item["city"] == "Bengaluru"
        assert item["cuisine"] == "South Indian"
        assert item["rating"] >= 4.0
        assert item["min_eta_minutes"] <= 30
        assert item["is_currently_open"] is True
        assert "description" not in item

    # REST endpoint works with query params
    api_resp = client.get(
        "/api/restaurants",
        params={"cuisine": "South Indian", "max_eta": 30, "page_size": 3},
        headers=hdr,
    )
    assert api_resp.status_code == 200
    assert len(api_resp.json()["items"]) <= 3


def test_single_restaurant_cart_updates_removal_and_budget_warning(db_session: Session, client: TestClient) -> None:
    _, uid = _new_user(client, diet="nonveg", city="Bengaluru", budget=300)
    user = db_session.query(User).filter(User.id == uid).one()

    # Add D0001 (R001, ₹343 -> already > ₹300 budget)
    cart1 = add_to_cart(db_session, user, "D0001", 1, as_of=OPEN_IST)
    assert cart1["restaurant_id"] == "R001"
    assert cart1["items"][0]["quantity"] == 1

    # Update quantity to 2 ("make it two")
    cart2 = add_to_cart(db_session, user, "D0001", 2, as_of=OPEN_IST)
    assert cart2["items"][0]["quantity"] == 2

    # Different restaurant in the same city without replace_cart=True is rejected
    other_dish = (
        db_session.query(Dish)
        .join(Restaurant)
        .filter(
            Restaurant.city == "Bengaluru",
            Restaurant.id != "R001",
            Restaurant.is_open.is_(True),
        )
        .first()
    )
    assert other_dish is not None
    with pytest.raises(ServiceError) as exc_diff:
        add_to_cart(db_session, user, other_dish.id, 1, as_of=OPEN_IST)
    assert exc_diff.value.code == "DIFFERENT_RESTAURANT"

    # Preview includes budget warning when over default_budget
    prev = preview_order(db_session, user, as_of=OPEN_IST)
    assert any("budget" in w.lower() for w in prev["warnings"])

    # Quantity 0 removes item and clears restaurant lock
    cart_empty = add_to_cart(db_session, user, "D0001", 0, as_of=OPEN_IST)
    assert cart_empty["items"] == []
    assert cart_empty["restaurant_id"] is None

    # Now adding from the other Bengaluru restaurant succeeds
    cart_r2 = add_to_cart(db_session, user, other_dish.id, 1, as_of=OPEN_IST)
    assert cart_r2["restaurant_id"] == other_dish.restaurant_id


def test_confirmation_invalid_cases_and_concurrent_place_order(client: TestClient, db_session: Session) -> None:
    _, uid = _new_user(client, diet="nonveg", city="Bengaluru", budget=5000)
    user = db_session.query(User).filter(User.id == uid).one()
    add_to_cart(db_session, user, "D0001", 1, as_of=OPEN_IST)
    prev = preview_order(db_session, user, as_of=OPEN_IST)
    cid = prev["confirmation_id"]

    # 1. Missing or unknown confirmation id
    with pytest.raises(ServiceError) as e_miss:
        place_order(db_session, user, "", as_of=OPEN_IST)
    assert e_miss.value.code == "INVALID_CONFIRMATION"

    with pytest.raises(ServiceError) as e_unk:
        place_order(db_session, user, "00000000-0000-0000-0000-000000000000", as_of=OPEN_IST)
    assert e_unk.value.code == "CONFIRMATION_NOT_FOUND"

    # 2. Expired confirmation id (> 5 min)
    with pytest.raises(ServiceError) as e_exp:
        place_order(db_session, user, cid, as_of=OPEN_IST + timedelta(minutes=6))
    assert e_exp.value.code == "CONFIRMATION_EXPIRED"

    # 3. Cart changed after preview invalidates confirmation
    add_to_cart(db_session, user, "D0001", 2, as_of=OPEN_IST)
    with pytest.raises(ServiceError) as e_chg:
        place_order(db_session, user, cid, as_of=OPEN_IST)
    assert e_chg.value.code == "CART_CHANGED"

    # 4. Concurrent place_order calls on a fresh valid confirmation: exactly ONE succeeds!
    add_to_cart(db_session, user, "D0001", 1, as_of=OPEN_IST)
    prev2 = preview_order(db_session, user, as_of=OPEN_IST)
    cid2 = prev2["confirmation_id"]

    SessionLocal = get_session_factory(get_engine())

    def attempt() -> str:
        with SessionLocal() as s:
            u = s.query(User).filter(User.id == uid).one()
            try:
                order = place_order(s, u, cid2, as_of=OPEN_IST)
                return f"OK:{order['id']}"
            except ServiceError as err:
                return f"ERR:{err.code}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))

    ok_results = [r for r in results if r.startswith("OK:")]
    err_results = [r for r in results if r.startswith("ERR:")]
    assert len(ok_results) == 1, results
    assert len(err_results) == 1, results
    db_session.expire_all()

    # 5. Reusing already-used confirmation fails
    with pytest.raises(ServiceError) as e_used:
        place_order(db_session, user, cid2, as_of=OPEN_IST)
    assert e_used.value.code == "CONFIRMATION_ALREADY_USED"

    # 6. Concurrent place_order with TWO DIFFERENT valid confirmation IDs for the same cart:
    # exactly ONE succeeds (0 duplicates)!
    add_to_cart(db_session, user, "D0001", 1, as_of=OPEN_IST)
    cid_a = preview_order(db_session, user, as_of=OPEN_IST)["confirmation_id"]
    cid_b = preview_order(db_session, user, as_of=OPEN_IST)["confirmation_id"]
    assert cid_a != cid_b

    def attempt_cid(target_cid: str) -> str:
        with SessionLocal() as s:
            u = s.query(User).filter(User.id == uid).one()
            try:
                order = place_order(s, u, target_cid, as_of=OPEN_IST)
                return f"OK:{order['id']}"
            except ServiceError as err:
                return f"ERR:{err.code}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        two_cid_results = list(pool.map(attempt_cid, [cid_a, cid_b]))

    assert sum(1 for r in two_cid_results if r.startswith("OK:")) == 1, two_cid_results
    assert sum(1 for r in two_cid_results if r.startswith("ERR:")) == 1, two_cid_results


def test_order_lifecycle_and_cancel_rules(client: TestClient, db_session: Session) -> None:
    _, uid = _new_user(client, diet="nonveg", city="Bengaluru")
    user = db_session.query(User).filter(User.id == uid).one()

    add_to_cart(db_session, user, "D0001", 1, as_of=OPEN_IST)
    prev = preview_order(db_session, user, as_of=OPEN_IST)
    order = place_order(db_session, user, prev["confirmation_id"], as_of=OPEN_IST)
    oid = order["id"]
    eta = order["eta_minutes"]

    # Lifecycle derived from timestamps across restarts
    assert track_order(db_session, user, oid, as_of=OPEN_IST)["status"] == "PLACED"
    assert track_order(db_session, user, oid, as_of=OPEN_IST + timedelta(seconds=20))["status"] == "ACCEPTED"
    assert track_order(db_session, user, oid, as_of=OPEN_IST + timedelta(minutes=2))["status"] == "PREPARING"
    assert track_order(db_session, user, oid, as_of=OPEN_IST + timedelta(minutes=max(3, eta // 2 + 1)))["status"] == "OUT_FOR_DELIVERY"
    assert track_order(db_session, user, oid, as_of=OPEN_IST + timedelta(minutes=eta + 1))["status"] == "DELIVERED"

    # Cancel fails once PREPARING or later
    with pytest.raises(ServiceError) as e_late_cancel:
        cancel_order(db_session, user, oid, as_of=OPEN_IST + timedelta(minutes=2))
    assert e_late_cancel.value.code == "CANNOT_CANCEL"

    # Cancel succeeds in ACCEPTED (and PLACED)
    cancelled = cancel_order(db_session, user, oid, as_of=OPEN_IST + timedelta(seconds=20))
    assert cancelled["status"] == "CANCELLED"
    assert track_order(db_session, user, oid, as_of=OPEN_IST + timedelta(minutes=eta + 5))["status"] == "CANCELLED"

    # Menu works and returns compact items
    menu = get_menu(db_session, user, "R001", safe_only=True, page=1, page_size=10, as_of=OPEN_IST)
    assert menu["restaurant"]["id"] == "R001"
    assert "description" not in menu["restaurant"]
    assert len(menu["items"]) <= 10
