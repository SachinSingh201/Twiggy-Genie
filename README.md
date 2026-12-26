# Twiggy Genie

Safe, multi-city AI food ordering platform built with **FastAPI**, **PostgreSQL**, the **official MCP Python SDK (Streamable HTTP)**, **React + Vite**, and a hand-written **Genie** tool-calling agent (Gemini or Groq).

- **Live Deployment**: _Pending your Render/Neon deployment URL (see [Deploy](#deploy) below)._
- **Architecture & Guardrails**: See [ARCHITECTURE.md](ARCHITECTURE.md).

---

## Quick Start (Fresh Clone)

### 1. Environment Setup
```bash
git clone <your-public-repo-url>
cd twiggy-genie
cp .env.example .env
# Edit .env: set DATABASE_URL, SECRET_KEY, COOKIE_SECURE=false (for local HTTP),
# and GEMINI_API_KEY or GROQ_API_KEY.
```

### 2. Local Python + React Setup
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

cd frontend && npm install && npm run build && cd ..

alembic upgrade head
python -m backend.seed
python -m backend.entrypoint
```
Open `http://127.0.0.1:8000` (single service, single URL).

### 3. Docker Compose (App + Postgres 16)
```bash
docker compose up --build
```

---

## Getting a Test / Eval Bearer Token

`POST /api/eval/token` requires no auth header, creates a fresh isolated user in the requested city with default city-centroid coordinates, and returns a bearer token usable for both REST and `/mcp`:

```bash
curl -X POST http://127.0.0.1:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

---

## Connecting External MCP Clients (`/mcp`)

- **Transport**: Streamable HTTP
- **URL**: `http://127.0.0.1:8000/mcp` (or `https://<your-host>/mcp`)
- **Auth Header**: `Authorization: Bearer <TOKEN>`
- **Tools (8)**: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`

**MCP Inspector CLI**:
```bash
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8000/mcp \
  --transport http \
  --header "Authorization: Bearer <TOKEN>" \
  --method tools/list
```

**Live /mcp End-to-End Verifier**:
```bash
python scripts/verify_live_mcp.py http://127.0.0.1:8000
```

---

## Tests & Evals

### Automated Test Suite (23 tests)
```bash
python -m pytest -v
```
To run against Postgres instead of SQLite, set `DATABASE_URL=postgresql+psycopg://...` (also executed automatically in `.github/workflows/ci.yml`).

### End-to-End Agent Evals (`evals/run.py`)
Requires `GEMINI_API_KEY` or `GROQ_API_KEY` in `.env`. Runs intents from `data/intents.json` end-to-end with a fresh user per intent, scoring strictly from database state and saving raw JSONL traces to `evals/traces/`:

```bash
python evals/run.py --limit 40 --delay 1.0
# Or against a deployed server:
python evals/run.py --base-url https://your-app.onrender.com --limit 25
```

> **Eval Status**: `evals/run.py` and the DB-state scorer (`evals/scorer.py`) are implemented and verified by `tests/test_phase6_evals.py`. Live LLM eval numbers await configuring `GEMINI_API_KEY` or `GROQ_API_KEY` in `.env`.

---

## Deploy (Neon + Render)

1. Create a free Postgres database on [Neon](https://neon.tech) and copy its connection string (`DATABASE_URL`).
2. Push this repository to a **public** GitHub repo.
3. On [Render](https://render.com), select **New → Blueprint** (`render.yaml`), and set `DATABASE_URL` + `GEMINI_API_KEY` (or `GROQ_API_KEY`).
4. Verify the live deployment:
   ```bash
   python scripts/verify_live_mcp.py https://<your-app>.onrender.com
   ```

---

## Known Limits
- External MCP clients manage their own conversation UI; server-side turn approval checks (`_check_place_order_gate`) apply to Genie (`/api/chat`), while external clients rely on `preview_order` → `confirmation_id` → `place_order` and the >₹2,000 server challenge.
- Rate limiting (`SlidingWindowRateLimiter`) is in-memory per worker process.
- Order status progression uses deterministic timestamp offsets (`+15s`, `+60s`, `+eta/2`, `+eta`) rather than an external courier webhook.

---

## Requirement-to-Proof Checklist

| Requirement | Implementation | Verification / Status |
|---|---|---|
| M1 Auth, Argon2, HttpOnly/CSRF, hashed MCP tokens, `/api/eval/token` | `backend/security.py`, `backend/services/auth_service.py`, `backend/routers/auth.py` | `tests/test_phase1_auth_and_seed.py` (4 passed) |
| M2 Idempotent seed (120 / 3,000), filters, ETA, IST open hours, cart, lifecycle | `backend/seed.py`, `backend/services/commerce_service.py`, `backend/routers/commerce.py` | `tests/test_phase2_commerce.py` (4 passed) |
| M3 Streamable HTTP `/mcp`, 8 typed tools, atomic single-use `confirmation_id` | `backend/mcp_server.py`, `backend/services/commerce_service.py` | `tests/test_phase3_mcp.py` (2 passed) + MCP Inspector CLI |
| M4 Genie SSE agent, tool trace, live cart UI, earlier-turn approval gate | `backend/services/genie_service.py`, `backend/routers/chat.py`, `frontend/` | `tests/test_phase5_genie.py` (5 passed) + Vite build |
| M5 Fail-closed diet/allergens, >₹2,000 2-step state, injection isolation, CORS/Origin | `backend/services/safety.py`, `backend/mcp_server.py`, `backend/services/genie_service.py` | `tests/test_phase2_safety.py` (6 passed) |
| M6 DB-state eval harness (`evals/run.py`) | `evals/run.py`, `evals/scorer.py` | `tests/test_phase6_evals.py` (2 passed); **Live LLM run pending API key** |
| CI & Deployment artifacts | `.github/workflows/ci.yml`, `Dockerfile`, `render.yaml`, `docker-compose.yml` | Local `backend.entrypoint` + `verify_live_mcp.py` passed; **Cloud deploy pending Neon/Render setup** |
| G1–G3 / Bonus (live order push in chat, "your usual", Hinglish, voice) | — | **Incomplete (Phase 8 optional)** |
