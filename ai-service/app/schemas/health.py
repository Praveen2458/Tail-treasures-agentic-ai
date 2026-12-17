from pydantic import BaseModel, ConfigDict, Field


class HealthChecks(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    configuration: str
    max_batch_size: int = Field(serialization_alias="maxBatchSize")
    approval_ttl_hours: int = Field(serialization_alias="approvalTtlHours")


class HealthResponse(BaseModel):
    success: bool
    status: str
    service: str
    version: str
    checks: HealthChecks
