"""Official MCP Python SDK (Streamable HTTP) server mounted at /mcp."""

import contextvars
import json
from urllib.parse import urlparse

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy.orm import Session
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.config import get_settings
from backend.db import get_session_factory
from backend.models import User
from backend.schemas.commerce import (
    CartResponse,
    MenuResponse,
    OrderOut,
    PreviewOrderResponse,
    SearchRestaurantsResponse,
)
from backend.services import ServiceError, auth_service, commerce_service

_current_mcp_user_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_mcp_user_id", default=None
)

mcp = MCPServer(
    name="Twiggy Genie",
    instructions=(
        "Food ordering tools for Twiggy. All user identity, diet, allergens, and city "
        "come from the authenticated bearer token, never from tool arguments."
    ),
)


def _with_user_service(fn):
    """Open a scoped DB session for the authenticated MCP user and translate ServiceError."""
    user_id = _current_mcp_user_id.get()
    if not user_id:
        raise ToolError(json.dumps({"code": "UNAUTHENTICATED", "message": "Missing authenticated user context."}))
    SessionLocal = get_session_factory()
    with SessionLocal() as db:
        user = db.query(User).filter(User.id == user_id).first()
        if user is None:
            raise ToolError(json.dumps({"code": "UNAUTHENTICATED", "message": "Authenticated user not found."}))
        try:
            return fn(db, user)
        except ServiceError as exc:
            raise ToolError(json.dumps({"code": exc.code, "message": exc.message})) from exc


@mcp.tool(
    name="search_restaurants",
    description=(
        "Search restaurants in the user's city filtered by cuisine, veg_only, max_price, "
        "min_rating, spice range (min_spice/max_spice 0-5), max_eta (minutes), open_only, and pagination. "
        "Only restaurants with safe dishes matching the user's diet and allergens are returned."
    ),
)
def search_restaurants(
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    max_eta: int | None = None,
    open_only: bool = False,
    page: int = 1,
    page_size: int = 10,
) -> SearchRestaurantsResponse:
    return _with_user_service(
        lambda db, user: SearchRestaurantsResponse(
            **commerce_service.search_restaurants(
                db,
                user,
                query=query,
                cuisine=cuisine,
                veg_only=veg_only,
                max_price=max_price,
                min_rating=min_rating,
                min_spice=min_spice,
                max_spice=max_spice,
                max_eta=max_eta,
                open_only=open_only,
                page=page,
                page_size=page_size,
            )
        )
    )


@mcp.tool(
    name="get_menu",
    description=(
        "Get paginated dishes for a restaurant_id in the user's city. "
        "Supports query, safe_only (default true), max_price, min_spice, and max_spice filters."
    ),
)
def get_menu(
    restaurant_id: str,
    query: str | None = None,
    safe_only: bool = True,
    max_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    page: int = 1,
    page_size: int = 25,
) -> MenuResponse:
    return _with_user_service(
        lambda db, user: MenuResponse(
            **commerce_service.get_menu(
                db,
                user,
                restaurant_id,
                query=query,
                safe_only=safe_only,
                max_price=max_price,
                min_spice=min_spice,
                max_spice=max_spice,
                page=page,
                page_size=page_size,
            )
        )
    )


@mcp.tool(
    name="add_to_cart",
    description=(
        "Set a dish's quantity in the user's single-restaurant cart (quantity=0 removes the item). "
        "Set replace_cart=true only to discard items from another restaurant. "
        "Blocks any dish violating the user's diet or allergens."
    ),
)
def add_to_cart(dish_id: str, quantity: int, replace_cart: bool = False) -> CartResponse:
    return _with_user_service(
        lambda db, user: CartResponse(
            **commerce_service.add_to_cart(db, user, dish_id, quantity, replace_cart=replace_cart)
        )
    )


@mcp.tool(
    name="view_cart",
    description="View the authenticated user's current cart, subtotal, and any safety or closed-restaurant warnings.",
)
def view_cart() -> CartResponse:
    return _with_user_service(lambda db, user: CartResponse(**commerce_service.view_cart(db, user)))


@mcp.tool(
    name="preview_order",
    description=(
        "Validate the cart against diet, allergens, and IST opening hours; calculate fees, total, and ETA; "
        "and issue a single-use 5-minute confirmation_id required by place_order."
    ),
)
def preview_order() -> PreviewOrderResponse:
    return _with_user_service(lambda db, user: PreviewOrderResponse(**commerce_service.preview_order(db, user)))


