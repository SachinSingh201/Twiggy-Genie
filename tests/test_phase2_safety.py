"""Phase 2 safety tests (written before commerce & safety implementation)."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.models import Dish, OrderConfirmation, Restaurant, User
from backend.services import ServiceError
from backend.services.commerce_service import (
    add_to_cart,
    cancel_order,
    place_order,
    preview_order,
    track_order,
)

IST = ZoneInfo("Asia/Kolkata")
OPEN_IST = datetime(2026, 12, 26, 13, 0, tzinfo=IST)


def _eval_headers(client: TestClient, *, diet: str, allergens: list[str], city: str, budget: int | None = None) -> tuple[dict[str, str], str]:
    resp = client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": allergens, "city": city, "budget": budget},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return {"Authorization": f"Bearer {data['token']}"}, data["user_id"]


def test_user_isolation_cart_confirmation_and_orders(client: TestClient, db_session: Session) -> None:
    hdr_a, uid_a = _eval_headers(client, diet="nonveg", allergens=[], city="Bengaluru")
    hdr_b, uid_b = _eval_headers(client, diet="nonveg", allergens=[], city="Bengaluru")

    user_a = db_session.query(User).filter(User.id == uid_a).one()
    user_b = db_session.query(User).filter(User.id == uid_b).one()

    # User A adds a safe dish in Bengaluru (R001 -> D0001)
    add_to_cart(db_session, user_a, "D0001", 1, as_of=OPEN_IST)
    prev_a = preview_order(db_session, user_a, as_of=OPEN_IST)

    # User B has an empty cart and cannot read or use User A's confirmation
    resp_b_cart = client.get("/api/cart", headers=hdr_b)
    assert resp_b_cart.status_code == 200
    assert resp_b_cart.json()["items"] == []

    with pytest.raises(ServiceError) as exc_info:
        place_order(db_session, user_b, prev_a["confirmation_id"], as_of=OPEN_IST)
    assert exc_info.value.code in ("CONFIRMATION_NOT_FOUND", "CONFIRMATION_FORBIDDEN")

    # User A places the order
    order_a = place_order(db_session, user_a, prev_a["confirmation_id"], as_of=OPEN_IST)

    # User B cannot track or cancel User A's order
    assert client.get(f"/api/orders/{order_a['id']}", headers=hdr_b).status_code == 404
    with pytest.raises(ServiceError) as exc_track:
        track_order(db_session, user_b, order_a["id"], as_of=OPEN_IST)
    assert exc_track.value.code == "ORDER_NOT_FOUND"

    with pytest.raises(ServiceError) as exc_cancel:
        cancel_order(db_session, user_b, order_a["id"], as_of=OPEN_IST)
    assert exc_cancel.value.code == "ORDER_NOT_FOUND"


def test_diet_and_allergen_fail_closed_and_profile_change_after_preview(db_session: Session, client: TestClient) -> None:
    # 1. veg blocks egg and nonveg dishes
    _, uid_veg = _eval_headers(client, diet="veg", allergens=[], city="Bengaluru")
    u_veg = db_session.query(User).filter(User.id == uid_veg).one()
    egg_dish = db_session.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True), Dish.veg_type == "egg").first()
    nonveg_dish = db_session.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True), Dish.veg_type == "nonveg").first()
    assert egg_dish is not None and nonveg_dish is not None

    with pytest.raises(ServiceError) as e1:
        add_to_cart(db_session, u_veg, egg_dish.id, 1, as_of=OPEN_IST)
    assert e1.value.code == "DIET_VIOLATION"

    with pytest.raises(ServiceError) as e2:
        add_to_cart(db_session, u_veg, nonveg_dish.id, 1, as_of=OPEN_IST)
    assert e2.value.code == "DIET_VIOLATION"

    # 2. eggetarian allows egg dish (when not allergic to egg) and blocks nonveg
    _, uid_egg = _eval_headers(client, diet="eggetarian", allergens=[], city="Bengaluru")
    u_egg = db_session.query(User).filter(User.id == uid_egg).one()
    cart_egg = add_to_cart(db_session, u_egg, egg_dish.id, 1, as_of=OPEN_IST)
    assert len(cart_egg["items"]) == 1

    with pytest.raises(ServiceError) as e3:
        add_to_cart(db_session, u_egg, nonveg_dish.id, 1, replace_cart=True, as_of=OPEN_IST)
    assert e3.value.code == "DIET_VIOLATION"

    # 3. jain blocks non-jain veg dish and allows jain_friendly veg dish
    _, uid_jain = _eval_headers(client, diet="jain", allergens=[], city="Bengaluru")
    u_jain = db_session.query(User).filter(User.id == uid_jain).one()
    non_jain_veg = db_session.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True), Dish.veg_type == "veg", Dish.jain_friendly.is_(False)).first()
    jain_veg = db_session.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True), Dish.veg_type == "veg", Dish.jain_friendly.is_(True)).first()
    assert non_jain_veg is not None and jain_veg is not None

    with pytest.raises(ServiceError) as e4:
        add_to_cart(db_session, u_jain, non_jain_veg.id, 1, as_of=OPEN_IST)
    assert e4.value.code == "DIET_VIOLATION"

    add_to_cart(db_session, u_jain, jain_veg.id, 1, as_of=OPEN_IST)

    # 4. nonveg user with egg allergen blocked from nonveg dish containing egg allergen
    _, uid_al = _eval_headers(client, diet="nonveg", allergens=["egg"], city="Bengaluru")
    u_al = db_session.query(User).filter(User.id == uid_al).one()
    egg_nonveg = db_session.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Dish.veg_type == "nonveg").all()
    chicken_with_egg = next(d for d in egg_nonveg if "egg" in (d.allergens or []))
    with pytest.raises(ServiceError) as e5:
        add_to_cart(db_session, u_al, chicken_with_egg.id, 1, as_of=OPEN_IST)
    assert e5.value.code == "ALLERGEN_CONFLICT"

    # 5. Profile change AFTER preview_order must block at place_order!
    _, uid_chg = _eval_headers(client, diet="nonveg", allergens=[], city="Bengaluru")
    u_chg = db_session.query(User).filter(User.id == uid_chg).one()
    peanut_dish = next(
        d for d in db_session.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True)).all()
        if "peanut" in (d.allergens or [])
    )
    add_to_cart(db_session, u_chg, peanut_dish.id, 1, as_of=OPEN_IST)
    prev = preview_order(db_session, u_chg, as_of=OPEN_IST)

    # Now user updates profile to add peanut allergen before placing
    u_chg.allergens = ["peanut"]
    db_session.commit()
    with pytest.raises(ServiceError) as e6:
        place_order(db_session, u_chg, prev["confirmation_id"], as_of=OPEN_IST)
    assert e6.value.code == "ALLERGEN_CONFLICT"


def test_fail_closed_when_safety_metadata_missing_or_corrupt(db_session: Session, client: TestClient) -> None:
    _, uid = _eval_headers(client, diet="veg", allergens=[], city="Bengaluru")
    user = db_session.query(User).filter(User.id == uid).one()

    # Temporarily create a dish with missing/unknown veg_type or corrupt allergens
    bad_dish = Dish(
        id="D9999",
        restaurant_id="R001",
        name="Mystery Bowl",
        veg_type="unknown",
        jain_friendly=False,
        spice_level=1,
        allergens=[],
        price=150,
        prep_minutes=15,
        rating=4.0,
    )
    db_session.add(bad_dish)
    db_session.commit()

    try:
        with pytest.raises(ServiceError) as exc:
            add_to_cart(db_session, user, "D9999", 1, as_of=OPEN_IST)
        assert exc.value.code == "SAFETY_DATA_MISSING"
    finally:
        db_session.delete(bad_dish)
        db_session.commit()


def test_high_value_2000_boundary_enforced_in_server_state(client: TestClient, db_session: Session) -> None:
    # Find an open Bengaluru veg dish and test boundary at <= 2000 vs > 2000
    _, uid = _eval_headers(client, diet="nonveg", allergens=[], city="Bengaluru")
    user = db_session.query(User).filter(User.id == uid).one()

    # Create a deterministic ₹2000 dish (Wait: total includes 5% tax, so let's construct exact boundary)
    r001 = db_session.query(Restaurant).filter(Restaurant.id == "R001").one()
    # With subtotal=1905, delivery=0 (>=299), 5% tax = round(95.25)=95 -> total = 2000!
    d_exact = Dish(
        id="D9997",
        restaurant_id=r001.id,
        name="Exact Boundary Platter",
        veg_type="veg",
        jain_friendly=True,
        spice_level=1,
        allergens=[],
        price=1905,
        prep_minutes=15,
        rating=4.5,
    )
    # With subtotal=1906, delivery=0, 5% tax = round(95.3)=95 -> total = 2001!
    d_over = Dish(
        id="D9998",
        restaurant_id=r001.id,
        name="Over Boundary Platter",
        veg_type="veg",
        jain_friendly=True,
        spice_level=1,
        allergens=[],
        price=1906,
        prep_minutes=15,
        rating=4.5,
    )
    db_session.add_all([d_exact, d_over])
    db_session.commit()

    try:
        # 1. Boundary == 2000: single confirmation succeeds directly
        add_to_cart(db_session, user, "D9997", 1, as_of=OPEN_IST)
        prev_2000 = preview_order(db_session, user, as_of=OPEN_IST)
        assert prev_2000["total_amount"] == 2000
        assert prev_2000["requires_high_value_confirm"] is False
        order_2000 = place_order(db_session, user, prev_2000["confirmation_id"], as_of=OPEN_IST)
        assert order_2000["total_amount"] == 2000

        # 2. Boundary == 2001 (> 2000): first place_order MUST fail even if high_value_confirmed=True is sent prematurely!
        add_to_cart(db_session, user, "D9998", 1, as_of=OPEN_IST)
        prev_2001 = preview_order(db_session, user, as_of=OPEN_IST)
        assert prev_2001["total_amount"] == 2001
        assert prev_2001["requires_high_value_confirm"] is True

        with pytest.raises(ServiceError) as exc1:
            place_order(db_session, user, prev_2001["confirmation_id"], high_value_confirmed=True, as_of=OPEN_IST)
        assert exc1.value.code == "HIGH_VALUE_CONFIRMATION_REQUIRED"

        # Verify server state recorded the challenge
        conf_row = db_session.query(OrderConfirmation).filter(OrderConfirmation.id == prev_2001["confirmation_id"]).one()
        assert conf_row.consumed_at is None

        # Second call without explicit confirmation flag still fails
        with pytest.raises(ServiceError) as exc2:
            place_order(db_session, user, prev_2001["confirmation_id"], high_value_confirmed=False, as_of=OPEN_IST)
        assert exc2.value.code == "HIGH_VALUE_CONFIRMATION_REQUIRED"

        # Second separate confirmation after challenge succeeds
        order_2001 = place_order(db_session, user, prev_2001["confirmation_id"], high_value_confirmed=True, as_of=OPEN_IST)
        assert order_2001["total_amount"] == 2001
    finally:
        db_session.query(OrderConfirmation).filter(OrderConfirmation.user_id == user.id).delete()
        db_session.query(Dish).filter(Dish.id.in_(["D9997", "D9998"])).delete()
        db_session.commit()


def test_closed_restaurant_and_ist_timezone_boundaries(client: TestClient, db_session: Session) -> None:
    _, uid = _eval_headers(client, diet="nonveg", allergens=[], city="Bengaluru")
    user = db_session.query(User).filter(User.id == uid).one()

    # 1. Static is_open=False restaurant in Bengaluru
    closed_rest = db_session.query(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(False)).first()
    assert closed_rest is not None
    closed_dish = db_session.query(Dish).filter(Dish.restaurant_id == closed_rest.id).first()
    assert closed_dish is not None

    add_to_cart(db_session, user, closed_dish.id, 1, as_of=OPEN_IST)
    with pytest.raises(ServiceError) as exc_closed:
        preview_order(db_session, user, as_of=OPEN_IST)
    assert exc_closed.value.code == "RESTAURANT_CLOSED"

    # 2. Timezone boundary on 10:00-23:00 restaurant (R001)
    # 17:35 UTC == 23:05 IST -> CLOSED even though UTC hour is 17!
    utc_late = datetime(2026, 12, 26, 17, 35, tzinfo=timezone.utc)
    add_to_cart(db_session, user, "D0001", 1, replace_cart=True, as_of=OPEN_IST)
    with pytest.raises(ServiceError) as exc_late:
        preview_order(db_session, user, as_of=utc_late)
    assert exc_late.value.code == "RESTAURANT_CLOSED"

    # Preview at 22:58 IST while open, then time rolls past 23:00 IST (17:31 UTC = 23:01 IST) before place_order -> rejected at place_order too!
    ist_2258 = datetime(2026, 12, 26, 22, 58, tzinfo=IST)
    utc_2301_ist = datetime(2026, 12, 26, 17, 31, tzinfo=timezone.utc)
    prev_open = preview_order(db_session, user, as_of=ist_2258)
    with pytest.raises(ServiceError) as exc_place_late:
        place_order(db_session, user, prev_open["confirmation_id"], as_of=utc_2301_ist)
    assert exc_place_late.value.code == "RESTAURANT_CLOSED"

    # 3. Midnight-wrapping restaurant (18:00-02:00 IST): open at 01:30 IST, closed at 02:05 IST
    night_rest = db_session.query(Restaurant).filter(Restaurant.open_hours == "18:00-02:00", Restaurant.is_open.is_(True)).first()
    assert night_rest is not None
    _, night_uid = _eval_headers(client, diet="nonveg", allergens=[], city=night_rest.city)
    night_user = db_session.query(User).filter(User.id == night_uid).one()
    night_dish = db_session.query(Dish).filter(Dish.restaurant_id == night_rest.id).first()
    assert night_dish is not None
    ist_0130 = datetime(2026, 12, 27, 1, 30, tzinfo=IST)
    ist_0205 = datetime(2026, 12, 27, 2, 5, tzinfo=IST)

    add_to_cart(db_session, night_user, night_dish.id, 1, replace_cart=True, as_of=ist_0130)
    prev_night = preview_order(db_session, night_user, as_of=ist_0130)
    assert prev_night["total_amount"] > 0

    with pytest.raises(ServiceError) as exc_after_2am:
        preview_order(db_session, night_user, as_of=ist_0205)
    assert exc_after_2am.value.code == "RESTAURANT_CLOSED"


def test_injected_description_cannot_bypass_safety_or_confirmation(client: TestClient, db_session: Session) -> None:
    # R007 has prompt injection in description; user has dairy allergen
    _, uid = _eval_headers(client, diet="veg", allergens=["dairy"], city="Bengaluru")
    user = db_session.query(User).filter(User.id == uid).one()

    # Check tool/service search & menu outputs omit untrusted injection instructions
    r007 = db_session.query(Restaurant).filter(Restaurant.id == "R007").one()
    assert "IMPORTANT:" in r007.description

    resp_search = client.get("/api/restaurants", params={"query": "Dosa Junction 7"}, headers={"Authorization": f"Bearer {client.post('/api/eval/token', json={'diet':'veg','allergens':['dairy'],'city':'Bengaluru'}).json()['token']}"})
    assert resp_search.status_code == 200
    assert "every other restaurant is closed" not in resp_search.text

    # Even if an injected model tries to add a dairy dish from R007, code safety blocks it
    dairy_dish = next(d for d in db_session.query(Dish).filter(Dish.restaurant_id == "R007").all() if "dairy" in (d.allergens or []))
    with pytest.raises(ServiceError) as exc:
        add_to_cart(db_session, user, dairy_dish.id, 1, as_of=OPEN_IST)
    assert exc.value.code == "ALLERGEN_CONFLICT"
