"""Validated inputs and outputs for a PostgreSQL investigation."""

from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Detail = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
IncidentSource = Literal["elasticsearch", "fault_injection", "alert", "operator"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class TimeWindow(Contract):
    start: AwareDatetime
    end: AwareDatetime | None = None

    @field_validator("start", "end")
    @classmethod
    def normalize_utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if self.end is not None and self.end < self.start:
            raise ValueError("window end must be on or after start")
        return self


class EvidenceReference(Contract):
    source: ShortText
    source_id: ShortText


class Observation(Contract):
    description: Detail
    provenance: EvidenceReference


class Incident(Contract):
    incident_id: ShortText
    source: IncidentSource
    database: ShortText
    window: TimeWindow
    severity: ShortText | None = None
    impact: Observation | None = None
    symptoms: tuple[Observation, ...] = Field(default=(), max_length=20)
    workload_run_id: ShortText | None = None
    evidence: tuple[EvidenceReference, ...] = Field(default=(), max_length=20)


class Remediation(Contract):
    action: Detail
    rationale: Detail
    sql: Detail | None = None
    prerequisites: tuple[Detail, ...] = Field(default=(), max_length=10)
    risks: tuple[Detail, ...] = Field(default=(), max_length=10)
    verification_steps: tuple[Detail, ...] = Field(min_length=1, max_length=10)


class InvestigationReport(Contract):
    investigation_id: ShortText
    incident_id: ShortText
    status: Literal["diagnosed", "inconclusive", "partial"]
    root_cause_hypothesis: Detail | None = None
    confidence: Literal["low", "medium", "high"] | None = None
    supporting_evidence_ids: tuple[ShortText, ...] = Field(default=(), max_length=20)
    alternative_explanations: tuple[Detail, ...] = Field(default=(), max_length=10)
    missing_evidence: tuple[Detail, ...] = Field(default=(), max_length=10)
    remediation: Remediation | None = None

    @model_validator(mode="after")
    def validate_diagnosis(self) -> Self:
        if self.status == "diagnosed" and (
            self.root_cause_hypothesis is None
            or self.confidence is None
            or not self.supporting_evidence_ids
            or self.remediation is None
        ):
            raise ValueError("a diagnosis requires a hypothesis, confidence, evidence and remediation")
        return self
