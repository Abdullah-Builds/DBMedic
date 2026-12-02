"""Diagnose the local missing-index demo from recorded PostgreSQL plans."""

import json
import logging
import os
from pathlib import Path
from time import monotonic

from pydantic import ValidationError

from .graph import InvestigationResult
from .nodes.investigate import Ledger, TraceEntry
from .schemas import Incident, InvestigationReport, Remediation, TimeWindow
from .tools.common import ToolObservation

logger = logging.getLogger(__name__)
DEFAULT_RECORDS = Path(__file__).resolve().parents[3] / "data/fault_injections/incidents.jsonl"


def matching_record(incident: Incident) -> dict | None:
    records = Path(os.getenv("FAULT_INJECTION_RECORD", DEFAULT_RECORDS))
    with records.open(encoding="utf-8") as source:
        for line in source:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or record.get("incident_id") != incident.incident_id:
                continue
            target = record.get("target")
            if (
                record.get("status") != "completed"
                or record.get("scenario") != "missing-index"
                or not isinstance(target, dict)
                or target.get("database") != incident.database
            ):
                continue
            try:
                window = TimeWindow(start=record.get("started_at"), end=record.get("finished_at"))
            except ValidationError:
                continue
            if window.end is not None and window == incident.window:
                return record
    return None


def recorded_plans(incident: Incident) -> dict | None:
    record = matching_record(incident)
    symptoms = record.get("symptoms") if record is not None else None
    if not isinstance(symptoms, dict) or symptoms.get("index_present") is not False:
        return None

    before = symptoms.get("baseline_plan")
    after = symptoms.get("plan")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    before_plan, after_plan = before.get("Plan"), after.get("Plan")
    if not isinstance(before_plan, dict) or not isinstance(after_plan, dict):
        return None
    if (
        before_plan.get("Node Type") not in ("Index Scan", "Bitmap Heap Scan")
        or after_plan.get("Node Type") != "Seq Scan"
    ):
        return None
    return {
        "provenance": "Recorded fault-injection query plans",
        "incident_id": incident.incident_id,
        "baseline_scan": before_plan["Node Type"],
        "incident_scan": after_plan["Node Type"],
    }


def investigate_offline(
    incident: Incident, investigation_id: str, ledger: Ledger, *, rate_limited: bool = False,
) -> InvestigationResult:
    reason = (
        "Groq rate limit reached. Used the offline investigation."
        if rate_limited else "Ran the offline investigation."
    )
    fields = {"investigation_id": investigation_id, "incident_id": incident.incident_id}
    missing = "Offline diagnosis requires recorded plans from a completed missing-index incident."
    status = "inconclusive"
    report = None

    if incident.source == "fault_injection" and incident.window.end is not None:
        started = monotonic()
        evidence_id = None
        try:
            plans = recorded_plans(incident)
        except (OSError, UnicodeError) as exc:
            status = "partial"
            missing = "The local fault-injection records could not be read."
            logger.info("Offline investigation %s could not read records: %s", investigation_id, type(exc).__name__)
            plans = None
        if plans:
            evidence_id = f"ev-{len(ledger.evidence) + 1}"
            ledger.evidence[evidence_id] = ToolObservation(
                source="postgresql", target=incident.database,
                captured_at=incident.window.end, data=plans,
            )
            report = InvestigationReport(
                **fields, status="diagnosed", confidence="high",
                root_cause_hypothesis="Removing the lookup index changed the recorded query to a sequential scan.",
                supporting_evidence_ids=(evidence_id,),
                remediation=Remediation(
                    action="Recreate the lookup index on the sandbox replay table.",
                    rationale="The indexed baseline shows that PostgreSQL can use an index for this lookup.",
                    sql="CREATE INDEX incident_rows_lookup_idx ON {{incident_table}} (lookup_key)",
                    prerequisites=("Replay the same incident in the remediation sandbox.",),
                    verification_steps=(
                        "Confirm the lookup uses the index and returns the same rows.",
                        "Compare query execution time before and after the change.",
                    ),
                ),
            )
        ledger.trace.append(TraceEntry(
            tool="read_recorded_query_plans", arguments={},
            outcome="ok" if evidence_id else "unavailable" if status == "partial" else "empty",
            latency_ms=int((monotonic() - started) * 1000), evidence_id=evidence_id,
        ))

    return InvestigationResult(
        report=report if report is not None else InvestigationReport(
            **fields, status=status, missing_evidence=(missing,),
        ),
        evidence=ledger.evidence, trace=tuple(ledger.trace), completion_reason=reason,
    )
