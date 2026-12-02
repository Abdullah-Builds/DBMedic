"""Create an operator signature offline after reviewing a deployment preview."""

from __future__ import annotations

import argparse
import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from .contracts import DeploymentPlan, OperatorApproval, RollbackApproval


def sign_payload(model, payload, *, private_key, key_id):
    """Sign a fully validated contract using its canonical representation."""
    data = payload | {"provenance": {
        "key_id": key_id, "signature": base64.b64encode(bytes(64)).decode("ascii"),
    }}
    candidate = model.model_validate(data)
    envelope = candidate.model_dump(mode="json")
    envelope["provenance"]["signature"] = base64.b64encode(
        private_key.sign(candidate.signing_payload())
    ).decode("ascii")
    return model.model_validate(envelope)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("preview", type=Path, help="Reviewed JSON preview")
    parser.add_argument("--private-key", type=Path, required=True)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--confirm-deployment", required=True, help="Deployment ID printed in the reviewed preview")
    parser.add_argument("--rollback", action="store_true", help="Sign the reviewed rollback preview")
    args = parser.parse_args()
    try:
        key = load_pem_private_key(args.private_key.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise TypeError("An Ed25519 private key is required")
        preview = json.loads(args.preview.read_text(encoding="utf-8"))
        if preview["deployment_id"] != args.confirm_deployment:
            raise ValueError("Confirmation ID differs from the reviewed deployment")
        now = datetime.now(UTC)
        identity = {
            "deployment_id": preview["deployment_id"], "target_id": preview["target_id"],
            "issued_at": now, "expires_at": now + timedelta(minutes=5),
            "nonce": uuid4().hex, "principal": args.key_id,
        }
        if args.rollback:
            approval = sign_payload(RollbackApproval, identity | {
                field: preview[field] for field in (
                    "index_oid", "index_schema", "index_name", "index_definition_digest", "policy_version",
                )
            }, private_key=key, key_id=args.key_id)
        else:
            plan = DeploymentPlan.model_validate(preview)
            approval = sign_payload(OperatorApproval, identity | {
                "verification_id": plan.verification_id, "change_digest": plan.change_digest,
                "operation": plan.operation, "policy_version": plan.policy_version,
                "expires_at": min(identity["expires_at"], plan.expires_at),
            }, private_key=key, key_id=args.key_id)
    except (KeyError, TypeError, OSError, ValueError):
        parser.exit(1, "Could not sign the reviewed deployment preview\n")
    print(approval.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
