from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

RunKindIn = Literal["analyze", "refresh"]
RunMode = Literal["incremental", "full"]


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: RunKindIn = "analyze"
    # incremental: documents are deduplicated and the LLM is skipped when a service's fingerprint is unchanged;
    # full: re-collect and re-extract every service, ignoring fingerprints
    mode: RunMode = "incremental"
    company_ids: list[UUID] = Field(min_length=1, max_length=500)
    service_ids: list[UUID] = Field(default=[], description="Empty: every active service of the org")


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    org_id: UUID
    kind: str
    status: str
    params: dict[str, Any]
    progress: dict[str, Any]
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    # the companies the run analyzes (params.company_ids), so the UI can scope GET /leads?run_id= at once
    company_ids: list[UUID] = []
    # wall-clock time of a finished run (finished_at − started_at, or − created_at when it never started)
    duration_ms: int | None = None

    @model_validator(mode="after")
    def _derive(self) -> "RunOut":
        if not self.company_ids:
            self.company_ids = [UUID(str(c)) for c in self.params.get("company_ids", [])]
        if self.duration_ms is None and self.finished_at is not None:
            began = self.started_at or self.created_at
            self.duration_ms = max(0, int((self.finished_at - began).total_seconds() * 1000))
        return self


class RunEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    run_id: UUID
    company_id: UUID | None = None
    service_id: UUID | None = None
    stage: str
    status: str
    message: str | None = None
    payload: dict[str, Any] | None = None
    created_at: datetime
