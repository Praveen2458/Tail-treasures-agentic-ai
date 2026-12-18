from pydantic import BaseModel

from app.schemas.auth import CurrentUser
from app.schemas.storage import OperationItemRecord, OperationRecord


class WhoamiResponse(BaseModel):
    success: bool
    user: CurrentUser


class OperationResponse(BaseModel):
    success: bool
    operation: OperationRecord
    items: list[OperationItemRecord]
