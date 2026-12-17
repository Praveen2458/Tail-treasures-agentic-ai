from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app.schemas.auth import Role


class OperationStatus(str, Enum):
    PREVIEW_CREATED = "preview_created"
    AWAITING_APPROVAL = "awaiting_approval"
    REJECTED = "rejected"
    EXPIRED = "expired"
    APPROVED = "approved"
    COMMITTING = "committing"
    COMMITTED = "committed"
    PARTIALLY_COMMITTED = "partially_committed"
    FAILED = "failed"


class OperationItemStatus(str, Enum):
    PENDING = "pending"
    APPLIED = "applied"
    FAILED = "failed"
    CONFLICTED = "conflicted"
    SKIPPED = "skipped"


class ThreadRecord(BaseModel):
    id: str
    user_id: str
    role: Role
    created_at: datetime
    updated_at: datetime


class ChatMessageRecord(BaseModel):
    id: str
    thread_id: str
    user_id: str
    author: Literal["user", "assistant", "system"]
    content: str
    created_at: datetime


class OperationItemInput(BaseModel):
    target_id: str = Field(min_length=1, max_length=128)
    action: Dict[str, Any]
    before: Optional[Dict[str, Any]] = None


class OperationItemRecord(BaseModel):
    id: str
    operation_id: str
    target_id: str
    status: OperationItemStatus
    action: Dict[str, Any]
    before: Optional[Dict[str, Any]] = None
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class OperationRecord(BaseModel):
    id: str
    thread_id: str
    user_id: str
    role: Role
    operation_type: str
    status: OperationStatus
    preview: Dict[str, Any]
    action: Dict[str, Any]
    result: Optional[Dict[str, Any]] = None
    schema_version: int = 1
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


class OperationLedgerEntry(BaseModel):
    operation: OperationRecord
    items: List[OperationItemRecord]
