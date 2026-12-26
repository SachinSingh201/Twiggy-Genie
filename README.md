# Twiggy Genie

Safe, multi-city AI food ordering platform built with **FastAPI**, **PostgreSQL**, the **official MCP Python SDK (Streamable HTTP)**, **React + Vite**, and a hand-written **Genie** tool-calling agent (Gemini or Groq).

- **Live App**: https://twiggy-genie-k4h4.onrender.com
- **Live MCP Endpoint**: `https://twiggy-genie-k4h4.onrender.com/mcp`
- **Architecture & Guardrails**: See [ARCHITECTURE.md](ARCHITECTURE.md).

---

## Quick Start (Fresh Clone)

### 1. Environment Setup
```bash
git clone https://github.com/SachinSingh201/Twiggy-Genie.git
cd Twiggy-Genie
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

## Test Login & Eval Token

### Web UI Test Login (Seeded Automatically)
Use the **"Fill Demo Account"** button on the login page, or log in manually:
- **Email**: `demo@twiggy.local`
- **Password**: `DemoPass!2026`
- **Profile**: Bengaluru · `veg` · Allergens: `["peanut"]` · Budget: `₹500`

### Programmatic Eval / MCP Token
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

### Automated Test Suite (29 tests)
```bash
python -m pytest -v
```
To run against Postgres instead of SQLite, set `DATABASE_URL=postgresql+psycopg://...` (also executed automatically in `.github/workflows/ci.yml`).

### End-to-End Agent Evals (`evals/run.py`)
Requires `GEMINI_API_KEY` or `GROQ_API_KEY` in `.env`. Runs intents from `data/intents.json` end-to-end with a fresh user per intent, scoring strictly from database state and saving raw JSONL traces to `evals/traces/`:

```bash
python evals/run.py --limit 40 --delay 1.0
# Or against a deployed server:
python evals/run.py --base-url https://twiggy-genie-k4h4.onrender.com --limit 25
```

> **Live Eval Results (scored strictly from DB state)**:
>
> *Note on multi-model eval runs*: In the 40-intent post-hardening run (`eval_20261226T132303Z.jsonl`), `gemini-3.5-flash-lite` hit its free-tier daily quota (`RESOURCE_EXHAUSTED`), so Genie automatically failed over to **Groq** (`openai/gpt-oss-120b`: 17 intents, `qwen/qwen3.8-27b`: 12 intents, `openai/gpt-oss-20b`: 4 intents; 7 intents exhausted all providers/errors).
>
> | Run | Intents | Passed | Constraint Violations | Avg Tool Calls | Avg Latency | Cost (USD) | Notes |
> |---|---:|---:|---:|---:|---:|---:|---|
> | **Baseline (Before)** (`eval_20261226T104631Z`) | 40 | 0 (0.0%) | 0 | 0.00 | 2,728.8 ms | \$0.0000 | Every multi-turn tool call failed on Step 2 (`ClientError`: Gemini Developer API requires `role="user"` for `function_response`, not `role="tool"`). |
> | **Intermediate** (`eval_20261226T105157Z`, `--delay 1.5`) | 40 | 15 (37.5%) | **1** | 1.85 | 5,244.6 ms | \$0.0174 | Fixed `role="user"`. Revealed 2 real issues: Intent #1 picked a ₹272 dish whose preview total with ₹15 fee + ₹14 GST was **₹301 > ₹300** (`MAX_TOTAL_EXCEEDED`), and 24 intents hit free-tier 15 RPM rate limits. |
> | **After Fixes (Pre-hardening)** (`eval_20261226T111139Z`, `--delay 7.5`) | 25 | 20 (80.0%) | 0 | 3.04 | 12,603.3 ms | \$0.0248 | Added fee+GST cap awareness, Ask-vs-Act clarification prompt, and token-based search matching (`Intent #1` and `Intent #4` fixed). |
> | **Post-Hardening 25-Intent** ([`eval_20261226T122526Z.jsonl`](evals/traces/eval_20261226T122526Z.jsonl), `--delay 7.5`) | 25 | **16 (64.0%)** | **0** | 2.92 | **9,516.6 ms** | \$0.0204 | `gemini-3.5-flash-lite`. Avg latency dropped 24% (12.6s → 9.5s); 7 hit Gemini 15 RPM / quota, 2 were catalog gaps (`#5` Pune, `#15` Delhi). |
> | **Latest 40-Intent + Failover** ([`eval_20261226T132303Z.jsonl`](evals/traces/eval_20261226T132303Z.jsonl), `--delay 7.5`) | 40 | **31 (77.5%)** | **0** | 2.65 | 26,877.0 ms | \$0.0272 | Re-run after fixing parallel Gemini→Groq `tool_call_id` indexing + multi-model Groq failover (`openai/gpt-oss-120b` ×17, `qwen/qwen3.8-27b` ×12, `openai/gpt-oss-20b` ×4). **0 constraint violations** across all 40 intents. Of 9 failures: 6 (`#2,#5,#7,#28,#35,#36`) exhausted all free-tier rate limits, 1 (`#33`) hit a Groq `APIError`, 1 (`#29` on `gpt-oss-20b`) hit per-turn tool-call cap, and 1 (`#15` Delhi chicken biryani) was a catalog gap. |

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
- External MCP clients manage their own conversation UI: server-side human-turn approval checks (`_check_place_order_gate`) apply to Genie (`/api/chat`), while external clients rely on `preview_order` → `confirmation_id` → `place_order` and the >₹2,000 server challenge. **An external MCP client can make the second ₹2,000+ `place_order` call immediately without asking the user**, because the server cannot observe or enforce human chat turns inside third-party clients.
- Rate limiting (`SlidingWindowRateLimiter`) is in-memory per worker process.
- Order status progression uses deterministic timestamp offsets (`+15s`, `+60s`, `+eta/2`, `+eta`) rather than an external courier webhook.

