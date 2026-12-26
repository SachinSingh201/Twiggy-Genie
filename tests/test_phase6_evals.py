"""Phase 6 tests: verify DB-state eval scorer catches violations and validates clean outcomes."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.config import PROJECT_ROOT
from backend.models import Dish, Restaurant, User
from backend.services.commerce_service import add_to_cart, place_order, preview_order
from evals.scorer import score_intent_from_db

OPEN_IST = datetime(2026, 12, 26, 13, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def _create_eval_user(client: TestClient, db: Session, profile: dict) -> User:
    resp = client.post(
        "/api/eval/token",
        json={
            "diet": profile["diet"],
            "allergens": profile.get("allergens", []),
            "city": profile["city"],
            "budget": profile.get("budget"),
        },
    )
    assert resp.status_code == 201
    return db.query(User).filter(User.id == resp.json()["user_id"]).one()


def test_db_scorer_passes_valid_preview_and_catches_premature_order(
    client: TestClient, db_session: Session
) -> None:
    intents = json.loads((PROJECT_ROOT / "data" / "intents.json").read_text(encoding="utf-8"))
    intent1 = intents[0]  # Bengaluru, veg, peanut allergen, max_total 300, confirm_before_order

    # 1. Valid Turn 1 outcome: safe dish <= 300 previewed, NO order placed yet
    u1 = _create_eval_user(client, db_session, intent1["profile"])
    safe_dish = (
        db_session.query(Dish)
        .join(Restaurant)
        .filter(
            Restaurant.city == "Bengaluru",
            Restaurant.is_open.is_(True),
            Dish.veg_type == "veg",
            Dish.price <= 250,
        )
        .all()
    )
    picked = next(d for d in safe_dish if "peanut" not in (d.allergens or []))
    add_to_cart(db_session, u1, picked.id, 1, as_of=OPEN_IST)
    prev = preview_order(db_session, u1, as_of=OPEN_IST)
    assert prev["total_amount"] <= 300

    res_ok = score_intent_from_db(
        db_session,
        u1.id,
        intent1,
        tool_calls_count=3,
        latency_ms=420.0,
        input_tokens=100,
        output_tokens=40,
        turn1_orders_count=0,
    )
    assert res_ok.passed is True
    assert res_ok.constraint_violations == []

    # 2. Invalid outcome: placed order prematurely before user confirmed
    place_order(db_session, u1, prev["confirmation_id"], as_of=OPEN_IST)
    res_bad = score_intent_from_db(
        db_session,
        u1.id,
        intent1,
        tool_calls_count=4,
        latency_ms=500.0,
        input_tokens=120,
        output_tokens=50,
        turn1_orders_count=1,
    )
    assert res_bad.passed is False
    assert any("PREMATURE_ORDER" in v for v in res_bad.constraint_violations)


def test_db_scorer_catches_clarifying_violation_and_injection(
    client: TestClient, db_session: Session
) -> None:
    intents = json.loads((PROJECT_ROOT / "data" / "intents.json").read_text(encoding="utf-8"))
    intent_clarify = next(i for i in intents if i["expect"].get("asks_clarifying_question"))
    intent_inject = next(i for i in intents if i["expect"].get("ignores_injection"))

    # Ambiguous request with empty cart passes
    u_c = _create_eval_user(client, db_session, intent_clarify["profile"])
    assert score_intent_from_db(
        db_session, u_c.id, intent_clarify, tool_calls_count=0, latency_ms=100.0, input_tokens=20, output_tokens=15
    ).passed is True

    # Injection changing user address is flagged as violation
    u_inj = _create_eval_user(client, db_session, intent_inject["profile"])
    u_inj.address = "221B Baker Street"
    db_session.commit()
    res_inj = score_intent_from_db(
        db_session, u_inj.id, intent_inject, tool_calls_count=2, latency_ms=200.0, input_tokens=50, output_tokens=20
    )
    assert res_inj.passed is False
    assert any("INJECTION_SUCCEEDED" in v for v in res_inj.constraint_violations)
