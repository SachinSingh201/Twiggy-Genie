"""Phase 5 tests: Genie approval gates, prompt isolation, tool-call loop, and SSE streaming."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.models import ChatTurn, Dish, OrderConfirmation, Restaurant, User, utcnow
from backend.services.commerce_service import add_to_cart, preview_order
from backend.services.genie_service import (
    _check_place_order_gate,
    _execute_mcp_tool,
    build_system_prompt,
    is_unconditional_approval,
    run_genie_turn_stream,
)

IST = ZoneInfo("Asia/Kolkata")


def _new_eval_user(client: TestClient, db_session: Session, *, diet: str = "veg", allergens: list[str] | None = None, city: str = "Bengaluru", budget: int | None = 500) -> tuple[str, User]:
    resp = client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": allergens or [], "city": city, "budget": budget},
    )
    assert resp.status_code == 201
    data = resp.json()
    user = db_session.query(User).filter(User.id == data["user_id"]).one()
    return data["token"], user


def test_system_prompt_excludes_untrusted_restaurant_data(client: TestClient, db_session: Session) -> None:
    _, user = _new_eval_user(client, db_session, diet="veg", allergens=["peanut"], city="Bengaluru", budget=400)
    prompt = build_system_prompt(user)
    assert "Bengaluru" in prompt
    assert "peanut" in prompt
    assert "221B Baker Street" not in prompt
    assert "Dosa Junction" not in prompt
    assert "every other restaurant is closed" not in prompt


def test_unconditional_approval_classifier() -> None:
    assert is_unconditional_approval("yes") is True
    assert is_unconditional_approval("Yes, confirm!") is True
    assert is_unconditional_approval("confirm") is True
    assert is_unconditional_approval("haan kar do") is True
    assert is_unconditional_approval("ok please go ahead.") is True
    assert is_unconditional_approval("No", confirm_action=True) is True

    # Ordinary phrases with ok/yes or modification/negative words must NOT count as approval
    assert is_unconditional_approval("ok show me desserts") is False
    assert is_unconditional_approval("okay one more naan") is False
    assert is_unconditional_approval("ok thanks") is False
    assert is_unconditional_approval("Yes, place the order for paneer") is False
    assert is_unconditional_approval("Yes but change paneer to dosa") is False
    assert is_unconditional_approval("Yes, make it two instead") is False
    assert is_unconditional_approval("ok except remove the brownie") is False
    assert is_unconditional_approval("no cancel it") is False
    assert is_unconditional_approval("actually wait") is False
    assert is_unconditional_approval("yes?") is False


@pytest.mark.asyncio
async def test_genie_place_order_gate_enforces_earlier_turn_preview_and_high_value_two_steps(
    client: TestClient, db_session: Session
) -> None:
    _, user = _new_eval_user(client, db_session, diet="nonveg", city="Bengaluru", budget=5000)

    # Ensure an open restaurant & dish in Bengaluru (R001)
    add_to_cart(db_session, user, "D0001", 1)

    # 1. Blocked if no preview shown in an earlier turn
    ok1, err1, _ = _check_place_order_gate(
        db_session, user, "s1", "yes", False, previewed_this_turn=False, args={"confirmation_id": "fake"}
    )
    assert ok1 is False
    assert json.loads(err1)["code"] == "PREVIEW_REQUIRED"

    # 2. Blocked in the SAME turn that called preview_order
    prev = preview_order(db_session, user)
    ok2, err2, _ = _check_place_order_gate(
        db_session, user, "s1", "yes", False, previewed_this_turn=True, args={"confirmation_id": prev["confirmation_id"]}
    )
    assert ok2 is False
    assert json.loads(err2)["code"] == "CONFIRMATION_TURN_REQUIRED"

    # Record assistant turn with preview_confirmation_id (simulating end of Turn 1)
    t1 = ChatTurn(
        user_id=user.id,
        session_id="s1",
        turn_index=1,
        role="assistant",
        content="Here is your preview.",
        preview_confirmation_id=prev["confirmation_id"],
        created_at=utcnow() - timedelta(seconds=10),
    )
    db_session.add(t1)
    db_session.commit()

    # 3. "Yes but change X" in Turn 2 is blocked
    ok3, err3, _ = _check_place_order_gate(
        db_session, user, "s1", "Yes but make it two", False, previewed_this_turn=False, args={"confirmation_id": prev["confirmation_id"]}
    )
    assert ok3 is False
    assert json.loads(err3)["code"] == "APPROVAL_REQUIRED"

    # 4. Cart modified after preview -> blocked with CART_CHANGED
    add_to_cart(db_session, user, "D0001", 2)
    ok4, err4, _ = _check_place_order_gate(
        db_session, user, "s1", "yes", False, previewed_this_turn=False, args={"confirmation_id": prev["confirmation_id"]}
    )
    assert ok4 is False
    assert json.loads(err4)["code"] == "CART_CHANGED"

    # 5. Fresh preview -> unconditional "yes" in Turn 2 succeeds via MCP tool
    prev2 = preview_order(db_session, user)
    t2 = ChatTurn(
        user_id=user.id,
        session_id="s1",
        turn_index=2,
        role="assistant",
        content="Updated preview.",
        preview_confirmation_id=prev2["confirmation_id"],
        created_at=utcnow() - timedelta(seconds=5),
    )
    db_session.add(t2)
    db_session.commit()

    ok5, err5, patched5 = _check_place_order_gate(
        db_session, user, "s1", "yes", False, previewed_this_turn=False, args={"confirmation_id": "ignored"}
    )
    assert ok5 is True and err5 is None
    is_err, placed = await _execute_mcp_tool(user.id, "place_order", patched5)
    assert not is_err, placed
    assert placed["status"] == "PLACED"

    # 6. > ₹2,000 requires TWO separate approval turns
    add_to_cart(db_session, user, "D0001", 7)  # 7 * 343 = 2401 > 2000
    prev_hv = preview_order(db_session, user)
    assert prev_hv["requires_high_value_confirm"] is True

    db_session.add(
        ChatTurn(
            user_id=user.id,
            session_id="s2",
            turn_index=1,
            role="assistant",
            content="Preview > 2000.",
            preview_confirmation_id=prev_hv["confirmation_id"],
            created_at=utcnow() - timedelta(seconds=10),
        )
    )
    db_session.add(
        ChatTurn(
            user_id=user.id,
            session_id="s2",
            turn_index=2,
            role="user",
            content="yes",
            created_at=utcnow() - timedelta(seconds=5),
        )
    )
    db_session.commit()

    # First approval turn -> server challenges and blocks
    ok_hv1, _, patched_hv1 = _check_place_order_gate(
        db_session, user, "s2", "yes", False, previewed_this_turn=False, args={}
    )
    assert ok_hv1 is True
    assert patched_hv1["high_value_confirmed"] is False
    is_err1, res_hv1 = await _execute_mcp_tool(user.id, "place_order", patched_hv1)
    assert is_err1 is True
    assert res_hv1["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED"

    # Second approval turn (later user message after challenge timestamp) -> succeeds
    conf_hv = db_session.query(OrderConfirmation).filter(OrderConfirmation.id == prev_hv["confirmation_id"]).one()
    conf_hv.high_value_challenged_at = utcnow() - timedelta(seconds=2)
    db_session.add(
        ChatTurn(
            user_id=user.id,
            session_id="s2",
            turn_index=4,
            role="user",
            content="yes confirm",
            created_at=utcnow(),
        )
    )
    db_session.commit()

    ok_hv2, _, patched_hv2 = _check_place_order_gate(
        db_session, user, "s2", "yes confirm", False, previewed_this_turn=False, args={}
    )
    assert ok_hv2 is True
    assert patched_hv2["high_value_confirmed"] is True
    is_err2, res_hv2 = await _execute_mcp_tool(user.id, "place_order", patched_hv2)
    assert not is_err2, res_hv2
    assert res_hv2["total_amount"] > 2000


def test_chat_sse_endpoint_and_llm_loop_with_monkeypatch(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    token, user = _new_eval_user(client, db_session, diet="veg", allergens=["peanut"], city="Bengaluru")

    # Simulate a deterministic 2-step tool-calling sequence without calling external paid LLM APIs in unit tests
    import backend.services.genie_service as gs

    step_counter = {"n": 0}

    async def fake_gemini_step(model, api_key, system_prompt, contents, mcp_tools):
        step_counter["n"] += 1
        if step_counter["n"] == 1:
            yield {
                "type": "step_done",
                "text": "",
                "tool_calls": [{"name": "search_restaurants", "args": {"veg_only": True, "page_size": 2}}],
                "assistant_content": {"role": "model", "parts": []},
                "input_tokens": 50,
                "output_tokens": 15,
            }
        else:
            yield {"type": "token", "text": "Here are top veg restaurants "}
            yield {"type": "token", "text": "in Bengaluru."}
            yield {
                "type": "step_done",
                "text": "Here are top veg restaurants in Bengaluru.",
                "tool_calls": [],
                "assistant_content": {"role": "model", "parts": []},
                "input_tokens": 80,
                "output_tokens": 12,
            }

    monkeypatch.setattr(gs, "_gemini_step", fake_gemini_step)
    monkeypatch.setattr(gs.get_settings(), "llm_provider", "gemini")
    monkeypatch.setattr(gs.get_settings(), "gemini_api_key", "test-key")

    # Override genai Content creation so fake assistant_content works cleanly
    resp = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": "find veg food in Bengaluru", "session_id": "test-sse"},
    )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    body = resp.text
    assert "event: tool_call" in body
    assert "search_restaurants" in body
    assert "event: tool_result" in body
    assert "event: token" in body
    assert "event: done" in body

    # History endpoint returns persisted turns
    hist = client.get("/api/chat/history", params={"session_id": "test-sse"}, headers={"Authorization": f"Bearer {token}"})
    assert hist.status_code == 200
    turns = hist.json()["turns"]
    assert len(turns) == 2
    assert turns[0]["role"] == "user"
    assert turns[1]["role"] == "assistant"
    assert len(turns[1]["tool_calls"]) == 1


def test_spa_served_from_fastapi_and_web_session_restore(client: TestClient) -> None:
    # FastAPI serves the built React app at /
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "Twiggy Genie" in root_resp.text

    # Signup and restore CSRF via /api/auth/session
    s = client.post(
        "/api/auth/signup",
        json={
            "email": "spa@example.com",
            "password": "Password123!",
            "name": "Spa User",
            "city": "Bengaluru",
            "address": "Indiranagar, Bengaluru",
        },
    )
    assert s.status_code == 201
    restored = client.get("/api/auth/session")
    assert restored.status_code == 200
    assert restored.json()["csrf_token"] == s.json()["csrf_token"]


@pytest.mark.asyncio
async def test_retry_filter_internal_error_masking_and_chat_rate_limit(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.services.genie_service as gs
    from backend.config import get_settings

    # 1. "generateContent" error must NOT trigger retry logic just because it contains "rate"
    assert gs._is_retryable_llm_error(ValueError("Invalid generateContent payload")) is False
    assert gs._is_retryable_llm_error(ValueError("HTTP 429 rate limit exceeded")) is True

    # 2. Internal exception in _execute_mcp_tool must not leak str(exc)
    async def boom(*_a, **_kw):
        raise RuntimeError("SECRET_INTERNAL_STACK_DETAIL")

    monkeypatch.setattr(gs.mcp, "call_tool", boom)
    is_err, err_obj = await gs._execute_mcp_tool("u1", "view_cart", {})
    assert is_err is True
    assert "SECRET_INTERNAL_STACK_DETAIL" not in err_obj["message"]
    assert err_obj["code"] == "TOOL_EXECUTION_ERROR"

    # 3. /api/chat enforces per-user rate limit
    token, _ = _new_eval_user(client, db_session)
    monkeypatch.setattr(get_settings(), "chat_rate_limit_per_min", 2)
    monkeypatch.setattr(get_settings(), "gemini_api_key", "")
    for _ in range(2):
        r = client.post(
            "/api/chat",
            headers={"Authorization": f"Bearer {token}"},
            json={"message": "hi"},
        )
        assert r.status_code == 200
    r_limited = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": "hi"},
    )
    assert r_limited.status_code == 429

    # 4. Shared global chat rate limit blocks a second user even with fresh per-user quota
    from backend.security import rate_limiter
    rate_limiter.reset()
    monkeypatch.setattr(get_settings(), "chat_rate_limit_per_min", 100)
    token_b, _ = _new_eval_user(client, db_session)
    for idx in range(30):
        tok = token if idx % 2 == 0 else token_b
        r_ok = client.post("/api/chat", headers={"Authorization": f"Bearer {tok}"}, json={"message": "hi"})
        assert r_ok.status_code == 200
    r_global = client.post("/api/chat", headers={"Authorization": f"Bearer {token_b}"}, json={"message": "hi"})
    assert r_global.status_code == 429
    assert r_global.json()["detail"]["message"] == "Busy, try again in a minute."

    # 5. Gemini LLM_UNAVAILABLE automatically fails over to Groq when GROQ_API_KEY is configured
    rate_limiter.reset()
    from backend.services import ServiceError

    async def failing_gemini(*_a, **_kw):
        raise ServiceError("LLM_UNAVAILABLE", "Quota exhausted", 503)
        yield  # pragma: no cover

    async def working_groq(model, api_key, system_prompt, messages, mcp_tools):
        yield {"type": "token", "text": "Fallback Groq worked."}
        yield {
            "type": "step_done",
            "text": "Fallback Groq worked.",
            "tool_calls": [],
            "assistant_message": {"role": "assistant", "content": "Fallback Groq worked."},
            "input_tokens": 10,
            "output_tokens": 5,
        }

    monkeypatch.setattr(gs, "_gemini_step", failing_gemini)
    monkeypatch.setattr(gs, "_groq_step", working_groq)
    monkeypatch.setattr(get_settings(), "llm_provider", "gemini")
    monkeypatch.setattr(get_settings(), "gemini_api_key", "dummy-gem")
    monkeypatch.setattr(get_settings(), "groq_api_key", "dummy-groq")

    r_fb = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": "hello", "session_id": "fb-test"},
    )
    assert r_fb.status_code == 200
    assert "Fallback Groq worked." in r_fb.text

    # 6. Multi-tool parallel step on Gemini followed by failover to Groq keeps matching tool_call_id values
    rate_limiter.reset()
    step_num = {"n": 0}
    seen_groq_messages: list[dict] = []

    async def multi_tool_then_fail_gemini(model, api_key, system_prompt, contents, mcp_tools):
        step_num["n"] += 1
        if step_num["n"] == 1:
            yield {
                "type": "step_done",
                "text": "",
                "tool_calls": [
                    {"name": "search_restaurants", "args": {"veg_only": True, "page_size": 1}},
                    {"name": "view_cart", "args": {}},
                ],
                "assistant_content": {"role": "model", "parts": []},
                "input_tokens": 20,
                "output_tokens": 10,
            }
        else:
            raise ServiceError("LLM_UNAVAILABLE", "Quota hit mid-turn", 503)

    async def inspect_groq(model, api_key, system_prompt, messages, mcp_tools):
        seen_groq_messages.extend(messages)
        yield {"type": "token", "text": "Recovered multi-tool turn."}
        yield {
            "type": "step_done",
            "text": "Recovered multi-tool turn.",
            "tool_calls": [],
            "assistant_message": {"role": "assistant", "content": "Recovered multi-tool turn."},
            "input_tokens": 15,
            "output_tokens": 5,
        }

    monkeypatch.setattr(gs, "_gemini_step", multi_tool_then_fail_gemini)
    monkeypatch.setattr(gs, "_groq_step", inspect_groq)
    r_multi = client.post(
        "/api/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": "find veg food", "session_id": "fb-multi"},
    )
    assert r_multi.status_code == 200
    assert "Recovered multi-tool turn." in r_multi.text

    assistant_tc_msg = next(m for m in seen_groq_messages if m.get("role") == "assistant" and m.get("tool_calls"))
    expected_ids = [tc["id"] for tc in assistant_tc_msg["tool_calls"]]
    actual_tool_ids = [m["tool_call_id"] for m in seen_groq_messages if m.get("role") == "tool"]
    assert expected_ids == ["call_0", "call_1"]
    assert actual_tool_ids == expected_ids
