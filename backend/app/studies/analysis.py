"""Одно окно одного захвата. Доказательства vNext и кандидат дела C."""

from collections import Counter
from decimal import Decimal

from tools.incident_intelligence import analytical, cards
from tools.incident_intelligence.evidence import link_sessions
from tools.incident_intelligence.identity import check, digest
from tools.vnext import detection, telemetry
from tools.vnext.features import validate_feature_bundle
from tools.vnext.graph import build_interaction_graph, validate_interaction_graph

from .observations import extract_features, observe


VERSION = "zeek-window-1"
METHODS = {"D1": "D1 · HTTP, эвристика и прототипы vNext", "D2": "D2 · сетевая модель"}
DECISIONS = {"UNAVAILABLE_TELEMETRY": "MISSING_DATA", "PROCESSING_ERROR": "ERROR"}
REASONS = {
    "insufficient_evidence": "Недостаточно оснований для выбора гипотезы",
    "insufficient_telemetry": "Недостаточно телеметрии",
    "low_hypothesis_margin": "Близкие оценки конкурирующих гипотез",
    "excessive_prototype_distance": "Наблюдение далеко от известных прототипов",
    "detector_disagreement": "Методы расходятся в ведущей гипотезе",
}
ADDR = ("id.orig_h", "id.orig_p", "id.resp_h", "id.resp_p")


def _connection(event, conns):
    fields = event["fields"]
    uid = fields.get("uid")
    matches = conns.get(uid, [])
    if not uid or event.get("conn_count") != 1 or len(matches) != 1:
        return None
    conn = matches[0]
    row = conn["fields"]
    if any(fields.get(k) is None or fields[k] != row.get(k) for k in ADDR):
        return None
    proto = "tcp" if event["kind"] == "http" else fields.get("proto")
    if proto != row["proto"] or row.get("duration") is None:
        return None
    # Сравниваем в исходной точности метки, не полагаясь на порядок строк Zeek.
    age = Decimal(str(event["ts"])) - Decimal(str(conn["ts"]))
    if not 0 <= age <= Decimal(str(row["duration"])):
        return None
    return conn["id"]


def _reconstruct(events):
    conns = {}
    for e in events:
        if e["kind"] == "conn":
            conns.setdefault(e["fields"].get("uid"), []).append(e)
    links, http = [], []
    for e in events:
        if e["kind"] == "conn":
            continue
        conn = _connection(e, conns)
        links.append(dict(event_id=e["id"], connection_id=conn,
                          time_relation="OVERLAP_UNKNOWN" if conn else "UNKNOWN",
                          basis="sensor_uid_tuple_interval" if conn else "unresolved"))
        if e["kind"] == "http":
            f = e["fields"]
            boundary = None
            if f["method"] == "POST" and 200 <= (f.get("status_code") or 0) < 300:
                boundary = {"/login": "login", "/logout": "logout"}.get(f.get("uri"))
            scope = digest([e["sensor"], f["id.resp_h"], f.get("id.resp_p"), f.get("host")])
            http.append(dict(id=e["id"], scope=scope, connection=conn, depth=f.get("trans_depth"),
                             boundary=boundary))
    sessions = link_sessions(http)
    ordered = {}
    counts = Counter((e["connection"], e["depth"]) for e in http)
    for e in http:
        pair = (e["connection"], e["depth"])
        if pair[0] and pair[1] is not None and counts[pair] == 1:
            ordered[e["id"]] = pair
    groups = {r["group"] for r in sessions.values() if r["status"] == "HYPOTHESIS"}
    unknown = sum(not link["connection_id"] for link in links)
    summary = []
    if links:
        summary.append(f"Из {len(links)} прикладных записей с соединениями связаны {len(links) - unknown}. "
                       "Проверены захват, уникальность UID, адреса, порты, протокол и интервал.")
    if len(links) > unknown:
        summary.append("Метки связанных записей попадают в интервал соединения. "
                       "Без оценки погрешности часов строгий временной порядок неизвестен.")
    if http:
        summary.append(f"Групп между POST /login и /logout с ответами 2xx и непрерывным trans_depth — {len(groups)}. "
                       "Группа не подтверждает личность пользователя или его задачу.")
    if ordered:
        summary.append("Локальная последовательность HTTP задана номером trans_depth внутри соединения.")
    return links, sessions, ordered, summary, unknown


