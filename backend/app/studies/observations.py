"""Проекция одной группы строк Zeek в действующие контракты vNext."""

from datetime import datetime, timezone
from math import floor
import re

from tools.vnext import features
from tools.vnext.contracts import canonical_digest
from tools.vnext.evidence import parse_time, to_iso
from tools.vnext.telemetry import with_digest


def _utc(ts):
    return to_iso(datetime.fromtimestamp(ts, timezone.utc))


def _endpoint(fields, side):
    endpoint = {"ip": fields[f"id.{side}_h"]}
    port = fields.get(f"id.{side}_p")
    if port is not None:
        endpoint["port"] = port
    return endpoint


def _payload(kind, fields):
    if kind == "conn":
        source, destination = _endpoint(fields, "orig"), _endpoint(fields, "resp")
        payload = dict(namespace="network.connection", source=source, destination=destination,
                       transport=fields["proto"])
        if fields.get("conn_state"):
            payload["connection_state"] = fields["conn_state"]
        # network.flow требует оба счётчика. Не достраиваем отсутствующее направление нулями.
        amounts = ("orig_bytes", "resp_bytes", "orig_pkts", "resp_pkts")
        if "port" in destination and all(fields.get(k) is not None for k in amounts):
            payload.update(namespace="network.flow", bytes=fields["orig_bytes"] + fields["resp_bytes"],
                           packets=fields["orig_pkts"] + fields["resp_pkts"])
            if fields.get("service"):
                payload["application_protocol"] = str(fields["service"])
        return payload
    if kind == "http":
        payload = dict(namespace="http.request", method=fields["method"])
        for src, dst in (("host", "host"), ("uri", "path"), ("status_code", "status_code"),
                         ("request_body_len", "request_bytes"), ("response_body_len", "response_bytes")):
            if fields.get(src) is not None:
                payload[dst] = fields[src]
        return payload
    payload = dict(namespace="dns.query", question_name=fields["query"])
    for src, dst in (("qtype", "question_type"), ("rcode", "response_code")):
        code = fields.get(src + "_name") or fields.get(src)
        if code is not None:
            payload[dst] = str(code).upper()
    if "response_code" in payload:
        code = payload["response_code"]
        payload["response_code"] = {"3": "NXDOMAIN", "0": "NOERROR"}.get(code, code)
    if fields.get("answers") is not None:
        payload["answers"] = fields["answers"]
    return payload


def _normalize(event, source):
    fields, kind = event["fields"], event["kind"]
    payload = _payload(kind, fields)
    sensor = event["sensor"]
    entities = []
    for side, role in (("orig", "source"), ("resp", "destination")):
        key = canonical_digest([sensor, "ip", fields[f"id.{side}_h"]])
        entities.append(dict(role=role, entity_type="ip", entity_id="ent_" + key))
    if kind != "dns" and fields.get("id.resp_p") is not None:
        transport = fields["proto"] if kind == "conn" else "tcp"
        key = canonical_digest([sensor, transport, _endpoint(fields, "resp")])
        entities.append(dict(role="target", entity_type="service", entity_id="ent_" + key))
    clock = dict(event_timestamp=_utc(event["ts"]), ingest_timestamp=to_iso(parse_time(source["imported_at"])),
                 ordering=dict(domain=sensor, sequence=0))
    # Наблюдается отметка начала соединения. Само соединение может пересекать границу окна.
    status, outcome = "unknown", "unknown"
    if kind == "conn":
        if fields.get("duration") is not None:
            clock["duration_ms"] = fields["duration"] * 1000
        status = fields.get("conn_state") or status
        if status == "SF":
            outcome = "success"
        elif status in {"REJ", "S0"}:
            outcome = "failure"
    elif kind == "http" and "status_code" in payload:
        status = str(payload["status_code"])
    elif kind == "dns":
        status = payload.get("response_code", status)
    core = dict(schema_version="normalized_security_event_v1", event_type=payload["namespace"],
                stage="normalized", entity_refs=entities, payload=payload, temporal=clock,
                source=dict(source_type="log", source_product="Zeek", source_component=kind,
                            collector="filin.offline", collector_version="1.0"),
                action=dict(name=payload["namespace"], status=status, outcome=outcome), enrichments=[])
    parsed = canonical_digest(fields)
    core["provenance"] = dict(
        source_record_id=event["id"],
        raw_evidence=dict(evidence_id="raw_" + source["id"], artifact_type="log", sha256=source["sha256"],
                          size_bytes=source["size"], locator="sources/" + source["id"], record_offset=event["offset"]),
        transformation_chain=[
            dict(stage="parsed", component="zeek", version="1", input_digest=source["sha256"], output_digest=parsed),
            dict(stage="normalized", component="filin.offline", version="1", input_digest=parsed,
                 output_digest=canonical_digest(core)),
        ],
    )
    return with_digest(core, id_field="event_id", id_prefix="evt")


