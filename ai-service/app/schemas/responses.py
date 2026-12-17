from pydantic import BaseModel

from app.schemas.auth import CurrentUser


class WhoamiResponse(BaseModel):
    success: bool
    user: CurrentUser