def _b_result(observation, detection_result, tcp):
    # D1 из ml/experiments/detection_b.native и b2832/evaluate.decision.
    # R0 повторяет D1 на тех же событиях. Не создаём второе подтверждение.
    bounds = observation["window"]
    key = f'{bounds["ordering_domain"]}/60s/{bounds["start"]}'
    methods = {"D2": dict(state="inapplicable", score=None,
                          reasons=["model_disabled"] if tcp else ["no_tcp", "model_disabled"])}
    if detection_result is not None:
        stage = detection_result["stages"]["suspiciousness"]
        reasons = list(detection_result["abstention"]["reasons"])
        if stage == "insufficient_evidence":
            reasons.append("insufficient_evidence")
        score = max((h["support_score"] for h in detection_result["hypotheses"]
                     if h["taxonomy_node_id"].startswith("malicious.")), default=0.0)
        state = "abstain" if reasons else {"suspicious": "positive", "benign_like": "negative"}[stage]
        methods["D1"] = dict(state=state, score=score, reasons=sorted(set(reasons)))
    return dict(id=key, observation_ref=observation["bundle_id"], methods=methods)


def _decision(http, groups, b_result, result):
    if not http:
        return "UNAVAILABLE_TELEMETRY", "В окне нет HTTP-запросов."
    if groups["http_behavior_v1"]["status"] != "AVAILABLE":
        return "ABSTAIN", "Для оценки нужны пути и коды ответа всех HTTP-запросов."
    if groups["temporal_v1"]["status"] != "AVAILABLE":
        return "ABSTAIN", "Нужны как минимум две разные временные отметки HTTP."
    if result is None:
        return "PROCESSING_ERROR", "Ошибка вычисления или проверки результата vNext."
    d1 = b_result["methods"]["D1"]
    if d1["state"] == "abstain":
        return "ABSTAIN", ". ".join(REASONS[r] for r in d1["reasons"]) + "."
    if d1["state"] == "negative":
        return "NEGATIVE", "Наблюдаемое поведение ближе к штатному. Это не исключает других рисков."
    stage = result["stages"]
    values = groups["http_behavior_v1"]["values"]
    if stage["specific_behavior"] == "malicious.reconnaissance.web_path_enumeration":
        errors = sum(e["fields"]["status_code"] >= 400 for e in http)
        return "POSITIVE", (f"Разных путей — {int(values['unique_paths'])} из {len(http)} запросов. "
                            f"Ответов с кодами 4xx или 5xx — {errors}. Требуется проверка.")
    return "POSITIVE", "Выявлен повторяющийся рисунок запросов. Назначение трафика не установлено."


def _project(method, decision, reason, b_result, observation, features, output, event_ids, missing, quality, limitations):
    """Переносим состояния в analytical_result_v1 без голосования и калибровки."""
    state = DECISIONS.get(decision, decision)
    applicable = "NOT_APPLICABLE" if state == "NOT_APPLICABLE" else "APPLICABLE"
    if state in {"MISSING_DATA", "ERROR"}:
        applicable = "UNKNOWN"
    evaluated = output is not None and state in {"NEGATIVE", "POSITIVE"}
    result = dict(
        schema_version="analytical_result_v1", observation_id=b_result["id"],
        detector_id=method, detector_version="v1" if output else "unavailable",
        configuration=VERSION, model_origin="vNext" if output else "not_loaded",
        feature_set=features["feature_bundle_id"], applicability=applicable, decision=state,
        score=b_result["methods"][method]["score"] if evaluated else None,
        semantics="EVIDENCE_STRENGTH" if evaluated else "UNKNOWN", calibration="UNKNOWN",
        threshold=None, coverage="NONE" if state == "MISSING_DATA" else quality,
        reasons=[reason], quality=quality, missing=missing, contradictions=[], limitations=limitations,
        evidence=event_ids, window={k: observation["window"][k] for k in ("start", "end")},
        checksums=dict(features=features["canonical_digest"], observation=observation["canonical_digest"],
                       output=output["canonical_digest"] if output else digest([method, decision, reason, event_ids])),
    )
    result["id"] = digest(result)
    signal = dict(id=result["id"], method=METHODS[method], decision=decision, reason=reason,
                  event_ids=event_ids, applicability=applicable, observation_id=result["observation_id"])
    return result, signal