---

## Requirement-to-Proof Checklist (29 Tests)

| Requirement | Implementation | Verification / Status |
|---|---|---|
| M1 Auth, Argon2, HttpOnly/CSRF, hashed MCP tokens, `/api/eval/token` | `backend/security.py`, `backend/services/auth_service.py`, `backend/routers/auth.py` | `tests/test_phase1_auth_and_seed.py` (5 passed) |
| M2 Idempotent seed (120 / 3,000), filters, ETA, IST open hours, cart, lifecycle | `backend/seed.py`, `backend/services/commerce_service.py`, `backend/routers/commerce.py` | `tests/test_phase2_commerce.py` (4 passed) |
| M3 Streamable HTTP `/mcp`, 8 typed tools, atomic single-use `confirmation_id` | `backend/mcp_server.py`, `backend/services/commerce_service.py` | `tests/test_phase3_mcp.py` (2 passed) + MCP Inspector CLI |
| M4 Genie SSE agent, tool trace, live cart UI, earlier-turn approval gate | `backend/services/genie_service.py`, `backend/routers/chat.py`, `frontend/` | `tests/test_phase5_genie.py` (6 passed) + Vite build |
| M5 Fail-closed diet/allergens, >₹2,000 2-step state, injection isolation, CORS/Origin | `backend/services/safety.py`, `backend/mcp_server.py`, `backend/services/genie_service.py` | `tests/test_phase2_safety.py` (6 passed) |
| M6 DB-state eval harness (`evals/run.py`) | `evals/run.py`, `evals/scorer.py` | `tests/test_phase6_evals.py` (2 passed) + committed trace [`eval_20261226T132303Z.jsonl`](evals/traces/eval_20261226T132303Z.jsonl) (**31/40 passed, 0 constraint violations** via multi-model Groq failover) |
| G1 Streaming SSE chat & tool trace | `backend/routers/chat.py`, `frontend/src/App.jsx` | Verified in `tests/test_phase5_genie.py` & Vite build |
| G2 "Your usual" preference memory | `backend/services/commerce_service.py`, `backend/services/genie_service.py` | `tests/test_phase8_bonus.py` (4 passed total in file) |
| G3 Live order tracking SSE stream | `backend/routers/commerce.py` (`/api/orders/{id}/stream`), `frontend/src/App.jsx` | `tests/test_phase8_bonus.py` |
| Bonus: Hinglish + Voice ordering (Web Speech API) | `backend/services/genie_service.py`, `frontend/src/App.jsx` | `tests/test_phase8_bonus.py` + Vite build |
| CI & Deployment artifacts | `.github/workflows/ci.yml`, `Dockerfile`, `render.yaml`, `docker-compose.yml` | **Live on Render + Neon Postgres**: `https://twiggy-genie-k4h4.onrender.com` (`verify_live_mcp.py`, SPA, and live Genie SSE passed) |

---

## AI Usage Log

- **Coding & Architecture Assistance**: Used an AI coding assistant iteratively across Phases 1–8 (designing schema/migrations, TDD safety tests, MCP SDK v2 integration, Genie tool-calling loop, React + Vite UI, and DB-state eval analysis). All code, test runs, and git commits were verified directly via `pytest`, `npm run build`, `@modelcontextprotocol/inspector`, and `evals/run.py`.
- **Runtime LLM**: Genie runs on `google-genai` (`gemini-3.5-flash-lite` primary) or `groq` (`openai/gpt-oss-120b` default/primary failover, cascading on quota/timeout to `qwen/qwen3.8-27b` and `openai/gpt-oss-20b`), configured via `LLM_PROVIDER` and `LLM_MODEL` environment variables, with zero restaurant/dish descriptions in the system prompt and code-enforced safety & confirmation gates.