@mcp.tool(
    name="place_order",
    description=(
        "Place an order using a valid, unexpired confirmation_id from preview_order. "
        "Orders above ₹2,000 require a second separate confirmation after the server challenge."
    ),
)
def place_order(confirmation_id: str, high_value_confirmed: bool = False) -> OrderOut:
    return _with_user_service(
        lambda db, user: OrderOut(
            **commerce_service.place_order(
                db, user, confirmation_id, high_value_confirmed=high_value_confirmed
            )
        )
    )


@mcp.tool(
    name="track_order",
    description="Track the live timestamp-derived status and milestones of an order owned by the user.",
)
def track_order(order_id: str) -> OrderOut:
    return _with_user_service(lambda db, user: OrderOut(**commerce_service.track_order(db, user, order_id)))


@mcp.tool(
    name="cancel_order",
    description="Cancel an order owned by the user. Allowed only while status is PLACED or ACCEPTED.",
)
def cancel_order(order_id: str) -> OrderOut:
    return _with_user_service(lambda db, user: OrderOut(**commerce_service.cancel_order(db, user, order_id)))


def _is_origin_allowed(origin: str, scope: Scope) -> bool:
    settings = get_settings()
    if origin in settings.mcp_origin_list():
        return True
    headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
    host = headers.get("host", "")
    parsed = urlparse(origin)
    return bool(host and parsed.netloc == host)


class ProtectedMCPApp:
    """ASGI wrapper enforcing Origin checks and Bearer token auth on /mcp."""

    def __init__(self, inner_app: ASGIApp) -> None:
        self.inner_app = inner_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.inner_app(scope, receive, send)
            return

        # Normalize /mcp/ -> /mcp so StreamableHTTP routes cleanly without 307 redirects
        if scope.get("path") == "/mcp/":
            scope = dict(scope, path="/mcp")

        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        origin = headers.get("origin")
        if origin and not _is_origin_allowed(origin, scope):
            resp = JSONResponse(
                {"detail": {"code": "ORIGIN_FORBIDDEN", "message": "Origin not allowed on /mcp."}},
                status_code=403,
            )
            await resp(scope, receive, send)
            return

        cors_headers = (
            {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, Mcp-Session-Id, Mcp-Protocol-Version",
                "Access-Control-Expose-Headers": "Mcp-Session-Id",
                "Vary": "Origin",
            }
            if origin
            else {}
        )

        if scope.get("method") == "OPTIONS":
            resp = Response(status_code=204, headers=cors_headers)
            await resp(scope, receive, send)
            return

        auth_header = headers.get("authorization", "")
        if not auth_header.lower().startswith("bearer "):
            resp = JSONResponse(
                {"detail": {"code": "UNAUTHENTICATED", "message": "Missing Bearer token for /mcp."}},
                status_code=401,
                headers=cors_headers,
            )
            await resp(scope, receive, send)
            return

        raw_token = auth_header[7:].strip()

        def _verify_token_sync() -> str:
            SessionLocal = get_session_factory()
            with SessionLocal() as db:
                user = auth_service.authenticate_bearer_token(db, raw_token)
                return user.id

        try:
            user_id = await anyio.to_thread.run_sync(_verify_token_sync)
        except ServiceError as exc:
            resp = JSONResponse(
                {"detail": {"code": exc.code, "message": exc.message}},
                status_code=exc.status_code,
                headers=cors_headers,
            )
            await resp(scope, receive, send)
            return

        async def send_with_cors(message):
            if message["type"] == "http.response.start" and cors_headers:
                hdrs = list(message.get("headers", []))
                for k, v in cors_headers.items():
                    hdrs.append((k.lower().encode("latin1"), v.encode("latin1")))
                message = {**message, "headers": hdrs}
            await send(message)

        token_ctx = _current_mcp_user_id.set(user_id)
        try:
            await self.inner_app(scope, receive, send_with_cors)
        finally:
            _current_mcp_user_id.reset(token_ctx)


def build_mcp_asgi_app() -> ProtectedMCPApp:
    """Create the stateless Streamable HTTP MCP ASGI app protected by Bearer + Origin checks."""
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return ProtectedMCPApp(inner)
