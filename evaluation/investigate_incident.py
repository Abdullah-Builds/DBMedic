"""Run one blind investigation from a fault record exported by the incident API."""

import argparse
import json
from pathlib import Path
from time import monotonic

import httpx

from src.dbmedic.agents.graph import InvestigationResult
from src.dbmedic.agents.incidents import fault_evaluation_truth, incident_from_record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path, help="One fault-injection entry from GET /api/v1/incidents")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--model", required=True, help="Model configured on the investigation API")
    args = parser.parse_args()
    record = json.loads(args.record.read_text(encoding="utf-8"))
    truth = fault_evaluation_truth(record)
    incident = incident_from_record(record)
    started = monotonic()
    response = httpx.post(
        f"{args.url.rstrip('/')}/api/v1/investigations",
        json={"incident": incident.model_dump(mode="json")},
        timeout=135,
    )
    response.raise_for_status()
    result = InvestigationResult.model_validate(response.json())
    print(json.dumps({
        "model": args.model,
        "evaluation_truth": truth,
        "elapsed_seconds": round(monotonic() - started, 3),
        "tool_count": len(result.trace),
        "citations_resolve": all(key in result.evidence for key in result.report.supporting_evidence_ids),
        "result": result.model_dump(mode="json"),
    }, indent=2))


if __name__ == "__main__":
    main()
