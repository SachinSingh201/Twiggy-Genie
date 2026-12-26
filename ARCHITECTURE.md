# Twiggy Genie — Architecture

## 1. System Overview

Twiggy Genie runs as a single deployable FastAPI service (`backend/main.py`) that serves:
- **React + Vite web app** (`frontend/dist` at `/`)
- **REST API** (`/api/auth/*`, `/api/profile`, `/api/tokens`, `/api/eval/token`, `/api/restaurants*`, `/api/cart*`, `/api/orders*`, `/api/chat*`)
- **Remote MCP Server** (Official `mcp` v2 Python SDK, Streamable HTTP at `/mcp`)
- **Genie AI Agent** (`backend/services/genie_service.py`), calling the exact same MCP tools as external clients.

```mermaid
flowchart LR
  Web["React + Vite UI (/)"] -->|HttpOnly Cookie + X-CSRF-Token| FastAPI["FastAPI App"]
  Ext["External MCP Client (Cursor / Claude / Inspector)"] -->|Bearer Token + Origin Check| MCP["ProtectedMCPApp (/mcp)"]
  FastAPI --> AuthSvc["auth_service.py"]
  FastAPI --> CommSvc["commerce_service.py"]
  FastAPI --> Genie["genie_service.py (Gemini / Groq loop)"]
  Genie -->|mcp.list_tools / mcp.call_tool| MCPServer["MCPServer (8 tools)"]
  MCP --> MCPServer
  MCPServer --> CommSvc
  CommSvc --> Safety["safety.py (Fail-Closed Diet, Allergens, IST Hours)"]
  AuthSvc --> DB[("Postgres (Neon) / SQLite")]
  CommSvc --> DB
```

---

## 2. Data Model (`backend/models.py`)

All monetary values (`price`, `subtotal`, `delivery_fee`, `taxes`, `total_amount`, `default_budget`) are stored as **integers** (Indian Rupees). All user-owned rows are scoped by `user_id` derived from the authenticated session or bearer token—never from tool arguments.

| Table | Purpose | Key Columns & Constraints |
|---|---|---|
| `users` | Account & safety profile | `id`, `email` (unique), `password_hash` (Argon2id), `city`, `lat`, `lng`, `diet`, `allergens` (JSON), `default_budget`, `is_eval` |
| `web_sessions` | Browser auth & CSRF | `user_id`, `token_hash` (SHA-256), `csrf_token`, `expires_at`, `revoked_at` |
| `api_tokens` | MCP Bearer tokens | `user_id`, `token_hash` (SHA-256), `expires_at`, `revoked_at`, `last_used_at` |
| `restaurants` | Seeded 120 venues | `id` (`R001`–`R120`), `city`, `cuisine`, `description` (untrusted), `lat`, `lng`, `open_hours`, `is_open`, `price_band` |
| `dishes` | Seeded 3,000 dishes | `id` (`D0001`–`D3000`), `restaurant_id`, `veg_type`, `jain_friendly`, `spice_level` (`0..5`), `allergens` (JSON), `price`, `prep_minutes` |
| `carts` & `cart_items` | Single-restaurant cart | `carts.user_id` (unique), `carts.restaurant_id`, `cart_items(cart_id, dish_id)` unique |
| `order_confirmations` | Single-use checkout lock | `id` (`confirmation_id`), `user_id`, `cart_hash`, `total_amount`, `requires_high_value_confirm`, `high_value_challenged_at`, `high_value_confirmed`, `expires_at`, `consumed_at` |
| `orders` | Immutable order snapshot & lifecycle | `user_id`, `confirmation_id` (unique), `items_snapshot`, `total_amount`, `placed_at`, `accepted_at`, `preparing_at`, `out_for_delivery_at`, `delivered_at`, `cancelled_at` |
| `chat_turns` | Genie history & turn gates | `user_id`, `session_id`, `turn_index`, `role`, `content`, `tool_calls_json`, `preview_confirmation_id` |

---

## 3. Dataset Assumptions & Formulae

- **ETA Formula**:
  `eta_minutes = prep_minutes + ceil(haversine_km(user_lat, user_lng, rest_lat, rest_lng) * 2.5) + 4`
  (24 km/h urban courier speed = 2.5 min/km, plus 4-minute pickup/handoff buffer).
- **Pricing Formula**:
  `delivery_fee = 0 if subtotal >= 299 else 15` (INR), `taxes = round(subtotal * 0.05)` (5% GST), `total_amount = subtotal + delivery_fee + taxes`.
