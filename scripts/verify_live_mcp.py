"""Verify a running Twiggy Genie deployment (local or live HTTPS URL) end to end over /mcp."""

import asyncio
import json
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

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


async def verify(base_url: str) -> None:
    base = base_url.rstrip("/")
    print(f"Checking health at {base}/health ...")
    async with httpx.AsyncClient(timeout=20.0) as http:
        h = await http.get(f"{base}/health")
        assert h.status_code == 200, f"Health check failed: {h.status_code} {h.text}"
        print("Health OK:", h.json())

        # Unauthenticated /mcp must return 401
        unauth = await http.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert unauth.status_code == 401, f"Expected 401 on unauth /mcp, got {unauth.status_code}"
        print("Unauth /mcp check OK (401).")

        # Mint eval token
        tok_resp = await http.post(
            f"{base}/api/eval/token",
            json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
        )
        assert tok_resp.status_code == 201, f"Eval token failed: {tok_resp.status_code} {tok_resp.text}"
        token = tok_resp.json()["token"]
        print(f"Eval token minted: {token[:14]}...")

    # Connect real MCP client over Streamable HTTP
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, timeout=20.0
    ) as mcp_http:
        async with streamable_http_client(f"{base}/mcp", http_client=mcp_http) as (read_s, write_s):
            async with ClientSession(read_s, write_s) as session:
                init_res = await session.initialize()
                print("MCP initialized:", init_res.server_info.name)

                tools = await session.list_tools()
                names = {t.name for t in tools.tools}
                assert names == EXPECTED_TOOLS, f"Unexpected tools: {names}"
                print("All 8 MCP tools verified:", sorted(names))

                search = await session.call_tool(
                    "search_restaurants",
                    {"veg_only": True, "open_only": True, "page_size": 3},
                )
                assert not search.is_error, search.content
                items = json.loads(search.content[0].text)["items"]
                if not items:
                    print("No restaurants currently open at this IST hour; tool schema & auth verified.")
                    return

                rid = items[0]["id"]
                menu = await session.call_tool("get_menu", {"restaurant_id": rid, "safe_only": True})
                did = json.loads(menu.content[0].text)["items"][0]["id"]

                await session.call_tool("add_to_cart", {"dish_id": did, "quantity": 1})
                prev = await session.call_tool("preview_order", {})
                assert not prev.is_error, prev.content
                cid = json.loads(prev.content[0].text)["confirmation_id"]

                placed = await session.call_tool("place_order", {"confirmation_id": cid})
                assert not placed.is_error, placed.content
                order_id = json.loads(placed.content[0].text)["id"]

                tracked = await session.call_tool("track_order", {"order_id": order_id})
                assert json.loads(tracked.content[0].text)["status"] == "PLACED"

                cancelled = await session.call_tool("cancel_order", {"order_id": order_id})
                assert json.loads(cancelled.content[0].text)["status"] == "CANCELLED"
                print(f"Live /mcp end-to-end order flow PASSED (order {order_id} placed & cancelled).")


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: python scripts/verify_live_mcp.py <BASE_URL>")
        sys.exit(2)
    asyncio.run(verify(sys.argv[1]))


if __name__ == "__main__":
    main()