def _support(http, result):
    ids = [e["id"] for e in http]
    if result["stages"]["specific_behavior"] != "malicious.reconnaissance.web_path_enumeration":
        return ids, []
    errors = [e["id"] for e in http if e["fields"]["status_code"] >= 400]
    if not errors:
        # Единственное основание на уровне строк — обращение к разным путям.
        return ids, []
    return errors, [e["id"] for e in http if e["fields"]["status_code"] < 400]


def _candidate(results, events, observation, features, explanation, links, ordered, title):
    # Один корень признаков — наблюдение, а не каждый детектор по отдельности.
    doc = analytical.candidate(results, grounds=title)["card"]["inputs"][0]
    oid = doc["case_id"]
    doc["as_of"] = observation["temporal_summary"]["ingest_time"]
    doc["events"][0].update(clock=events[0]["sensor"], source=events[0]["sensor"])
    feature_id = features["feature_bundle_id"]
    doc["evidence"] = [dict(id=feature_id, source=events[0]["sensor"], parents=[oid], kind="feature")]
    for item in doc["detections"]:
        if item["detector_id"] == "D2":
            del item["feature_bundle_ref"]
            continue
        item["feature_bundle_ref"] = feature_id
        if item["detector_id"] == "D1":
            top = explanation["hypothesis_explanations"][0]
            item["supporting_evidence"] = top["supporting_refs"]
            item["contradictory_evidence"] = top["contradicting_refs"]
            for ref in item["supporting_evidence"] + item["contradictory_evidence"]:
                doc["evidence"].append(dict(id=ref, source=events[0]["sensor"],
                                            parents=[feature_id], kind="inference"))
    entities = {}
    for e in events:
        refs = []
        for field in ("id.orig_h", "id.resp_h"):
            ip = e["fields"][field]
            key = "ent_" + digest([e["sensor"], "ip", ip])
            entities[key] = dict(id=key, source=e["sensor"], type="IPAddress", namespace=e["sensor"],
                                 scope=e["sensor"], kind="observed", value=ip)
            refs.append(key)
        event = dict(id=e["id"], source=e["source_id"], type=e["kind"], entities=sorted(set(refs)),
                     clock=e["sensor"], time=e["observed_at"], raw_digest=e["sha256"])
        if e["id"] in ordered:
            event["stream"], event["sequence"] = ordered[e["id"]]
        doc["events"].append(event)
        doc["links"].append(dict(left=oid, right=e["id"], basis=oid, type="POSSIBLY_RELATED"))
    doc["entities"] = list(entities.values())
    for link in links:
        if link["connection_id"]:
            doc["links"].append(dict(left=link["connection_id"], right=link["event_id"],
                                     basis=link["connection_id"], type="POSSIBLY_RELATED"))
    return cards.build_incident_candidate(doc)


