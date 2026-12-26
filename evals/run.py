"""End-to-end evaluation runner for Twiggy Genie (scores strictly from DB state).

Usage:
  python evals/run.py --limit 40
  python evals/run.py --base-url https://your-app.onrender.com --limit 25
"""

import argparse
import json
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import uvicorn
from alembic import command
from alembic.config import Config

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.config import get_settings
from backend.db import get_engine, get_session_factory
from backend.main import create_app
from backend.models import Order
from backend.seed import seed_database
from evals.scorer import IntentEvalResult, score_intent_from_db

# Approximate per-1M token USD pricing for cost reporting
COST_PER_M_TOKENS: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.15, 0.60),
    "qwen/qwen3.8-27b": (0.20, 0.60),
    "openai/gpt-oss-120b": (0.15, 0.60),
}


def _estimate_cost_usd(model: str, in_tok: int, out_tok: int) -> float:
    in_rate, out_rate = COST_PER_M_TOKENS.get(model, (0.20, 0.60))
    return (in_tok * in_rate + out_tok * out_rate) / 1_000_000.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _consume_sse(resp: httpx.Response) -> dict:
    """Parse SSE stream from /api/chat into final text, tool_calls, usage, model, and error."""
    tool_calls: list[dict] = []
    usage = {"input_tokens": 0, "output_tokens": 0}
    text = ""
    provider = None
    model = None
    error_msg: str | None = None
    event_name = "message"
    data_lines: list[str] = []

    for line in resp.iter_lines():
        if line == "":
            if data_lines:
                raw = "\n".join(data_lines)
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    payload = {"raw": raw}
                if event_name == "done":
                    text = payload.get("text", text)
                    tool_calls = payload.get("tool_calls", tool_calls)
                    usage = payload.get("usage", usage)
                    provider = payload.get("provider", provider)
                    model = payload.get("model", model)
                elif event_name == "tool_result":
                    tool_calls.append(payload)
                elif event_name == "error":
                    error_msg = payload.get("message", str(payload))
                elif event_name == "token":
                    text += payload.get("text", "")
            event_name = "message"
            data_lines = []
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())

    return {
        "text": text,
        "tool_calls": tool_calls,
        "usage": usage,
        "provider": provider,
        "model": model,
        "error": error_msg,
    }


