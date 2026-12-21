"""Replayable case revisions and explicit local review."""
from datetime import datetime
from .evidence import bound_source
from copy import deepcopy

from .identity import Row, applicable, check, digest, encode, extent, index, syntax, normalize, _normalize_checked
from .reconstruction import analyze

TRANSITIONS = {
    "NEW": {"UNDER_REVIEW", "NEEDS_INFORMATION"},
    "UNDER_REVIEW": {"NEEDS_INFORMATION", "CONFIRMED", "DISMISSED"},
    "NEEDS_INFORMATION": {"UNDER_REVIEW"},
    "CONFIRMED": {"RESOLVED", "REOPENED"},
    "DISMISSED": {"CLOSED", "REOPENED"},
    "RESOLVED": {"CLOSED", "REOPENED"},
    "CLOSED": {"REOPENED"},
    "REOPENED": {"UNDER_REVIEW", "NEEDS_INFORMATION"},
}


def assess(doc: Row, graph: Row) -> Row:
    events = index(doc["events"])
    facts = [f for f in doc["facts"] if not f.get("revoked") and f["trust"] == "authoritative"
             and applicable(f, events[f["event"]])]
    impact = [f["id"] for f in facts if f["kind"] == "impact"]
    critical = [f["id"] for f in facts if f["kind"] == "critical_asset"]
    conflict = [s["events"][0] for s in graph["sequences"]
                if s["hypotheses"][1]["support"] and s["hypotheses"][1]["contradictions"]]
    disputed = [r["entity"] for r in graph["resolutions"] if r["status"] in ("CONFLICTING", "AMBIGUOUS")]
    return dict(impact=impact, critical=critical, conflict=conflict, disputed=disputed,
                severity_reason="OBSERVED_IMPACT" if impact else "IMPACT_UNKNOWN",
                severity_text="Источник сообщает о воздействии" if impact else "Последствия не установлены",
                priority_reason="IMPACT_OR_CRITICAL_ASSET" if impact or critical else
                "CONFLICT" if conflict or disputed else "URGENCY_UNKNOWN",
                priority_text="Проверить воздействие или критичный ресурс" if impact or critical else
                "Сверить расхождения" if conflict or disputed else "Нет данных о срочности")


def advice(doc: Row, graph: Row, policy: Row) -> list:
    checks = [("logs", "Непроверенные первичные данные", "Сверить журналы", "Исходные записи", "Полнота наблюдений")]
    if any(r["status"] not in ("EXACT", "STRONG") for r in graph["resolutions"]):
        checks.append(("identity", "Спорная принадлежность", "Уточнить владельца", "Реестр активов", "Привязка на момент события"))
    if any(e["status"] == "UNCERTAIN" for e in graph["relations"]):
        checks.append(("clock", "Неясный порядок", "Проверить синхронизацию", "Журнал часов", "Граница ошибки"))
    if policy["conflict"] or policy["disputed"]:
        checks.append(("conflict", "Расхождение источников", "Сверить основания", "Версии и журналы", "Причина расхождения"))
    if any(d.get("abstention_reason") for d in doc["detections"]):
        checks.append(("coverage", "Отказ метода", "Уточнить применимость", "Политика покрытия", "Область действия метода"))
    return [dict(id=k, reason=r, purpose=p, data=d, expected=e, priority="HIGH" if k == "conflict" else "NORMAL",
                 limitations="Только ручная проверка") for k, r, p, d, e in checks]