def analyze_window(events: list[dict], sources: list[dict]) -> dict:
    if not 1 <= len(events) <= 500 or len({e["id"] for e in events}) != len(events):
        raise ValueError("Недопустимый размер окна или повтор события")
    events = sorted(events, key=lambda e: (e["ts"], e["id"]))
    records, obs = observe(events, sources)
    bounds = obs["window"]
    local_sources = [s for s in sources if s["sensor"] == bounds["ordering_domain"]]
    missing = sorted({"conn", "http", "dns"} - {s["kind"] for s in local_sources})
    corrupted = any(s["rejected"] for s in local_sources)
    quality = "PARTIAL" if corrupted or missing else "UNKNOWN"
    links, sessions, ordered, reconstruction, unresolved = _reconstruct(events)
    limits = [
        "Потери при захвате неизвестны. Время соединения относится к его началу.",
        "Общий порядок записей не доказан. Нулевой sequence в vNext означает отсутствие очередности.",
        "Оценки методов используют общие события. Эффективность обнаружения атак не доказана.",
    ]
    if corrupted:
        limits.append("Часть строк повреждена. Анализ использует только принятые записи.")
    if unresolved:
        limits.append("Для части транзакций нет однозначной связи с соединением в этом окне.")
    graph = build_interaction_graph([obs], [records])
    features = extract_features(obs, records, graph)
    groups = {g["group_id"]: g for g in features["groups"]}
    http = [e for e in events if e["kind"] == "http"]
    tcp = [e["id"] for e in events if e["kind"] == "conn" and e["fields"]["proto"] == "tcp"]
    result, explanation = None, None
    if http and all(groups[g]["status"] == "AVAILABLE" for g in ("temporal_v1", "http_behavior_v1")):
        try:
            result, explanation = detection.detect(features)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            # Состояние ошибки переносится в C явно. Диагностика не раскрывает содержимое записи.
            result, explanation = None, None
        else:
            graph = build_interaction_graph([obs], [records], [result])
    b_result = _b_result(obs, result, tcp)
    decision, reason = _decision(http, groups, b_result, result)
    d2, why = ("NOT_APPLICABLE", "Исследовательская модель D2 отключена. Загрузка моделей не поддерживается.")
    if "no_tcp" in b_result["methods"]["D2"]["reasons"]:
        d2, why = "UNAVAILABLE_TELEMETRY", "В окне нет записей TCP. Модель D2 отключена."
    pairs = [
        _project("D1", decision, reason, b_result, obs, features, result, [e["id"] for e in http],
                 missing, quality, limits),
        _project("D2", d2, why, b_result, obs, features, None, tcp, missing, quality, limits),
    ]
    results, signals = map(list, zip(*pairs))
    report = analytical.summarize(results)
    supporting, contradicting, candidate = [], [], None
    title = "Анализ сетевой активности"
    if decision == "POSITIVE":
        supporting, contradicting = _support(http, result)
        title = "Обращения к разным путям HTTP"
        if result["stages"]["specific_behavior"] == "malicious.reconnaissance.web_path_enumeration":
            if contradicting:
                reconstruction.append("Ответы 4xx и 5xx усиливают признак HTTP-ошибок. "
                                      "Остальные ответы снижают их долю.")
            elif not any(e["fields"]["status_code"] >= 400 for e in http):
                reconstruction.append("Различные пути поддерживают гипотезу, отсутствие HTTP-ошибок её ослабляет.")
        else:
            title = "Повторяющиеся HTTP-запросы"
        timed = [dict(e, observed_at=r["temporal"]["event_timestamp"]) for e, r in zip(events, records)]
        candidate = _candidate(results, timed, obs, features, explanation, links, ordered, title)
    event_ids = [e["id"] for e in events]
    window = dict(id=digest([VERSION, bounds, event_ids]), start=bounds["start"], end=bounds["end"],
                event_ids=event_ids, sensor=bounds["ordering_domain"], version=VERSION,
                normalized=records, observation=obs, features=features, graph=graph, detection=result,
                explanation=explanation, report=report, results=results, signals=signals,
                links=links, sessions=sessions, uncertain_links=unresolved, reconstruction=reconstruction,
                limitations=limits, supporting=supporting, contradicting=contradicting, title=title,
                risk="UNKNOWN", risk_reason="Данных о последствиях и критичности ресурсов нет.",
                candidate=candidate, b_result=b_result)
    validate_window(window, events)
    return window


def validate_window(value: dict, events: list[dict]) -> None:
    """Сверка при записи и после загрузки. Входные ссылки должны разрешаться в этом же исследовании."""
    try:
        _check_window(value, events)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Разорвана связь между исходными записями, результатом анализа и делом.") from exc