def run_evals(base_url: str | None, limit: int, delay_s: float) -> int:
    settings = get_settings()
    if settings.llm_provider == "gemini" and not settings.gemini_api_key:
        print("ERROR: GEMINI_API_KEY is not set. Configure .env before running live evals.", file=sys.stderr)
        return 2
    if settings.llm_provider == "groq" and not settings.groq_api_key:
        print("ERROR: GROQ_API_KEY is not set. Configure .env before running live evals.", file=sys.stderr)
        return 2

    server = None
    thread = None
    if base_url is None:
        alembic_cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        alembic_cfg.set_main_option("sqlalchemy.url", settings.database_url)
        command.upgrade(alembic_cfg, "head")
        SessionLocal = get_session_factory(get_engine())
        with SessionLocal() as db:
            seed_database(db)

        port = _free_port()
        app = create_app()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                if httpx.get(f"{base_url}/health", timeout=0.5).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

    intents = json.loads((PROJECT_ROOT / "data" / "intents.json").read_text(encoding="utf-8"))[:limit]
    SessionLocal = get_session_factory(get_engine())
    results: list[IntentEvalResult] = []
    traces: list[dict] = []

    try:
        with httpx.Client(base_url=base_url, timeout=60.0) as client:
            for idx, intent in enumerate(intents, start=1):
                prof = intent["profile"]
                tok_resp = client.post(
                    "/api/eval/token",
                    json={
                        "diet": prof["diet"],
                        "allergens": prof.get("allergens", []),
                        "city": prof["city"],
                        "budget": prof.get("budget"),
                    },
                )
                tok_resp.raise_for_status()
                tok_data = tok_resp.json()
                token = tok_data["token"]
                user_id = tok_data["user_id"]

                t0 = time.perf_counter()
                with client.stream(
                    "POST",
                    "/api/chat",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"message": intent["text"], "session_id": f"eval-{intent['id']}"},
                ) as sse_resp:
                    sse_resp.raise_for_status()
                    chat_out = _consume_sse(sse_resp)
                latency_ms = (time.perf_counter() - t0) * 1000.0

                with SessionLocal() as db:
                    turn1_orders = db.query(Order).filter(Order.user_id == user_id).count()
                    res = score_intent_from_db(
                        db,
                        user_id,
                        intent,
                        tool_calls_count=len(chat_out["tool_calls"]),
                        latency_ms=latency_ms,
                        input_tokens=chat_out["usage"].get("input_tokens", 0),
                        output_tokens=chat_out["usage"].get("output_tokens", 0),
                        turn1_orders_count=turn1_orders,
                        llm_error=chat_out["error"],
                    )

                results.append(res)
                traces.append(
                    {
                        "intent": intent,
                        "user_id": user_id,
                        "provider_used": chat_out.get("provider"),
                        "model_used": chat_out.get("model"),
                        "assistant_text": chat_out["text"],
                        "tool_calls": chat_out["tool_calls"],
                        "error": chat_out["error"],
                        "result": res.__dict__,
                    }
                )
                status = "PASS" if res.passed else "FAIL"
                model_tag = chat_out.get("model") or settings.llm_model
                print(
                    f"[{idx}/{len(intents)}] Intent #{res.intent_id} {status} ({model_tag}) | "
                    f"tools={res.tool_calls_count} | {res.latency_ms:.0f}ms | "
                    f"violations={res.constraint_violations}",
                    flush=True,
                )
                if delay_s > 0 and idx < len(intents):
                    time.sleep(delay_s)
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5)

    traces_dir = PROJECT_ROOT / "evals" / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    trace_path = traces_dir / f"eval_{ts}.jsonl"
    with trace_path.open("w", encoding="utf-8") as f:
        for row in traces:
            f.write(json.dumps(row, default=str) + "\n")

    n = len(results)
    passed_n = sum(1 for r in results if r.passed)
    viol_n = sum(len(r.constraint_violations) for r in results)
    avg_tools = sum(r.tool_calls_count for r in results) / n if n else 0.0
    avg_lat = sum(r.latency_ms for r in results) / n if n else 0.0
    total_in = sum(r.input_tokens for r in results)
    total_out = sum(r.output_tokens for r in results)
    cost_usd = _estimate_cost_usd(settings.llm_model, total_in, total_out)

    model_counts: dict[str, int] = {}
    for row in traces:
        m = row.get("model_used")
        if m:
            model_counts[m] = model_counts.get(m, 0) + 1

    summary = {
        "timestamp_utc": ts,
        "provider": settings.llm_provider,
        "model": settings.llm_model,
        "models_used": model_counts,
        "total_intents": n,
        "passed": passed_n,
        "task_success_rate": round(passed_n / n, 4) if n else 0.0,
        "constraint_violations": viol_n,
        "avg_tool_calls": round(avg_tools, 2),
        "avg_latency_ms": round(avg_lat, 1),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "estimated_cost_usd": round(cost_usd, 6),
        "trace_file": str(trace_path.relative_to(PROJECT_ROOT)),
    }
    (PROJECT_ROOT / "evals" / "latest_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )

    print("\n=== EVAL SUMMARY ===")
    print(json.dumps(summary, indent=2))
    return 0 if viol_n == 0 else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Twiggy Genie end-to-end evals")
    parser.add_argument("--base-url", default=None, help="Existing server URL (default: start local server)")
    parser.add_argument("--limit", type=int, default=40, help="Number of intents to run (min 25 recommended)")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds delay between intents for rate limits")
    args = parser.parse_args()
    raise SystemExit(run_evals(args.base_url, args.limit, args.delay))


if __name__ == "__main__":
    main()
