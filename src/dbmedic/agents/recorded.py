"""Expose what a fault run measured, without the injector's scenario labels."""

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .schemas import Incident, TimeWindow
from .tools.common import ToolObservation

logger = logging.getLogger(__name__)
DEFAULT_RECORDS = Path(__file__).resolve().parents[3] / "data/fault_injections/incidents.jsonl"
LAB_TABLE = "incident_rows"
PLAN_FIELDS = (
    "Node Type", "Relation Name", "Index Name", "Plan Rows", "Actual Rows",
    "Rows Removed by Filter", "Total Cost", "Shared Hit Blocks", "Shared Read Blocks",
)
# Names, cleanup notes and index_present describe the experiment, so they stay out.
MEASUREMENTS = (
    "wait_event_type", "state", "transaction_age_seconds", "total_connections",
    "max_connections", "client_slots", "remaining_slots",
)


def _plan(node: Any, depth: int = 0) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {}
    data = {key: node[key] for key in PLAN_FIELDS if key in node}
    for key in ("Filter", "Index Cond"):
        if isinstance(node.get(key), str):
            data[key] = re.sub(r"'[^']*'", "'?'", node[key])[:200]
    children = node.get("Plans")
    if depth < 4 and isinstance(children, list):
        data["Plans"] = [_plan(child, depth + 1) for child in children[:4]]
    return data


def _matches(record: Any, incident: Incident) -> bool:
    if (
        not isinstance(record, dict)
        or record.get("incident_id") != incident.incident_id
        or record.get("status") != "completed"
        or not isinstance(record.get("target"), dict)
        or record["target"].get("database") != incident.database
    ):
        return False
    try:
        window = TimeWindow(start=record.get("started_at"), end=record.get("finished_at"))
    except ValidationError:
        return False
    return window.end is not None and window == incident.window


def recorded_observation(incident: Incident) -> ToolObservation | None:
    """Return measurements captured while the fault was active, if this server has them."""
    if incident.source != "fault_injection":
        return None
    symptoms = None
    try:
        with Path(os.getenv("FAULT_INJECTION_RECORD", DEFAULT_RECORDS)).open(encoding="utf-8") as source:
            for line in source:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if _matches(record, incident):
                    symptoms = record.get("symptoms")
                    break
    except (OSError, UnicodeError) as exc:
        logger.info("Recorded incident measurements are unavailable (%s)", type(exc).__name__)
    if not isinstance(symptoms, dict):
        return None

    data = {key: symptoms[key] for key in MEASUREMENTS if isinstance(symptoms.get(key), (str, int, float))}
    for name, key in (("earlier_plan", "baseline_plan"), ("incident_plan", "plan")):
        captured = symptoms.get(key)
        if isinstance(captured, dict) and (plan := _plan(captured.get("Plan"))):
            data[name] = {"execution_time_ms": captured.get("Execution Time"), "plan": plan}
    if not data:
        return None
    if "incident_plan" in data:
        # The verifier substitutes this placeholder with its own replayed table.
        data["sql_placeholders"] = {LAB_TABLE: "{{incident_table}}"}
    return ToolObservation(
        source="postgresql", target=incident.database, captured_at=incident.window.end, data=data,
    )