def _check_window(value, events):
    event_ids = [e["id"] for e in events]
    obs, records = value["observation"], value["normalized"]
    bounds = obs["window"]
    check(event_ids == value["event_ids"] and len(set(event_ids)) == len(event_ids), "event identity")
    check(value["id"] == digest([value["version"], bounds, event_ids])
          and value["start"] == bounds["start"] and value["end"] == bounds["end"]
          and value["sensor"] == bounds["ordering_domain"], "window")
    telemetry.validate_observation_bundle(obs, events=records)
    http, tcp = [], []
    for e, record in zip(events, records, strict=True):
        provenance = record["provenance"]
        raw = provenance["raw_evidence"]
        check(e["id"] == provenance["source_record_id"] and raw["record_offset"] == e["offset"]
              and raw["evidence_id"] == "raw_" + e["source_id"]
              and e["kind"] == record["source"]["source_component"], "source record")
        if e["kind"] == "http":
            http.append(dict(id=e["id"], fields=record["payload"]))
        elif e["kind"] == "conn" and record["payload"]["transport"] == "tcp":
            tcp.append(e["id"])
    features = validate_feature_bundle(value["features"])
    check(features["observation_ref"] == dict(bundle_id=obs["bundle_id"], canonical_digest=obs["canonical_digest"])
          and features["raw_evidence_refs"] == obs["raw_evidence_refs"], "feature source")
    graph = validate_interaction_graph(value["graph"])
    check(graph["source_observations"] == [obs["bundle_id"]], "graph source")
    result = value["detection"]
    if result is not None:
        detection.validate_explanation(value["explanation"], result)
        check(result["feature_bundle_ref"] == dict(feature_bundle_id=features["feature_bundle_id"],
                                                  canonical_digest=features["canonical_digest"]), "detection source")
        edges = [(e["source"], e["target"]) for e in graph["edges"] if e["edge_type"] == "SUPPORTED_BY"]
        check(edges == [(result["result_id"], obs["bundle_id"])], "graph evidence")
    check(value["b_result"] == _b_result(obs, result, tcp), "B method state")
    groups = {g["group_id"]: g for g in features["groups"]}
    decision, _ = _decision(http, groups, value["b_result"], result)
    check(value["signals"][0]["decision"] == decision, "D1 decision")
    if result:
        check(value["results"][0]["checksums"]["output"] == result["canonical_digest"], "vNext result")
    if decision in {"POSITIVE", "NEGATIVE"}:
        check(value["results"][0]["score"] == value["b_result"]["methods"]["D1"]["score"], "B score")
    check(value["report"] == analytical.summarize(value["results"]), "C report")
    refs = {"D1": [e["id"] for e in http], "D2": tcp}
    for row, signal, method in zip(value["results"], value["signals"], refs, strict=True):
        state = signal["decision"]
        check(signal["id"] == row["id"] and row["detector_id"] == method
              and row["observation_id"] == value["b_result"]["id"] == signal["observation_id"]
              and row["decision"] == DECISIONS.get(state, state)
              and row["reasons"] == [signal["reason"]]
              and row["checksums"]["observation"] == obs["canonical_digest"]
              and row["checksums"]["features"] == features["canonical_digest"]
              and row["evidence"] == signal["event_ids"] == refs[method], "C projection")
    check(value["signals"][1]["decision"] == ("NOT_APPLICABLE" if tcp else "UNAVAILABLE_TELEMETRY"), "D2")
    card = value["candidate"]
    check((card is not None) == (decision == "POSITIVE"), "candidate scope")
    if card is None:
        check(not value["supporting"] and not value["contradicting"], "spurious evidence")
        return
    check((value["supporting"], value["contradicting"]) == _support(http, result), "event evidence")
    cards.validate_incident(card)
    doc = card["inputs"][0]
    check(card["incident_id"] == "window." + digest(value["b_result"]["id"])
          and {e["id"] for e in doc["events"]} == {card["incident_id"], *event_ids}, "case scope")
    checksums = {row["id"]: row["checksums"]["output"] for row in value["results"]}
    check({d["id"]: d["provenance"] for d in doc["detections"]} == checksums, "case provenance")
    projected = {d["detector_id"]: d for d in doc["detections"]}["D1"]
    top = value["explanation"]["hypothesis_explanations"][0]
    check(projected["supporting_evidence"] == top["supporting_refs"]
          and projected["contradictory_evidence"] == top["contradicting_refs"]
          and projected["feature_bundle_ref"] == features["feature_bundle_id"], "case evidence")
