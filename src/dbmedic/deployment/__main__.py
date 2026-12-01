"""Operator entry point for the controlled deployment service."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import psycopg
from pydantic import BaseModel, ValidationError

from . import contracts
from .controller import ArtifactRegistry, ControllerConfig, DeploymentController
from .observer import monitor_recovery
from .probe import LookupSample, sample_lookup
from .store import DeploymentStore


def parser_for_deployment() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Trusted operator configuration in JSON")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("initialize")
    commands.add_parser("prepare").add_argument("verification_id")
    commands.add_parser("approve").add_argument("approval", type=Path)
    for name in ("apply", "status", "rollback-preview", "monitor"):
        commands.add_parser(name).add_argument("deployment_id", type=UUID)
    rollback = commands.add_parser("rollback")
    rollback.add_argument("deployment_id", type=UUID)
    rollback.add_argument("approval", type=Path)
    return parser


def print_result(result):
    if isinstance(result, BaseModel):
        print(result.model_dump_json(indent=2))
    else:
        print(json.dumps(result, indent=2, default=str))


def trusted_keys(raw):
    return {key_id: base64.b64decode(value, validate=True) for key_id, value in raw.items()}


def probe_digest(config):
    return hashlib.sha256(contracts.canonical_json(config["recovery_probe"])).hexdigest()


def run_probe(config, plan, artifact):
    probe = config["recovery_probe"]
    change = plan.change
    lookup = artifact.verification.lookup_probe
    if probe["role"] in {"dbmedic_controller", "dbmedic_managed_owner"}:
        raise ValueError("Recovery requires a separate read-only probe role")
    if lookup is None or lookup.column != probe["column"]:
        raise ValueError("The recovery workload must match the verified lookup")
    if (probe["schema"], probe["table"], probe["column"]) != (
        change.schema_name, change.table_name, change.columns[0],
    ):
        raise ValueError("The recovery probe must use the leading column of the verified index")
    return sample_lookup(
        os.environ["DBMEDIC_DEPLOYMENT_PROBE_DSN"],
        cluster_id=config["system_identifier"], database=config["database"], role=probe["role"],
        schema=probe["schema"], table=probe["table"], column=probe["column"], value=lookup.value,
    )


def dispatch(args, config):
    dsn = os.environ["DBMEDIC_DEPLOYMENT_DSN"]
    settings = ControllerConfig(
        dsn=dsn, database=config["database"], target_id=config["target_id"],
        system_identifier=config["system_identifier"],
        allowed_relations={key: set(value) for key, value in config["allowed_relations"].items()},
        trusted_verifier_keys=trusted_keys(config["verifier_keys"]),
        trusted_operator_keys=trusted_keys(config["operator_keys"]),
    )
    registry = ArtifactRegistry(Path(config["artifact_directory"]))
    store = DeploymentStore(dsn)
    controller = DeploymentController(settings, registry, store)
    command = args.command
    if command == "initialize":
        controller.initialize()
        return {"state": "initialized"}
    if command == "prepare":
        plan = controller.prepare(args.verification_id)
        if "recovery_probe" in config:
            saved = store.get(plan.deployment_id)
            if saved["baseline"] is None and saved["state"] == "prepared":
                artifact = registry.get(plan.verification_id)
                artifact.verify_signature(settings.trusted_verifier_keys)
                sample = run_probe(config, plan, artifact)
                controller.record_probe_baseline(plan.deployment_id, {
                    "sample": asdict(sample),
                    "probe": artifact.verification.lookup_probe.model_dump(mode="json"),
                    "workload": probe_digest(config),
                })
        return plan
    if command == "approve":
        return controller.approve(contracts.OperatorApproval.model_validate_json(args.approval.read_bytes()))
    deployment_id = str(args.deployment_id)
    if command == "apply":
        return controller.apply(deployment_id)
    if command == "rollback-preview":
        return controller.rollback_preview(deployment_id)
    if command == "rollback":
        approval = contracts.RollbackApproval.model_validate_json(args.approval.read_bytes())
        return controller.rollback(deployment_id, approval)
    if command == "status":
        return controller.status(deployment_id)
    return monitor(controller, store, registry, deployment_id, config)


def monitor(controller, store, registry, deployment_id, config):
    record = store.get(deployment_id)
    plan = contracts.DeploymentPlan.model_validate(record["plan"])
    receipt = record["receipt"]
    baseline = record["baseline"]
    probe = config["recovery_probe"]
    if not receipt or not baseline or baseline["workload"] != probe_digest(config):
        raise ValueError("A committed deployment and its original workload baseline are required")
    if record["state"] not in {"applied", "pending_monitoring", "inconclusive"}:
        raise ValueError("Deployment is not awaiting recovery measurement")
    deployed = datetime.fromisoformat(receipt["committed_at"])
    observation = probe["observation_seconds"]
    grace = probe.get("ingestion_grace_seconds", 30)
    if datetime.now(UTC) < deployed + timedelta(seconds=observation + grace):
        raise ValueError("Recovery observation window is still collecting telemetry")
    artifact = registry.get(plan.verification_id)
    artifact.verify_signature(trusted_keys(config["verifier_keys"]))
    if artifact.change.digest != plan.change_digest or artifact.source_target_id != plan.target_id:
        raise ValueError("Stored deployment no longer matches its signed verification")
    lookup = artifact.verification.lookup_probe
    if lookup is None or baseline["probe"] != lookup.model_dump(mode="json"):
        raise ValueError("Stored baseline does not match the verified lookup")
    before = LookupSample(**baseline["sample"])
    after = run_probe(config, plan, artifact)
    report = asyncio.run(monitor_recovery(
        deployment_id=deployment_id, incident_id=artifact.incident_id, database=config["database"],
        evidence_url=config["evidence_url"], deployed_at=deployed,
        observation_seconds=observation, before=before, after=after,
        expected_improvement_percent=probe.get("expected_improvement_percent", 10),
        ingestion_grace_seconds=grace,
    ))
    return controller.record_monitoring(deployment_id, report)


def main() -> None:
    parser = parser_for_deployment()
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        print_result(dispatch(args, config))
    except ValidationError as exc:
        fields = [".".join(map(str, item["loc"])) for item in exc.errors(include_input=False)]
        parser.exit(1, f"Invalid deployment input: {', '.join(fields)}\n")
    except psycopg.Error as exc:
        code = exc.sqlstate or type(exc).__name__
        parser.exit(1, f"PostgreSQL deployment operation failed ({code})\n")
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        parser.exit(1, f"Deployment operation failed: {exc}\n")


if __name__ == "__main__":
    main()
