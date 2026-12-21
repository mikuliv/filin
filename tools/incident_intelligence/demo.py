"""Synthetic records only. No traffic, external files or real identities."""
from copy import deepcopy
from .cards import build_incident_candidate, review, validate_incident
from .identity import Row, check

NAMES = [
    "Штатный мониторинг", "Ошибка конфигурации аутентификации", "Необычная последовательность",
    "Конкурирующие объяснения", "Источник недоступен", "Неизвестный узел", "Повторное использование IP",
    "Общий адрес NAT", "Новый экземпляр сервиса", "Разные часы", "Порядок без причинности",
    "Возможная связь сервисов", "Конфликт детекторов", "Высокая оценка без подтверждения",
    "Отказ с сигналом аномалии", "Отзыв факта", "Разделение сущностей", "Поздняя запись",
    "Ручное отклонение", "Повторное открытие",
]


def stamp(minute: int) -> str:
    return f"2026-01-15T10:{minute:02}:00Z"


def entity(key: str, kind: str, value: str) -> Row:
    return dict(id=key, type=kind, source="sensor", kind="session" if kind=="Session" else "observed",
                namespace="demo", scope="lab", value=value)


def event(i: int) -> Row:
    return dict(id=f"e{i}", source="sensor", type="network.connection", entities=["node", "session"],
                time=stamp(i), clock="local", epsilon=0.1, session="session")


def assertion(key: str, ref: str, target: str, basis: str = "inventory") -> Row:
    return dict(id=key, entity="node", event=ref, source="registry", target=target, trust="authoritative",
                basis=basis, clock="local", valid_from=stamp(0), valid_to=stamp(20), registered=stamp(3))


def detection(key: str, signal: str) -> Row:
    return dict(id=key, observation_ref="e1", detector_id="method."+key, detector_version="1",
                provenance="synthetic", signal=signal, score=0.99, score_semantics="uncalibrated",
                telemetry_quality="partial", distribution_status="UNKNOWN", limitations=["Нет калибровки"])


def scenario(n: int) -> Row:
    check(1 <= n <= 20, "expected S01..S20")
    a,b = event(1),event(2)
    doc = dict(schema_version="case_v1", case_id=f"S{n:02}", as_of=stamp(5), events=[a,b],
               entities=[entity("node","Host","host-a"),entity("session","Session","session-1")],
               facts=[], detections=[], assertions=[])
    if n in (1,2,4,16):
        kind = "misconfiguration" if n==2 else "monitoring"
        doc["facts"].append(dict(id="f", event="e1", kind=kind, source="registry", trust="authoritative",
                                 valid_from=stamp(0), valid_to=stamp(20), clock="local"))
    if n==2:
        a.update(type="auth.attempt", description="Отказ входа после смены конфигурации")
    if n in (3,4,13,14,15):
        doc["detections"].append(detection("d1","unusual"))
    if n in (3,5,14):
        doc["missing"]=["application.log"]
    if n in (7,8,9,12,17):
        for e in (a,b):
            e.pop("session")
            e["entities"].remove("session")
        doc["entities"].pop()
    if n in (7,8):
        doc["entities"].append(entity("ip","IPAddress","192.0.2.4"))
        for e in (a,b):
            e["entities"].append("ip")
        if n==7:
            x,y = assertion("a","e1","old"),assertion("b","e2","new")
            x["valid_to"], y["valid_from"] = stamp(2),stamp(2)
            doc["assertions"]=[x,y]
        else:
            doc["assertions"]=[assertion("a","e1","device1","nat"),assertion("b","e1","device2","nat")]
    if n in (9,12):
        kind="ServiceInstance" if n==9 else "Service"
        doc["entities"]=[entity("node",kind,"api-1"),entity("other",kind,"api-2" if n==9 else "storage")]
        b["entities"]=["other"]
        if n==12:
            doc["links"]=[dict(left="e1",right="e2",type="POSSIBLY_RELATED",basis="e1")]
    if n==10:
        b["clock"]="other"
    if n==13:
        doc["detections"].append(detection("d2","routine"))
    if n==15:
        doc["detections"][0].update(signal="UNKNOWN",abstention_reason="outside_coverage",anomaly=4.2)
    if n==17:
        doc["assertions"]=[assertion("a","e1","host"),assertion("b","e2","host")]
    return doc


def demonstrate(n: int) -> tuple[Row, Row]:
    doc = scenario(n)
    card = build_incident_candidate(doc)
    if n in (19,20):
        for i, action in enumerate(["UNDER_REVIEW","DISMISSED","CLOSED","REOPENED"][:2 if n==19 else 4]):
            card = review(card, dict(actor="demo-reviewer",role="lead",revision=i+1,time=stamp(6+i),
                                     action=action,reason="Учебный пересмотр записи",refs=["e1"]))
    if n in (16,17,18,20):
        update = deepcopy(doc)
        update["as_of"] = stamp(12)
        if n==16:
            update["facts"][0]["revoked"]=True
        elif n==17:
            update["decisions"]=[dict(assertion="b",actor="demo-reviewer",action="split",
                                      time=stamp(9),reason="Ошибка реестра")]
        else:
            update["events"].append(dict(event(0),ingestion=stamp(10)))
        card = build_incident_candidate(update,card)
    validate_incident(card)
    g = card["reconstruction"]
    h = g["sequences"][0]["hypotheses"]
    r = [x for x in g["resolutions"] if x["entity"]=="node"]
    kinds = {x["type"] for x in g["relations"]}
    expected = {19:"DISMISSED",20:"REOPENED"}.get(n,"NEW")
    tests = [
        "f" in h[0]["support"], "f" in h[2]["support"], "d1" in h[1]["support"],
        "f" in h[1]["contradictions"], bool(doc.get("missing")), r[0]["status"]=="UNRESOLVED",
        len(r)==2 and r[0]["candidates"]!=r[1]["candidates"], r[0]["status"]=="AMBIGUOUS",
        len(g["sequences"])==2 and doc["entities"][0]["type"]=="ServiceInstance",
        "UNKNOWN" in kinds and "PRECEDES" not in kinds, "PRECEDES" in kinds,
        "POSSIBLY_RELATED" in kinds, card["analytical_support"]=="CONFLICTING",
        card["severity"]=="UNKNOWN" and card["confidence_type"]=="NOT_ASSESSED",
        "d1" in h[1]["abstentions"] and not h[1]["support"],
        not h[0]["support"] and len(card["inputs"])==2,
        len(r)==2 and r[1]["status"]=="UNRESOLVED" and r[0]["status"]=="STRONG",
        "e0" in g["roots"], len(card["history"])==2, "e0" in g["roots"] and len(card["history"])==4,
    ]
    check(tests[n-1] and card["review_status"]==expected and card["incident_status"]=="CANDIDATE"
          and "CAUSES" not in kinds and not g["attack"], f"failed S{n:02}")
    return card, dict(id=doc["case_id"], allowed=NAMES[n-1], expected_review=expected,
                      prohibited=["automatic confirmation","causation","automatic ATT&CK"],
                      limitations=card["limitations"], result="PASS")
