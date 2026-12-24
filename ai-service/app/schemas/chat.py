from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.auth import Role


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: Optional[str] = Field(
        default=None,
        pattern=r"^thread_[a-f0-9]{32}$",
        description="Server-owned conversation id returned by a prior stream metadata event",
    )
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message")
    @classmethod
    def message_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("message cannot be blank")
        return stripped


class ChatStreamEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal[
        "meta",
        "token",
        "clarification_required",
        "approval_required",
        "operation_status",
        "done",
        "error",
    ]
    thread_id: Optional[str] = None
    role: Optional[Role] = None
    assistant: Optional[str] = None
    content: Optional[str] = None
    message: Optional[str] = None
    persisted: Optional[bool] = None
    operation_id: Optional[str] = None
    status: Optional[str] = None
    question: Optional[str] = None
    options: Optional[List[Dict[str, str]]] = None
    preview: Optional[Dict[str, Any]] = None
    operation: Optional[Dict[str, Any]] = None
