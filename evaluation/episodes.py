"""Versioned benchmark inputs and atomic local artifacts."""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.dbmedic.agents.graph import InvestigationResult
from src.dbmedic.agents.schemas import Detail, InvestigationReport, Remediation


class BenchmarkRemediation(Remediation):
    sql: Detail | None = None


class BenchmarkReport(InvestigationReport):
    remediation: BenchmarkRemediation | None = None


class BenchmarkResult(InvestigationResult):
    report: BenchmarkReport

Scenario = Literal["missing-index", "lock-contention", "long-transaction", "connection-saturation"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Case(Record):
    record: Path
    repeats: int = Field(default=1, ge=1, le=100)
    replay_result: Path | None = None

    @model_validator(mode="after")
    def validate_replay_repeats(self):
        if self.replay_result is not None and self.repeats != 1:
            raise ValueError("A saved investigation can only be scored once per case")
        return self


class Manifest(Record):
    model: str = Field(min_length=1)
    tool_budget: int = Field(ge=1)
    cases: list[Case] = Field(min_length=1)


class Episode(Record):
    version: Literal[1] = 1
    episode_id: str
    incident_id: str
    mode: Literal["live", "replay"]
    elapsed_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    result: BenchmarkResult | None = None
    failure: str | None = None
    contaminated: bool = False


class Verification(Record):
    verification_id: str = Field(min_length=1)
    incident_id: str
    status: Literal["verified", "rejected"]
    success: bool
    performance: dict | None = None
    correctness: dict | None = None


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()
