"""Genie streaming SSE chat and conversation history routes."""

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.db import get_db
from backend.models import ChatTurn, User
from backend.routers.auth import get_current_user
from backend.schemas.chat import ChatHistoryResponse, ChatRequest, ChatTurnOut
from backend.security import rate_limiter
from backend.services.genie_service import run_genie_turn_stream

router = APIRouter(prefix="/api/chat", tags=["chat"])


@router.post("")
async def chat_stream(
    payload: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Stream Genie's tool trace, cart updates, and response tokens over SSE."""
    limit = get_settings().chat_rate_limit_per_min
    if not rate_limiter.allow(f"chat:{current_user.id}", limit=limit, window_seconds=60):
        raise HTTPException(
            status_code=429,
            detail={"code": "RATE_LIMITED", "message": "Chat rate limit reached. Please wait a minute."},
        )
    if not rate_limiter.allow("chat:global", limit=30, window_seconds=60):
        raise HTTPException(
            status_code=429,
            detail={"code": "RATE_LIMITED", "message": "Busy, try again in a minute."},
        )

    async def event_generator():
        async for chunk in run_genie_turn_stream(
            db,
            current_user,
            message=payload.message,
            session_id=payload.session_id,
            confirm_action=payload.confirm_action,
        ):
            yield chunk

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/history", response_model=ChatHistoryResponse)
def get_history(
    session_id: str = Query(default="default", min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ChatHistoryResponse:
    turns = (
        db.query(ChatTurn)
        .filter(ChatTurn.user_id == current_user.id, ChatTurn.session_id == session_id)
        .order_by(ChatTurn.turn_index.asc())
        .limit(100)
        .all()
    )
    return ChatHistoryResponse(
        session_id=session_id,
        turns=[
            ChatTurnOut(
                id=t.id,
                session_id=t.session_id,
                turn_index=t.turn_index,
                role=t.role,
                content=t.content,
                tool_calls=t.tool_calls_json,
                preview_confirmation_id=t.preview_confirmation_id,
                created_at=t.created_at,
            )
            for t in turns
        ],
    )


@router.post("/reset")
def reset_history(
    session_id: str = Query(default="default", min_length=1, max_length=64),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    db.query(ChatTurn).filter(
        ChatTurn.user_id == current_user.id, ChatTurn.session_id == session_id
    ).delete()
    db.commit()
    return {"ok": True}
