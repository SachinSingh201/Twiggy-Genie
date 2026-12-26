"""Pydantic schemas for Genie streaming chat and history."""

from datetime import datetime
from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)
    session_id: str = Field(default="default", min_length=1, max_length=64)
    confirm_action: bool = False


class ChatTurnOut(BaseModel):
    id: str
    session_id: str
    turn_index: int
    role: str
    content: str
    tool_calls: list[dict] | None = None
    preview_confirmation_id: str | None = None
    created_at: datetime


class ChatHistoryResponse(BaseModel):
    session_id: str
    turns: list[ChatTurnOut]
