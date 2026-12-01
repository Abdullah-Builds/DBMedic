# Verification artifact v1

The sandbox verifier and main-database deployment controller exchange a
versioned dbmedic.verification.v1 JSON artifact. The verifier writes one
immutable artifact file named from its verification ID to the trusted registry. The
controller reads it, validates its Pydantic contract, verifies its signature,
and checks its expiry, main-target identity, allowlisted relation and columns,
and successful verification outcome before it can prepare a deployment.

## Signature protocol

The provenance object contains algorithm: "Ed25519", a configured key_id,
and a base64-encoded 64-byte Ed25519 signature. The signature input is the
artifact object serialized as follows:

1. Validate and normalize it as VerificationArtifact version
   dbmedic.verification.v1. Unknown fields and versions are rejected.
2. Convert the validated model to JSON-compatible values with Pydantic's
   model_dump(mode="json"). Datetimes must be timezone-aware; the contract
   normalizes them to UTC. The serializer's UTC ISO-8601 representation is
   used.
3. Remove only provenance.signature. Keep provenance.algorithm and
   provenance.key_id in the signed content so a signature cannot be relabeled
   as belonging to another trusted key.
4. Serialize as UTF-8 JSON with Unicode preserved, non-finite numbers rejected,
   object keys sorted lexicographically, and comma/colon separators with no
   insignificant whitespace.
5. Sign those exact bytes with the verifier's Ed25519 private key and encode
   the 64-byte result using standard base64.

The surrounding artifact file may be pretty-printed. Verification repeats the
contract validation and canonical serialization, so whitespace or JSON key
order in the file does not affect the signature. Public keys are configured
out of band by key_id; the registry is read-only to the controller. Do not
place private signing keys in the artifact directory, controller configuration,
API process, or agent environment.

## Change and evidence semantics

Version 1 authorizes one operation: an ordinary non-unique B-tree index on
explicitly allowlisted columns of a schema-qualified table. tested_sql must
be byte-for-byte equal to the SQL rendered from those typed identifiers.
Arbitrary SQL, SQL suffixes, other index methods, unique indexes, and options
outside the registered template are rejected.

The change digest is derived from the signed typed change by its shared
ChangeSpec.digest property rather than repeated as a second artifact field.
The controller carries that digest into the deployment plan and approval.

expected_schema_fingerprint is a SHA-256 hex digest of canonical
CatalogFingerprint JSON. The typed snapshot includes the schema and table
names, relation kind, column metadata ordered by attnum, indexes ordered by
name, and constraints ordered by definition. Verifier and controller should
build that same model with schema_fingerprint(snapshot). It excludes OIDs,
owners, and statistics so equivalent sandbox and main relations can match.

verification.lookup_probe is a typed equality-lookup-v1 probe with a
bounded integer or text value. It uses the same parameterized statement for
before/after samples:

    SELECT count(*) FROM "<schema>"."<table>" WHERE "<leading-index-column>" = %s

The value is sent separately as a bound parameter and never interpolated into
SQL. Both performance samples must identify the same workload. A passed
verification must report successful symptom, integrity, and regression
checks. The controller also requires the probe column to be the leading column
in the proposed index.

Machine-readable contracts are published in
schemas/verification-artifact-v1.schema.json,
schemas/operator-approval-v1.schema.json,
schemas/rollback-approval-v1.schema.json, and
schemas/deployment-plan-v1.schema.json relative to this directory.

## Signing example

This example builds a synthetic contract and signs it with a newly generated
key. It is for tests and interoperability checks only; a real verifier should
load its private key from its own protected key store. It prints the artifact
JSON and public key so another process can validate the signature.

    import base64
    from datetime import UTC, datetime, timedelta

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from src.dbmedic.deployment.contracts import (
        ChangeSpec, VerificationArtifact, schema_fingerprint,
    )

    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    now = datetime.now(UTC)
    fingerprint = schema_fingerprint({
        "schema_name": "public",
        "table_name": "deployment_fixture",
        "relation_kind": "r",
        "columns": [{
            "attnum": 1, "name": "lookup_key", "type_name": "integer",
            "nullable": True, "default_expression": None, "identity": "",
            "generated": "", "collation": None,
        }],
        "indexes": [],
        "constraints": [],
    })
    change = ChangeSpec(
        operation="create_index",
        template_version="btree-index-v1",
        schema_name="public",
        table_name="deployment_fixture",
        index_name="deployment_fixture_lookup_idx",
        columns=("lookup_key",),
        tested_sql=(
            'CREATE INDEX "deployment_fixture_lookup_idx" ON "public".'
            '"deployment_fixture" USING btree ("lookup_key")'
        ),
        expected_schema_fingerprint=fingerprint,
    )
    artifact = VerificationArtifact.model_validate({
        "verification_id": "synthetic-verify-001",
        "incident_id": "synthetic-missing-index",
        "source_target_id": "test-cluster-id/dbmedic",
        "sandbox_snapshot_id": "synthetic-snapshot-001",
        "completed_at": now,
        "expires_at": now + timedelta(minutes=10),
        "change": change,
        "verification": {
            "outcome": "passed",
            "symptom_resolved": True,
            "integrity_passed": True,
            "regression_passed": True,
            "before": {"p95_latency_ms": 80, "sample_count": 25, "workload_id": "lookup-v1"},
            "after": {"p95_latency_ms": 10, "sample_count": 25, "workload_id": "lookup-v1"},
            "lookup_probe": {
                "query_template": "equality-lookup-v1", "column": "lookup_key", "value": 42,
            },
            "evidence": [{
                "source": "workload",
                "source_id": "synthetic-workload-run",
                "observed_at": now,
                "summary": "Same registered lookup sampled before and after the change.",
            }],
        },
        "provenance": {
            "algorithm": "Ed25519",
            "key_id": "synthetic-test-key",
            "signature": base64.b64encode(bytes(64)).decode("ascii"),
        },
    })
    envelope = artifact.model_dump(mode="json")
    envelope["provenance"]["signature"] = base64.b64encode(
        private_key.sign(artifact.signing_payload())
    ).decode("ascii")
    signed_artifact = VerificationArtifact.model_validate(envelope)
    signed_artifact.verify_signature({"synthetic-test-key": public_key})
    print("synthetic-test-key public key (base64):", base64.b64encode(public_key).decode("ascii"))
    print(signed_artifact.model_dump_json(indent=2))

The repository unit tests use generated verifier and operator keys, so their
signatures are valid within the test run without committing reusable private
keys. They also cover rejected SQL, key relabeling, tampering, expiry, wrong
targets, unapproved columns, schema fingerprint stability, and separately
signed rollback authorization.
