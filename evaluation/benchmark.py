"""Capture investigations and report benchmark results."""

import argparse
import json
import re
import subprocess
from pathlib import Path
from time import monotonic

import httpx
import portalocker
from pydantic import TypeAdapter, ValidationError

from src.dbmedic.agents.incidents import fault_evaluation_truth, incident_from_record

from .episodes import (
    BenchmarkResult,
    Episode,
    Manifest,
    Scenario,
    Verification,
    digest,
    read,
    write,
)
from .report import generate

DEFAULT_URL = "http://127.0.0.1:8000"


def freeze(manifest, manifest_dir, url):
    cases = []
    truth = {}
    for case in manifest.cases:
        record = read(manifest_dir / case.record)
        if record.get("status") != "completed":
            raise ValueError("Use completed fault records exported from the incident endpoint")
        incident = incident_from_record(record)
        labels = fault_evaluation_truth(record)
        TypeAdapter(Scenario).validate_python(labels["scenario"])
        if incident.incident_id in truth:
            raise ValueError("Incident IDs must be unique in the manifest. Use repeats for multiple attempts.")
        truth[incident.incident_id] = labels
        replay = (
            parse_result(read(manifest_dir / case.replay_result)).model_dump(mode="json")
            if case.replay_result else None
        )
        for _ in range(case.repeats):
            cases.append({
                "episode_id": f"episode-{len(cases) + 1:05d}",
                "incident": incident.model_dump(mode="json"),
                "replay": replay,
            })
    revision = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False,
    ).stdout.strip()
    return {"version": 1, "model": manifest.model, "tool_budget": manifest.tool_budget,
            "revision": revision or None, "url": url, "cases": cases,
            "manifest_digest": digest(manifest.model_dump(mode="json"))}, truth


def parse_result(payload):
    if not isinstance(payload, dict):
        raise TypeError("Expected an investigation result object")
    # PR #21 may include raw provider output. Only retain the result contract.
    selected = {key: payload[key] for key in BenchmarkResult.model_fields if key in payload}
    return BenchmarkResult.model_validate(selected)


def capture(case, scenario, client):
    request = case["incident"]
    replay = case["replay"]
    episode = Episode(episode_id=case["episode_id"], incident_id=request["incident_id"],
                      mode="live" if replay is None else "replay")
    started = monotonic()
    try:
        if replay is None:
            response = client.post("/api/v1/investigations", json={"incident": request})
            response.raise_for_status()
            payload = response.json()
        else:
            payload = replay
        result = parse_result(payload)
        if result.report.incident_id != episode.incident_id:
            episode.failure = "incident_mismatch"
        else:
            episode.result = result
            observed = json.dumps([value.data for value in result.evidence.values()]).lower()
            episode.contaminated = bool(re.search(
                r"(?<![\w-])" + re.escape(scenario).replace(r"\-", "[-_]") + r"(?![\w-])", observed
            ))
    except httpx.HTTPStatusError as error:
        episode.failure = f"http_{error.response.status_code}"
    except httpx.RequestError as error:
        episode.failure = type(error).__name__
    except (ValueError, TypeError, KeyError):
        episode.failure = "invalid_result"
    if replay is None:
        episode.elapsed_seconds = round(monotonic() - started, 6)
    return episode


def run(manifest_path, out, url):
    parsed = httpx.URL(url)
    if parsed.scheme not in {"http", "https"} or not parsed.host or parsed.userinfo or parsed.query or parsed.fragment:
        raise ValueError("Use an HTTP(S) API URL without embedded credentials, query or fragment")
    index = out / "experiment.json"
    truth_file = out / "truth.json"
    manifest = Manifest.model_validate(read(manifest_path))
    if not index.exists():
        experiment, truth = freeze(manifest, manifest_path.parent, url)
        write(truth_file, truth)
        write(index, experiment)
    experiment, truth = read(index), read(truth_file)
    if "manifest_digest" not in experiment:
        raise ValueError("This run has no manifest digest. Use a fresh output directory to capture episodes.")
    if experiment["manifest_digest"] != digest(manifest.model_dump(mode="json")):
        raise ValueError("Manifest differs from the frozen experiment. Use a fresh output directory.")
    if experiment["url"] != url:
        raise ValueError("Resume with the same investigation API URL")
    with httpx.Client(base_url=url, timeout=135, trust_env=False) as client:
        for case in experiment["cases"]:
            path = out / "episodes" / f"{case['episode_id']}.json"
            if not path.exists():
                scenario = truth[case["incident"]["incident_id"]]["scenario"]
                episode = capture(case, scenario, client)
                write(path, episode.model_dump(mode="json"))


def attach(out, episode_id, recommendation_path, artifact_path):
    if not re.fullmatch(r"episode-\d{5,}", episode_id):
        raise ValueError("Invalid episode ID")
    episode = Episode.model_validate(read(out / "episodes" / f"{episode_id}.json"))
    if not episode.result or not episode.result.report.remediation:
        raise ValueError("This episode has no recommendation")
    submitted = read(recommendation_path)
    submitted = submitted.get("report", submitted)
    recommendation = episode.result.report
    if type(recommendation).model_validate(submitted) != recommendation:
        raise ValueError("Submitted recommendation differs from the episode report")
    payload = read(artifact_path)
    result = Verification.model_validate({key: payload[key] for key in Verification.model_fields if key in payload})
    if result.incident_id != episode.incident_id or result.success != (result.status == "verified"):
        raise ValueError("Verification identity or status mismatch")
    path = out / "verification" / f"{episode_id}.json"
    recommendation_digest = digest(recommendation.model_dump(mode="json"))
    if payload.get("recommendation_digest", recommendation_digest) != recommendation_digest:
        raise ValueError("Verification recommendation digest mismatch")
    attachment = {"recommendation_digest": recommendation_digest, **result.model_dump(mode="json")}
    for existing in path.parent.glob("*.json"):
        previous = read(existing)
        if existing != path and previous["verification_id"] == result.verification_id:
            raise ValueError("Verification ID is already assigned to another episode")
    if path.exists() and read(path) != attachment:
        raise ValueError("Episode already has a different verification")
    write(path, attachment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture_parser = commands.add_parser("run")
    capture_parser.add_argument("--manifest", type=Path, required=True)
    capture_parser.add_argument("--out", type=Path, required=True)
    capture_parser.add_argument("--url", default=DEFAULT_URL)
    commands.add_parser("report").add_argument("--run", type=Path, required=True)
    importer = commands.add_parser("attach-verification")
    importer.add_argument("--run", type=Path, required=True)
    importer.add_argument("--episode", required=True)
    importer.add_argument("--recommendation", type=Path, required=True)
    importer.add_argument("--artifact", type=Path, required=True)
    args = parser.parse_args()
    directory = args.out if args.command == "run" else args.run
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with portalocker.Lock(directory / ".lock", mode="a", fail_when_locked=True):
            if args.command == "run":
                run(args.manifest, args.out, args.url)
            elif args.command == "report":
                generate(args.run)
            else:
                attach(args.run, args.episode, args.recommendation, args.artifact)
    except portalocker.exceptions.AlreadyLocked:
        parser.error("Another benchmark command is using this directory")
    except ValidationError as exc:
        parser.error(f"Invalid benchmark data ({exc.error_count()} validation errors)")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
