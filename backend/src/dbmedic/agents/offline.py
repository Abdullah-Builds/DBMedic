"""Investigate recorded incident measurements without a model or live diagnostics."""

import asyncio
import re
from time import monotonic

from starlette.concurrency import run_in_threadpool

from .graph import InvestigationResult
from .nodes.investigate import Ledger, TraceEntry
from .recorded import LAB_TABLE, recorded_observation
from .schemas import Incident, InvestigationReport, Remediation
from .tools.common import ToolObservation

STEP_SECONDS = 0.6  # Keeps each replayed step visible. Recorded latencies exclude it.
INDEX_SCANS = ("Index Scan", "Index Only Scan", "Bitmap Heap Scan")
NAME = r"[a-z_][a-z0-9_]*"


def _find(plan: dict, key: str):
    """Return the first value for key in a recorded plan tree."""
    if plan.get(key) is not None:
        return plan[key]
    return next((value for child in plan.get("Plans", []) if (value := _find(child, key)) is not None), None)


def lost_index(data: dict) -> tuple[str, str] | None:
    """Return the index and column of a lookup that changed from an index to a sequential scan."""
    if "earlier_plan" not in data or "incident_plan" not in data:
        return None
    before, after = data["earlier_plan"]["plan"], data["incident_plan"]["plan"]
    if (
        before.get("Node Type") not in INDEX_SCANS
        or after.get("Node Type") != "Seq Scan"
        or before.get("Relation Name") != LAB_TABLE
        or after.get("Relation Name") != LAB_TABLE
    ):
        return None
    index, condition = _find(before, "Index Name"), _find(before, "Index Cond")
    column = re.match(rf"\(({NAME}) = ", condition or "")
    if not column or not re.fullmatch(NAME, index or ""):
        return None
    return index, column[1]


async def investigate_offline(
    incident: Incident, investigation_id: str, ledger: Ledger, *, failure: str | None = None,
) -> InvestigationResult:
    """Replay recorded measurements as visible steps, then report only what they support."""
    async def step(tool: str, data: dict) -> str | None:
        ledger.start(tool, {})
        started = monotonic()
        evidence_id = ledger.add_evidence(ToolObservation(
            source="postgresql", target=incident.database, captured_at=recorded.captured_at, data=data,
        )) if data else None
        latency_ms = int((monotonic() - started) * 1000)
        await asyncio.sleep(STEP_SECONDS)
        ledger.record(TraceEntry(
            tool=tool, arguments={}, outcome="ok" if data else "empty",
            latency_ms=latency_ms, evidence_id=evidence_id,
        ))
        return evidence_id

    reason = "Offline replay of recorded measurements. No model was used."
    if failure:
        reason = f"{failure} Switched to an offline replay of recorded measurements."
    recorded = await run_in_threadpool(recorded_observation, incident)
    fields = {"investigation_id": investigation_id, "incident_id": incident.incident_id}
    report = None
    missing = "No recorded measurements are available for this incident."
    if recorded is not None:
        plans = {"recorded_earlier_plan": "earlier_plan", "recorded_incident_plan": "incident_plan"}
        cited = [await step(tool, recorded.data.get(key, {})) for tool, key in plans.items()]
        other = {
            key: value for key, value in recorded.data.items()
            if key not in (*plans.values(), "sql_placeholders")
        }
        await step("recorded_measurements", other)
        missing = "The recorded measurements do not support an offline diagnosis."
        if found := lost_index(recorded.data):
            index, column = found
            report = InvestigationReport(
                **fields, status="diagnosed", confidence="medium",
                root_cause_hypothesis=(
                    f"The lookup on {column} used index {index} earlier but scanned the whole table during the "
                    "incident. The index was probably missing."
                ),
                supporting_evidence_ids=tuple(cited),
                alternative_explanations=("The index existed, but PostgreSQL could not or did not use it.",),
                remediation=Remediation(
                    action=f"Recreate the index on {column}.",
                    rationale="The earlier recorded plan shows that PostgreSQL can use this index for the lookup.",
                    sql=f"CREATE INDEX {index} ON {{{{incident_table}}}} ({column});",
                    prerequisites=("Replay the same incident in the remediation sandbox.",),
                    risks=("Creating the index blocks writes to the table until it finishes.",),
                    verification_steps=(
                        "Confirm the lookup uses the index and returns the same rows.",
                        "Compare query execution time before and after the change.",
                    ),
                ),
            )
    ledger.emit("report_started", reason=reason)
    return InvestigationResult(
        report=report or InvestigationReport(**fields, status="inconclusive", missing_evidence=(missing,)),
        evidence=ledger.evidence, trace=tuple(ledger.trace), completion_reason=reason, mode="offline",
    )
