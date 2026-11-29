"""Adapt records from GET /api/v1/incidents to investigation inputs."""

from collections.abc import Mapping
from typing import Any

from .schemas import EvidenceReference, Incident, Observation


def incident_from_record(record: Mapping[str, Any], *, workload_run_id: str | None = None) -> Incident:
    source = record.get("source")
    if source not in ("elasticsearch", "fault_injection"):
        raise ValueError("record source must be elasticsearch or fault_injection")

    incident_id = record.get("incident_id")
    reference = EvidenceReference.model_validate({"source": source, "source_id": incident_id})
    if source == "elasticsearch":
        start = end = record.get("timestamp")
        severity = record.get("severity")
        symptoms = (Observation(description="PostgreSQL log event reported", provenance=reference),)
    else:
        start = record.get("started_at")
        end = record.get("finished_at")
        severity = None
        symptoms = ()

    return Incident.model_validate({
        "incident_id": incident_id,
        "source": source,
        "database": record.get("database"),
        "window": {"start": start, "end": end},
        "severity": severity,
        "symptoms": symptoms,
        "workload_run_id": workload_run_id,
        "evidence": (reference,),
    })


def fault_evaluation_truth(record: Mapping[str, Any]) -> dict[str, Any]:
    """Extract injector labels for the evaluator, separately from model input."""
    if record.get("source") != "fault_injection":
        raise ValueError("evaluation truth requires a fault injection record")
    details = record.get("details") or {}
    return {
        "incident_id": record.get("incident_id"),
        "scenario": record.get("scenario"),
        "parameters": details.get("parameters"),
        "expected_symptoms": details.get("symptoms"),
    }
