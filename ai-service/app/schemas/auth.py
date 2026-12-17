from typing import Any, Dict, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Role = Literal["customer", "seller", "veterinary", "organization", "admin", "co-admin"]


class CurrentUser(BaseModel):
    """Minimum identity needed by the role router and policy engine."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    role: Role
    is_approved: bool = Field(
        default=False,
        validation_alias="isApproved",
        serialization_alias="isApproved",
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_backend_user(cls, value: Any) -> Any:
        if isinstance(value, dict) and "id" not in value and "_id" in value:
            value = {**value, "id": str(value["_id"])}
        return value

    def public_dict(self) -> Dict[str, Any]:
        return self.model_dump(by_alias=True)