- **Egg vs. `eggetarian` vs. Allergens**:
  The dataset has `veg_type = "egg"` (193 dishes) and 62 `nonveg` dishes carrying `"egg"` in `allergens`.
  - `veg`: requires `veg_type == "veg"` and `"egg" not in allergens`.
  - `eggetarian`: allows `veg_type in {"veg", "egg"}` (blocks `nonveg`), still blocking `"egg"` if `"egg"` is in the user's allergens.
  - `jain`: requires `veg_type == "veg"` and `jain_friendly is True` (fail-closed if missing).
- **Opening Hours in `Asia/Kolkata`**:
  Evaluated against `restaurant.is_open is True` AND `open_hours` in IST, supporting overnight windows like `18:00-02:00` (`t >= start or t < end`).
- **Eval User Default Coordinates**:
  `POST /api/eval/token` assigns each eval user the mean `(lat, lng)` centroid of that city's 20 seeded restaurants (`backend/constants.py`), normalizing aliases (`"Bangalore" -> "Bengaluru"`, `"Peanuts" -> "peanut"`).

---

## 4. Confirmation Flow & Concurrency Safety

1. `preview_order` re-runs all safety checks, IST open-hours checks, pricing, and budget warnings, then inserts an `OrderConfirmation` row bound to `(user_id, cart_hash, total_amount)` with a **5-minute TTL**.
2. `place_order` validates ownership, expiry, `consumed_at IS NULL`, current `cart_hash`, current safety rules (catching profile changes after preview!), and IST open hours.
3. For orders strictly above **₹2,000**, server state (`high_value_challenged_at`) enforces two separate steps: the first call records `high_value_challenged_at` and returns `HIGH_VALUE_CONFIRMATION_REQUIRED`, even if `high_value_confirmed=True` was passed prematurely. Only a subsequent call can complete the order.
4. Consumption happens **atomically** in the same DB transaction as `Order` creation:
   ```sql
   UPDATE order_confirmations
   SET consumed_at = :now, high_value_confirmed = true
   WHERE id = :cid AND user_id = :uid AND consumed_at IS NULL AND expires_at > :now
   ```
   Only one concurrent caller can observe `rowcount == 1`; any parallel retry rolls back with `CONFIRMATION_ALREADY_USED`.

---

## 5. Ask-Versus-Act Rules & Genie Guardrails

- **Ask vs. Act**: Genie's system prompt instructs it to ask **at most one** clarifying question only when a critical parameter is missing and would change the outcome (e.g., `"something nice"`, or `"make it two"` on an empty cart). Otherwise it searches, inspects safe menus, updates the cart, and previews—stating any assumptions.
- **Server-Enforced Preview-Then-Approve (`_check_place_order_gate`)**:
  - Genie is blocked in Python from calling `place_order` in the same turn as `preview_order` (`CONFIRMATION_TURN_REQUIRED`).
  - An earlier `ChatTurn` must have recorded `preview_confirmation_id`, the cart hash must still match, and the user's new message must pass `is_unconditional_approval` (rejecting `"Yes but change..."`, `"swap..."`, `"cancel"`, etc.) unless the explicit **Confirm** button was clicked.
- **Untrusted Data Isolation**:
  - `restaurant.description` (where prompt injections live) is omitted from `search_restaurants` and `get_menu` outputs and never placed in Genie's system prompt.
  - All safety checks live in `backend/services/safety.py` and `commerce_service.py`, holding even if an LLM obeys an injection.

---

## 6. Known Trade-Offs & Honest Limits

1. **External MCP Clients Control Their Own Chat Loop**:
   When an external assistant (Claude Desktop, Cursor, MCP Inspector) connects to `/mcp`, the server enforces `preview_order` → `confirmation_id` → `place_order` (and two-step server state above ₹2,000), **but** the server cannot cryptographically prove a human typed `"yes"` inside a third-party client's chat UI—and an external MCP client can make the second ₹2,000+ `place_order` call immediately without asking the user. Human turn-by-turn approval guarantees hold only inside Genie's own `/api/chat` loop.
2. **In-Memory Rate Limiter**:
   `SlidingWindowRateLimiter` (`backend/security.py`) is process-local. Multi-replica deployments would need Redis-backed rate limiting.
3. **Order Lifecycle Simulation**:
   Statuses (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`) are derived deterministically from persisted timestamps (`placed_at`, `+15s`, `+60s`, `+eta/2`, `+eta`), surviving restarts cleanly without background job queues, though real kitchen webhooks would replace fixed offsets in production.
4. **In-App vs. External HTTP MCP Calls**:
   Genie invokes the exact same `MCPServer` (`mcp.list_tools()` / `mcp.call_tool()`) in-process via `ContextVar` rather than looping back over HTTP to `/mcp`, avoiding single-worker Uvicorn self-deadlocks while sharing 100% of MCP schemas and validation.
