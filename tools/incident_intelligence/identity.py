"""Canonical input and point-in-time identity decisions."""
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

Row = dict[str, Any]
ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "contracts/incident_intelligence/intelligence_v1.schema.json").read_text())
VALIDATORS = {
    key: Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": "#/$defs/" + key},
                              format_checker=FormatChecker())
    for key in ("input", "card", "review")
}


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return sha256(encode(value).encode()).hexdigest()


def check(condition: Any, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def syntax(kind: str, data: Row) -> None:
    error = next(VALIDATORS[kind].iter_errors(data), None)
    if error:
        raise ValueError(f"{kind} {error.json_path}: {error.validator}")


def index(rows: list[Row]) -> dict[str, Row]:
    return {row["id"]: row for row in rows}


def applicable(row: Row, event: Row) -> bool:
    if not event.get("time") or row["clock"] != event.get("clock"):
        return False
    start, end = extent(event)
    return datetime.fromisoformat(row["valid_from"]) <= start and end < datetime.fromisoformat(row["valid_to"])


def extent(event: Row) -> tuple[datetime, datetime]:
    return tuple(datetime.fromisoformat(event.get(k, event["time"])) for k in ("time", "end"))


def normalize(data: Row) -> Row:
    doc = _input_copy(data)
    syntax("input", doc)
    return _normalize_rows(doc)


def _input_copy(data: Row) -> Row:
    raw = encode(data)
    check(len(raw.encode()) <= 16_000_000, "input too large")
    return json.loads(raw)


def _normalize_checked(data: Row) -> Row:
    return _normalize_rows(_input_copy(data))


def _normalize_rows(doc: Row) -> Row:
    seen = set()
    for key in ("entities", "events", "facts", "assertions", "detections", "evidence"):
        rows = doc.setdefault(key, [])
        ids = index(rows)
        check(len(ids) == len(rows) and seen.isdisjoint(ids), "duplicate ID")
        seen.update(ids)
        rows.sort(key=lambda item: item["id"])
    for key in ("links", "vnext", "missing"):
        doc.setdefault(key, []).sort(key=encode)
    doc.setdefault("decisions", [])
    entities, events = index(doc["entities"]), index(doc["events"])
    check(sum(len(e["entities"]) for e in events.values()) <= 50000, "too many references")
    for e in events.values():
        refs = e["entities"]
        check(len(set(refs)) == len(refs) and set(refs) <= entities.keys(), "invalid entity references")
        refs.sort()
        if "session" in e:
            check(e["session"] in refs and entities[e["session"]]["type"] == "Session"
                  and entities[e["session"]]["source"] == e["source"], "invalid local session")
        check(("stream" in e) == ("sequence" in e), "incomplete local sequence")
        check("end" not in e or "time" in e, "missing event time")
        if "time" in e:
            start, end = extent(e)
            check(start <= end, "reversed interval")
    for row in doc["facts"] + doc["assertions"]:
        check(row["event"] in events, "missing event")
        check(datetime.fromisoformat(row["valid_from"]) < datetime.fromisoformat(row["valid_to"]), "invalid validity")
    for a in doc["assertions"]:
        check(a["entity"] in events[a["event"]]["entities"], "foreign assertion")
        check(datetime.fromisoformat(a["registered"]) <= datetime.fromisoformat(doc["as_of"]), "future assertion")
    assertions = index(doc["assertions"])
    last = {}
    for d in doc["decisions"]:
        key = d["assertion"]
        check(key in assertions, "missing assertion")
        stamp = datetime.fromisoformat(d["time"])
        check(datetime.fromisoformat(last.get(key, assertions[key]["registered"])) < stamp
              <= datetime.fromisoformat(doc["as_of"]), "stale decision")
        last[key] = d["time"]
    for d in doc["detections"]:
        check(not (set(d.get("supporting_evidence", [])) & set(d.get("contradictory_evidence", []))),
              "same evidence on both sides")
        check(d["observation_ref"] in events, "missing observation")
        check("score" not in d or "score_semantics" in d, "missing score semantics")
    return doc


def resolve(doc: Row) -> list[Row]:
    decisions = {d["assertion"]: d["action"] for d in doc["decisions"]}
    groups = defaultdict(list)
    for a in doc["assertions"]:
        groups[a["event"], a["entity"]].append(a)
    entities = index(doc["entities"])
    result = []
    for event in doc["events"]:
        for ref in event["entities"]:
            entity = entities[ref]
            active, excluded, strong = [], [], set()
            confirmed = False
            for a in groups[event["id"], ref]:
                action = decisions.get(a["id"])
                if action in ("reject", "revoke", "split") or not applicable(a, event):
                    excluded.append(a["id"])
                    continue
                # A canonical key is scoped by type, namespace and administrative boundary.
                target = "ce:" + digest([entity["type"], entity["namespace"], entity["scope"], a["target"]])
                active.append((a["id"], target))
                if a["basis"] == "inventory" and a["trust"] == "authoritative":
                    strong.add(target)
                    confirmed |= action == "confirm"
            targets = sorted({target for _, target in active})
            status = "UNRESOLVED"
            if len(strong) > 1:
                status = "CONFLICTING"
            elif len(targets) > 1:
                status = "AMBIGUOUS"
            elif strong:
                status = "EXACT" if confirmed else "STRONG"
            elif targets:
                status = "CANDIDATE"
            check(len(active) + len(excluded) <= 64, "too many identity claims")
            result.append(dict(event=event["id"], entity=ref, status=status, candidates=targets,
                               support=[i for i, _ in active], excluded=excluded, rule="inventory_v1"))
    return result


def resolve_entities(data: Row) -> list[Row]:
    return resolve(normalize(data))
