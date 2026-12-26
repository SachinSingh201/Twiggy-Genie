"""Phase 3 tests: real MCP client over Streamable HTTP, auth, origin checks, and confirmation flow."""

import json
import socket
import threading
import time
from collections.abc import Generator

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from backend.main import create_app
from backend.security import rate_limiter

EXPECTED_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}


def _parse_mcp_error(res) -> dict:
    assert res.is_error
    raw = res.content[0].text
    idx = raw.find("{")
    assert idx != -1, f"Expected JSON error payload, got: {raw!r}"
    return json.loads(raw[idx:])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def live_mcp_url() -> Generator[str, None, None]:
    """Spin up the real FastAPI + MCP ASGI server on a local port for HTTP MCP client tests."""
    rate_limiter.reset()
    port = _free_port()
    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            r = httpx.get(f"{base_url}/health", timeout=0.5)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        raise RuntimeError("Live MCP test server failed to start")

    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_mcp_auth_and_origin_enforcement(live_mcp_url: str) -> None:
    # Unauthenticated request to /mcp fails with 401
    r_no_auth = httpx.post(f"{live_mcp_url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r_no_auth.status_code == 401

    # Invalid bearer token fails with 401
    r_bad_auth = httpx.post(
        f"{live_mcp_url}/mcp",
        headers={"Authorization": "Bearer twg_invalid_token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert r_bad_auth.status_code == 401

    # Mint valid eval token
    tok_resp = httpx.post(
        f"{live_mcp_url}/api/eval/token",
        json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
    )
    assert tok_resp.status_code == 201
    token = tok_resp.json()["token"]

    # Disallowed Origin is blocked with 403
    r_bad_origin = httpx.post(
        f"{live_mcp_url}/mcp",
        headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example.com"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert r_bad_origin.status_code == 403
    assert r_bad_origin.json()["detail"]["code"] == "ORIGIN_FORBIDDEN"


@pytest.mark.asyncio
async def test_real_mcp_client_end_to_end_over_http(live_mcp_url: str) -> None:
    # 1. Mint eval user A (veg, peanut allergen, Bengaluru) and user B (nonveg, Mumbai)
    async with httpx.AsyncClient() as http:
        tok_a = (
            await http.post(
                f"{live_mcp_url}/api/eval/token",
                json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
            )
        ).json()["token"]
        tok_b = (
            await http.post(
                f"{live_mcp_url}/api/eval/token",
                json={"diet": "nonveg", "allergens": [], "city": "Mumbai", "budget": 500},
            )
        ).json()["token"]

    # 2. Connect real MCP ClientSession over Streamable HTTP as User A
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {tok_a}"}) as mcp_http_a:
        async with streamable_http_client(f"{live_mcp_url}/mcp", http_client=mcp_http_a) as (read_s, write_s):
            async with ClientSession(read_s, write_s) as session:
                init_res = await session.initialize()
                assert init_res.server_info.name == "Twiggy Genie"

                tools_res = await session.list_tools()
                tool_names = {t.name for t in tools_res.tools}
                assert tool_names == EXPECTED_TOOLS
                for tool in tools_res.tools:
                    assert "user_id" not in tool.input_schema.get("properties", {})
                    assert tool.output_schema is not None

                # Search open restaurants in Bengaluru
                search_res = await session.call_tool(
                    "search_restaurants",
                    {"cuisine": "South Indian", "veg_only": True, "open_only": True, "page_size": 5},
                )
                assert not search_res.is_error
                search_data = json.loads(search_res.content[0].text)
                assert len(search_data["items"]) >= 1
                rest_id = search_data["items"][0]["id"]

                # Get menu and verify safe dish selection
                menu_res = await session.call_tool("get_menu", {"restaurant_id": rest_id, "safe_only": True})
                assert not menu_res.is_error
                menu_data = json.loads(menu_res.content[0].text)
                dish_id = menu_data["items"][0]["id"]

                # Check an unsafe dish (nonveg or peanut) is blocked cleanly via ToolError
                full_menu_res = await session.call_tool("get_menu", {"restaurant_id": rest_id, "safe_only": False})
                full_menu = json.loads(full_menu_res.content[0].text)
                unsafe = [d for d in full_menu["items"] if not d["is_safe"]]
                if unsafe:
                    err_res = await session.call_tool("add_to_cart", {"dish_id": unsafe[0]["id"], "quantity": 1})
                    err_payload = _parse_mcp_error(err_res)
                    assert err_payload["code"] in ("DIET_VIOLATION", "ALLERGEN_CONFLICT")

                # Add safe dish, view cart, update to 2, preview order
                add_res = await session.call_tool("add_to_cart", {"dish_id": dish_id, "quantity": 1})
                assert not add_res.is_error
                upd_res = await session.call_tool("add_to_cart", {"dish_id": dish_id, "quantity": 2})
                assert json.loads(upd_res.content[0].text)["items"][0]["quantity"] == 2

                cart_res = await session.call_tool("view_cart", {})
                assert json.loads(cart_res.content[0].text)["item_count"] == 2

                prev_res = await session.call_tool("preview_order", {})
                assert not prev_res.is_error
                prev_data = json.loads(prev_res.content[0].text)
                confirmation_id = prev_data["confirmation_id"]

                # User B cannot place User A's confirmation_id over MCP
                async with httpx.AsyncClient(headers={"Authorization": f"Bearer {tok_b}"}) as mcp_http_b:
                    async with streamable_http_client(f"{live_mcp_url}/mcp", http_client=mcp_http_b) as (rb, wb):
                        async with ClientSession(rb, wb) as session_b:
                            await session_b.initialize()
                            hijack_res = await session_b.call_tool(
                                "place_order", {"confirmation_id": confirmation_id}
                            )
                            assert _parse_mcp_error(hijack_res)["code"] == "CONFIRMATION_NOT_FOUND"

                # User A places the order
                place_res = await session.call_tool("place_order", {"confirmation_id": confirmation_id})
                assert not place_res.is_error
                order_data = json.loads(place_res.content[0].text)
                order_id = order_data["id"]
                assert order_data["status"] == "PLACED"

                # Reusing confirmation_id fails
                reuse_res = await session.call_tool("place_order", {"confirmation_id": confirmation_id})
                assert _parse_mcp_error(reuse_res)["code"] == "CONFIRMATION_ALREADY_USED"

                # Track and cancel order
                track_res = await session.call_tool("track_order", {"order_id": order_id})
                assert not track_res.is_error
                assert json.loads(track_res.content[0].text)["status"] == "PLACED"

                cancel_res = await session.call_tool("cancel_order", {"order_id": order_id})
                assert not cancel_res.is_error
                assert json.loads(cancel_res.content[0].text)["status"] == "CANCELLED"