def observe(events, sources):
    sensor = events[0]["sensor"]
    start = floor(events[0]["ts"] / 60) * 60
    by_id = {src["id"]: src for src in sources if src["sensor"] == sensor}
    records, positions, refs = [], set(), {}
    for e in events:
        src = by_id.get(e["source_id"])
        if (not src or e["sensor"] != sensor or e["kind"] not in {"conn", "http", "dns"}
                or e["kind"] != src["kind"] or e["sha256"] != src["sha256"]
                or not all(re.fullmatch("[a-f0-9]{64}", e[k]) for k in ("id", "source_id", "sensor", "sha256"))
                or e["ts"] != e["fields"]["ts"] or not start <= e["ts"] < start + 60
                or e["line"] < 1 or e["offset"] < 0):
            raise ValueError("Нарушена привязка события к источнику или окну")
        position = (src["id"], e["offset"])
        if position in positions:
            raise ValueError("Повторная ссылка на одну исходную запись")
        positions.add(position)
        records.append(_normalize(e, src))
        refs[src["id"]] = dict(evidence_id="raw_" + src["id"], sha256=src["sha256"])
    latest = max(parse_time(e["temporal"]["ingest_timestamp"]) for e in records)
    observation = dict(
        schema_version="observation_bundle_v1",
        window=dict(start=_utc(start), end=_utc(start + 60), ordering_domain=sensor),
        temporal_summary=dict(event_time=_utc(max(e["ts"] for e in events)), ingest_time=to_iso(latest)),
        aggregation=dict(method="start_time_half_open_60s", builder="filin.offline", builder_version="1",
                         causal=False, event_count=len(events)),
        event_refs=[dict(event_id=e["event_id"], canonical_digest=e["canonical_digest"]) for e in records],
        entity_refs=sorted({ref["entity_id"] for e in records for ref in e["entity_refs"]}),
        raw_evidence_refs=list(refs.values()), telemetry_capability_refs=sorted({e["event_type"] for e in records}),
        feature_generation_refs=[], correlation_context=dict(correlation_keys=[sensor], parent_bundle_refs=[]),
        ground_truth_included=False,
    )
    return records, with_digest(observation, id_field="bundle_id", id_prefix="obs")


def _missing(group, names, reason, *, group_incomplete=False):
    for name in names.split():
        if name in group["values"]:
            del group["values"][name]
            group["missing_data"].append(dict(feature_name=name, status="INSUFFICIENT_DATA", reason=reason))
    if group_incomplete:
        group["status"] = "INSUFFICIENT_DATA"


def extract_features(observation, records, graph):
    """Исключаем значения, которые провайдер может вычислять только на полных снимках."""
    bundle = features.build_feature_bundle(observation, records, interaction_graph=graph)
    groups = {g["group_id"]: g for g in bundle["groups"]}
    http = groups["http_behavior_v1"]
    dns = groups["dns_v1"]
    network = groups["network_context_v1"]
    temporal = groups["temporal_v1"]
    interactions = groups["interaction_graph_v1"]
    for group in (http, dns, temporal):
        if group["status"] not in {"AVAILABLE", "INSUFFICIENT_DATA"}:
            continue
        refs = set(group["provenance"]["event_refs"])
        times = {e["temporal"]["event_timestamp"] for e in records if e["event_id"] in refs}
        if group is temporal:
            if len(times) < 2:
                _missing(group, " ".join(n for n in group["values"] if n not in {
                    "active_window_duration_ms", "inter_arrival_count"}), "Нет измеримого интервала.",
                    group_incomplete=True)
            elif not any(e["event_type"] == "network.flow" and e["event_id"] in refs for e in records):
                _missing(group, "connection_rate", "Интервалы рассчитаны по прикладным событиям.")
        elif len(times) < 2:
            _missing(group, "request_rate query_rate", "Нет измеримого интервала.")
    if http["status"] == "AVAILABLE":
        payloads = [e["payload"] for e in records if e["event_type"] == "http.request"]
        for field, names in (
            ("path", "unique_paths path_fanout repeated_path_ratio mean_path_depth"),
            ("status_code", "status_2xx_share status_4xx_share status_5xx_share error_ratio"),
            ("host", "unique_hosts"), ("request_bytes", "mean_request_bytes"),
            ("response_bytes", "mean_response_bytes"),
        ):
            if any(row.get(field) in ("", None) for row in payloads):
                _missing(http, names, f"Неполное поле HTTP {field}.", group_incomplete=field in {"path", "status_code"})
        _missing(http, "session_concentration", "Принадлежность к сессии не доказана.")
    if dns["status"] == "AVAILABLE":
        payloads = [e["payload"] for e in records if e["event_type"] == "dns.query"]
        for field, name in (("response_code", "nxdomain_ratio"), ("answers", "mean_answer_count"),
                            ("question_type", "query_type_diversity")):
            if any(row.get(field) in ("", None) for row in payloads):
                _missing(dns, name, f"Неполное поле DNS {field}.")
    if network["status"] == "AVAILABLE":
        _missing(network, "new_target_ratio cross_window_recurrence historical_target_overlap",
                 "Нет истории за пределами окна.")
        if any(e["action"]["outcome"] == "unknown" for e in records if e["event_type"] == "network.flow"):
            _missing(network, "connection_success_ratio failed_connection_ratio", "Неизвестен исход соединения.")
    _missing(interactions, "degree_change temporal_edge_recurrence", "Нет предыдущего графа.")
    _missing(interactions, "account_host_fan_out host_account_fan_in", "Нет событий аутентификации.")
    if not any(e["edge_type"] == "ACCESSED_SERVICE" for e in graph["edges"]):
        _missing(interactions, "service_concentration", "Нет связей с сервисами.")
    bundle["missing_groups"] = []
    for group in bundle["groups"]:
        if group["status"] != "AVAILABLE":
            bundle["missing_groups"].append(dict(group_id=group["group_id"], status=group["status"],
                                                 reason=group["missing_data"][-1]["reason"]))
    bundle["groups"] = [with_digest(group) for group in bundle["groups"]]
    result = with_digest(bundle, id_field="feature_bundle_id", id_prefix="feature_bundle")
    return features.validate_feature_bundle(result)