def compose(inputs: list, history: list, status: str, updated: str) -> Row:
    doc = inputs[-1]
    graph = analyze(doc)
    policy = assess(doc, graph)
    events = doc["events"]
    spans = [extent(e) for e in events if "time" in e]
    comparable = len(spans) == len(events) and len({e.get("clock") for e in events}) == 1 and "clock" in events[0]
    bounds = [min(s[0] for s in spans).isoformat(), max(s[1] for s in spans).isoformat()] if comparable else []
    support = [s["hypotheses"][1]["support"] for s in graph["sequences"]]
    limits = ["Порядок строк не доказывает причинность", "Контрольная сумма не удостоверяет источник"]
    if not bounds:
        limits.append("Нет общей временной шкалы")
    if doc["missing"]:
        limits.append("Неполная телеметрия")
    if any(len(s["hypotheses"][1]["support"]) > 1 for s in graph["sequences"]):
        limits.append("Несколько оценок могут происходить из одной записи. Независимость не установлена")
    if graph["imports"]:
        limits.append("Внешние выводы сохраняют область действия vNext. Барьер захвата офлайн не подтверждается")
    card = dict(schema_version="incident_card_v1", algorithm="C1-C3.1", incident_id=doc["case_id"],
                revision=len(inputs)+len(history), created_at=inputs[0]["as_of"], updated_at=updated,
                observation_time_range=bounds, title="Проверка сетевой активности",
                summary=f"Наблюдений — {len(events)}. Отдельных последовательностей — {len(support)}. "
                        f"Расхождений по последовательностям — {len(policy['conflict'])}.",
                incident_status="CANDIDATE", review_status=status, category="UNKNOWN",
                severity="HIGH" if policy["impact"] else "UNKNOWN",
                priority="HIGH" if policy["impact"] or policy["critical"] else
                "NORMAL" if policy["conflict"] or policy["disputed"] else "UNKNOWN",
                confidence_type="NOT_ASSESSED", analytical_support="CONFLICTING" if policy["conflict"]
                else "INDICATIVE" if any(support) else "UNKNOWN",
                affected_entities=doc["entities"], source_references=sorted({x["source"] for k in
                ("events", "entities", "assertions", "facts", "evidence") for x in doc[k]}),
                limitations=limits, reconstruction=graph, recommendations=advice(doc, graph, policy),
                history=history, inputs=inputs, policy=policy,
                consequences=dict(observed=policy["impact"], possible="UNKNOWN", risk="NOT_ASSESSED"))
    card["digest"] = digest(card)
    check(card["revision"] <= 128 and len(encode(card).encode()) <= min(48000000, 160000000 // card["revision"]), "revision budget")
    return card


def build_incident_candidate(data: Row, previous: Row | None = None) -> Row:
    doc = normalize(data)
    if previous is None:
        return compose([doc], [], "NEW", doc["as_of"])
    validate_incident(previous)
    if previous["inputs"][-1] == doc:
        return deepcopy(previous)
    return _append_normalized(previous, doc)


def _append_normalized(previous: Row, doc: Row) -> Row:
    check(previous["inputs"][-1] != doc, "duplicate snapshot")
    check(previous["incident_id"] == doc["case_id"], "different case")
    check(previous["review_status"] not in ("CLOSED", "CONFIRMED", "DISMISSED", "RESOLVED"), "reopen first")
    check(datetime.fromisoformat(doc["as_of"]) > datetime.fromisoformat(previous["updated_at"]), "stale update")
    check(len(previous["inputs"]) < 64, "snapshot limit")
    return compose(deepcopy(previous["inputs"]) + [doc], deepcopy(previous["history"]),
                   previous["review_status"], doc["as_of"])


def transition(card: Row, decision: Row) -> Row:
    syntax("review", decision)
    target = decision["action"]
    check(decision["revision"] == card["revision"], "stale revision")
    check(target in TRANSITIONS[card["review_status"]], "invalid transition")
    check(target not in ("CONFIRMED", "CLOSED", "REOPENED") or decision["role"] == "lead", "lead required")
    check(datetime.fromisoformat(decision["time"]) > datetime.fromisoformat(card["updated_at"]), "stale decision")
    check(set(decision["refs"]) <= card["reconstruction"]["dependencies"].keys(), "missing grounds")
    check(len(card["history"]) < 10000, "history limit")
    record = dict(deepcopy(decision), previous=card["review_status"])
    return compose(card["inputs"], card["history"] + [record], target, decision["time"])


def review(card: Row, decision: Row) -> Row:
    validate_incident(card)
    return transition(deepcopy(card), decision)


def validate_incident(card: Row) -> None:
    # Каждый снимок уже проверен схемой input внутри card. Семантика проверяется при воспроизведении.
    syntax("card", card)
    check(card["inputs"] and card["revision"] == len(card["inputs"]) + len(card["history"]), "invalid revision")
    check(card["revision"] <= 128 and len(encode(card).encode()) * card["revision"] <= 160000000, "replay budget")
    # Replay immutable input snapshots and decisions in revision order.
    updates = (_normalize_checked(doc) for doc in card["inputs"])
    first = next(updates)
    expected = compose([first], [], "NEW", first["as_of"])
    for d in card["history"]:
        while expected["revision"] < d["revision"]:
            update = next(updates, None)
            check(update is not None, "missing snapshot")
            expected = _append_normalized(expected, update)
        expected = transition(expected, {k:v for k,v in d.items() if k != "previous"})
    for doc in updates:
        expected = _append_normalized(expected, doc)
    check(encode(card) == encode(expected), "inconsistent incident")


def verify_evidence(card: Row, artifacts: dict[str, bytes] | None = None) -> str:
    try:
        validate_incident(card)
    except (ValueError, TypeError, KeyError, OverflowError):
        return "INCONSISTENT"
    doc = card["inputs"][-1]
    matched = 0
    for event in doc["events"]:
        raw = (artifacts or {}).get(event["id"])
        if raw is not None and "raw_digest" in event:
            if bound_source(raw, event["raw_digest"]) != "VERIFIED":
                return "INCONSISTENT"
            matched += 1
    if not matched:
        return "MISSING_SOURCE"
    if matched != len(doc["events"]) or doc["missing"] or doc["vnext"]:
        return "PARTIALLY_VERIFIED"
    return "VERIFIED"
