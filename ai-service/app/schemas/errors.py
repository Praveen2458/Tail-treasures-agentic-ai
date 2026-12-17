from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict


class ErrorResponse(BaseModel):
    """Stable error shape shared by chat, operation, and approval endpoints."""

    model_config = ConfigDict(extra="forbid")

    success: Literal[False] = False
    message: str
    code: Optional[str] = None
