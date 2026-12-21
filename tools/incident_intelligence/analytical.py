"""Перенос результатов отдельных методов без голосования."""

import json
import re
from datetime import datetime
from jsonschema import Draft202012Validator, FormatChecker
from .identity import ROOT, check, digest
from .cards import build_incident_candidate

SCHEMA = json.loads(
    (
        ROOT / "contracts/incident_intelligence/analytical_result_v1.schema.json"
    ).read_bytes()
)
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())


def validate(row):
    VALIDATOR.validate(row)
    check(
        row["id"] == digest({k: v for k, v in row.items() if k != "id"}),
        "result digest",
    )
    check(
        datetime.fromisoformat(row["window"]["start"])
        <= datetime.fromisoformat(row["window"]["end"]),
        "window",
    )
    prob = row["semantics"].endswith("_PROBABILITY")
    if prob:
        check(row["score"] is not None and 0 <= row["score"] <= 1, "probability")
        check(
            row["calibration"]
            == (
                "TARGET"
                if row["semantics"] == "CALIBRATED_PROBABILITY"
                else "UNCALIBRATED"
            ),
            "calibration",
        )
    state = row["decision"]
    if state in ("POSITIVE", "NEGATIVE") and row["detector_id"] == "D2":
        # Исторические HTTP-only прогнозы не подтверждают применимость D2 к окну без TCP.
        check(row["coverage"] == "FULL" and not row["missing"],
              "D2 requires full flow coverage")
    if state in ("POSITIVE", "NEGATIVE"):
        check(
            row["applicability"] == "APPLICABLE"
            and row["coverage"] != "NONE"
            and row["evidence"],
            "no basis",
        )
    if state == "ABSTAIN":
        check(row["reasons"], "missing reason")
    check(
        (state == "NOT_APPLICABLE") == (row["applicability"] == "NOT_APPLICABLE"),
        "scope",
    )


def summarize(rows):
    check(rows, "empty observation")
    first = rows[0]
    groups = {}
    check(len({r["detector_id"] for r in rows}) == len(rows), "duplicate method")
    for row in rows:
        validate(row)
        check(
            row["observation_id"] == first["observation_id"]
            and row["window"] == first["window"]
            and row["checksums"]["observation"] == first["checksums"]["observation"],
            "mixed observations",
        )
        groups.setdefault(row["decision"], []).append(row["detector_id"])
    states = {r["detector_id"]: r["decision"] for r in rows}
    for r in rows:
        for other in r["contradictions"]:
            check(
                {states.get(other), r["decision"]} == {"POSITIVE", "NEGATIVE"},
                "foreign contradiction",
            )
    pos, neg = groups.get("POSITIVE"), groups.get("NEGATIVE")
    category = (
        "DISAGREEMENT"
        if pos and neg
        else "REVIEW" if pos else "OBSERVATION" if neg else "INSUFFICIENT_DATA"
    )
    return dict(
        category=category,
        methods=groups,
        missing=sorted({x for r in rows for x in r["missing"]}),
    )


def candidate(rows, *, grounds):
    """Отдельный ручной отбор. Исходные результаты хранятся рядом по ID."""
    check(grounds.strip(), "manual grounds required")
    report = summarize(rows)
    first = rows[0]
    key = first["observation_id"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*", key) or key.startswith("window."):
        key = "window." + digest(key)
    doc = dict(
        schema_version="case_v1",
        case_id=key,
        as_of=first["window"]["end"],
        entities=[],
        events=[
            dict(
                id=key,
                source="research",
                type="window",
                entities=[],
                description=grounds,
                time=first["window"]["start"],
                end=first["window"]["end"],
            )
        ],
        missing=report["missing"],
        evidence=[],
        detections=[],
    )
    for r in rows:
        fid = "f." + r["id"]
        doc["evidence"].append(
            dict(id=fid, source="research", kind="feature", parents=[key])
        )
        state = r["decision"]
        d = dict(
            id=r["id"],
            observation_ref=key,
            detector_id=r["detector_id"],
            detector_version=r["detector_version"],
            feature_bundle_ref=fid,
            provenance=r["checksums"]["output"],
            score_semantics=r["semantics"],
            signal={"POSITIVE": "unusual"}.get(state, "UNKNOWN"),
            limitations=[state, *r["limitations"]],
            telemetry_quality=r["quality"],
        )
        if r["score"] is not None:
            d["score"] = r["score"]
        if state == "ABSTAIN":
            d["abstention_reason"] = ", ".join(r["reasons"])
        doc["detections"].append(d)
    card = build_incident_candidate(doc)
    return dict(
        card=card, report=report, results=rows, digest=digest([card, report, rows])
    )
