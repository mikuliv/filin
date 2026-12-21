"""Читайте строки завершённых кампаний как ожидания, отдельно от новых запусков."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path, PureWindowsPath


# Источник классификации — код генераторов до исправления, а не поля passed/rejected.
SOURCES = {
    "v0_4_6": ("64e1d59", "admission_gate.json"),
    "v0_4_7_1": ("fe5252f", "corrective_proposal_readiness_gate.json"),
    "v0_4_7_2": ("6771d36", "corrective_gate_result.json"),
    "v0_4_7_3": ("7d01bad", "blind_acceptance_gate.json"),
}


def classify(directory: Path):
    revision, gate = SOURCES[directory.name]
    version = directory.name.replace("_", "")
    first = version == "v046"
    suffix = "scenarios" if first else "campaign"
    for kind in ("positive", "negative"):
        path = directory / f"{kind}_{suffix}.json"
        rows = json.loads(path.read_text(encoding="utf-8"))
        for index, row in enumerate(rows, 1):
            if row["scenario_id"] != f"{version}-{kind[:3]}-{index:03d}":
                raise ValueError(f"unexpected_scenario_id:{path.name}:{index}")
            generator = kind + "_cases" if first else "campaigns"
            yield {
                "scenario_id": row["scenario_id"], "kind": kind, "source": path.name,
                "scenario": row["check"] if kind == "positive" else row["violation"],
                "expected": True if kind == "positive" else row["expected_error_code"],
                "historical_observed": row["passed"] if kind == "positive" else row["observed_error_code"],
                "mechanism": f"{revision}:tools/lab_console/{version}_stage.py:{generator}",
                "origin": "constant" if kind == "positive" else "expected_error_table",
                "status": "GENERATED_EXPECTATION", "independent_execution": False, "evidence": None,
                "consumer": f"verify_{version}.py", "separate_gate": gate,
            }


def summarize(rows):
    counts = Counter((item["kind"], item["status"]) for item in rows)
    return {
        "generated_positive": counts["positive", "GENERATED_EXPECTATION"],
        "generated_negative": counts["negative", "GENERATED_EXPECTATION"],
        "verified_executions": sum(n for (_, status), n in counts.items() if status == "EXECUTED_AND_VERIFIED"),
    }


def entry_error(directory: Path, entry: dict) -> str | None:
    relative = Path(entry["path"])
    if relative.is_absolute() or PureWindowsPath(entry["path"]).anchor:
        return "absolute_path"
    target = (directory / relative).resolve()
    if not target.is_relative_to(directory.resolve()):
        return "path_traversal"
    if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != entry["sha256"]:
        return "bundle_entry_mismatch:" + entry["path"]
    return None


def archive_status(directory: Path, criteria: list[dict] | None = None) -> int:
    result = summarize(classify(directory))
    if criteria:
        result["criterion_recheck"] = Counter(row["status"] for row in criteria)
    print(json.dumps({"stage": directory.name, **result, "admission": "NOT_REPRODUCIBLE"}))
    return 1


if __name__ == "__main__":
    reports = Path(__file__).resolve().parents[2] / "ml/reports"
    for version in SOURCES:
        for record in classify(reports / version):
            print(json.dumps(record, ensure_ascii=False))
