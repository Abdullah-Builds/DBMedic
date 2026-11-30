"""Regenerate JSON and Markdown reports from a frozen experiment."""

from collections import Counter
from math import ceil
from statistics import median

from .episodes import Episode, digest, read, write
from .metrics.scoring import RUBRIC_VERSION, score


def aggregate(rows):
    eligible = [row for row in rows if row["prediction"] != "pending" and not row["contaminated"]]
    correct = sum(row["scenario"] == row["prediction"] for row in eligible)
    durations = sorted(row["elapsed_seconds"] for row in eligible if row["elapsed_seconds"] is not None)
    measured = [row["tools"] for row in eligible if row["tools"] is not None]
    verification = Counter(row["verification"] for row in eligible)
    checked = verification["verified"] + verification["rejected"]
    supported = checked + verification["unverified"]
    return {
        "planned": len(rows),
        "pending": sum(row["prediction"] == "pending" for row in rows),
        "excluded_contaminated": sum(row["contaminated"] for row in rows),
        "scored": len(eligible),
        "correct": correct,
        "accuracy": correct / len(eligible) if eligible else None,
        "confusion_matrix": {
            scenario: dict(sorted(Counter(row["prediction"] for row in eligible if row["scenario"] == scenario).items()))
            for scenario in sorted({row["scenario"] for row in eligible})
        },
        "predictions": dict(sorted(Counter(row["prediction"] for row in eligible).items())),
        "timing_samples": len(durations),
        "median_seconds": median(durations) if durations else None,
        "p95_seconds": durations[ceil(len(durations) * 0.95) - 1] if durations else None,
        "tool_trace_samples": len(measured),
        "tools": {key: sum(trace[key] for trace in measured) for key in ("attempted", "successful", "unsuccessful")},
        "findings": dict(sorted(Counter(finding["rule"] for row in eligible for finding in row["findings"]).items())),
        "verification": dict(sorted(verification.items())),
        "verification_coverage": checked / supported if supported else None,
        "remediation_success_rate": verification["verified"] / checked if checked else None,
    }


def episode_row(directory, case, truth):
    episode_id = case["episode_id"]
    incident_id = case["incident"]["incident_id"]
    scenario = truth[incident_id]["scenario"]
    relative = f"episodes/{episode_id}.json"
    path = directory / relative
    row = {"episode_id": episode_id, "incident_id": incident_id, "scenario": scenario,
           "mode": "live" if case["replay"] is None else "replay", "prediction": "pending",
           "contaminated": False, "verification": "not_applicable", "artifact": None}
    if not path.exists():
        return row
    episode = Episode.model_validate(read(path))
    if (episode.episode_id, episode.incident_id, episode.mode) != (episode_id, incident_id, row["mode"]):
        raise ValueError("Episode does not match its frozen case")
    captured = [item.captured_at.isoformat() for item in episode.result.evidence.values()
                if item.source == "postgresql"] if episode.result else []
    row.update(score(episode), elapsed_seconds=episode.elapsed_seconds, failure=episode.failure,
               postgres_snapshot_times=sorted(captured), evidence_window=case["incident"]["window"],
               contaminated=episode.contaminated, artifact=relative)
    if not episode.result or not episode.result.report.remediation:
        return row
    row["verification"] = "unverified" if scenario == "missing-index" else "unsupported"
    verification = directory / "verification" / f"{episode_id}.json"
    if verification.exists():
        result = read(verification)
        if result["incident_id"] == incident_id and result["recommendation_digest"] == digest(
            episode.result.report.model_dump(mode="json")
        ):
            row.update(verification=result["status"], verification_details=result)
    return row


def generate(directory):
    experiment = read(directory / "experiment.json")
    truth = read(directory / "truth.json")
    rows = [episode_row(directory, case, truth) for case in experiment["cases"]]
    scenarios = sorted({row["scenario"] for row in rows})
    groups = {}
    for mode in ("live", "replay"):
        selected = [row for row in rows if row["mode"] == mode]
        groups[mode] = {"overall": aggregate(selected), "scenarios": {
            scenario: aggregate([row for row in selected if row["scenario"] == scenario])
            for scenario in scenarios
        }}
    settings = {key: value for key, value in experiment.items() if key != "cases"}
    output = {"rubric_version": RUBRIC_VERSION, "settings": settings, "results": groups, "episodes": rows}
    write(directory / "report.json", output)
    lines = ["# DBMedic benchmark", "", f"Rubric version {RUBRIC_VERSION}", "",
             f"Model: `{settings['model']}` · Tool budget: {settings['tool_budget']} · Revision: `{settings['revision']}`"]
    for mode, group in groups.items():
        lines.extend(["", f"## {mode.title()}", "",
                      "| Scenario | Correct / scored | Pending | Excluded | Median / p95 seconds | Tools attempted | Verification |",
                      "| --- | --- | --- | --- | --- | --- | --- |"])
        for name, values in {"Overall": group["overall"], **group["scenarios"]}.items():
            lines.append(
                f"| {name} | {values['correct']} / {values['scored']} | {values['pending']} | "
                f"{values['excluded_contaminated']} | {values['median_seconds']} / {values['p95_seconds']} | "
                f"{values['tools']['attempted']} | {values['verification']} |"
            )
    lines.extend(["", "## Episodes", ""])
    for row in rows:
        name = row["episode_id"]
        link = f"[{name}]({row['artifact']})" if row["artifact"] else name
        findings = ", ".join(item["rule"] for item in row.get("findings", []))
        lines.append(f"- {link} · {row['scenario']} · {row['prediction']} · {row['verification']}"
                     + (f" · {findings}" if findings else ""))
    (directory / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output
