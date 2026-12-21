"""Синтетические журналы для проверки перехода vNext → аналитический результат → дело C."""

from hashlib import sha256

import pytest

from backend.app.studies.analysis import analyze_window
from tools.incident_intelligence import analytical, cards
from tools.vnext import detection, features, graph, telemetry


def key(value):
    return sha256(value.encode()).hexdigest()


START = 1700000040
PEERS = {"uid": "Cdemo", "id.orig_h": "192.0.2.1", "id.orig_p": 52000,
         "id.resp_h": "192.0.2.2", "id.resp_p": 80}


def window():
    rows = [("conn", dict(PEERS, ts=START, duration=45, proto="tcp", conn_state="SF",
                          orig_bytes=100, resp_bytes=180, orig_pkts=7, resp_pkts=6))]
    for depth, delta in enumerate((.1, 1, 2, 40), 1):
        rows.append(("http", dict(PEERS, ts=START + delta, method="GET", host="test.invalid",
                                  trans_depth=depth, uri=f"/page{depth}", request_body_len=0,
                                  response_body_len=42, status_code=404 if depth < 4 else 200)))
    rows.append(("dns", dict(PEERS, uid="Cdns", ts=START + 1, query="test.invalid", rcode=3)))
    sources = [dict(id=key(kind), kind=kind, sensor=key("capture"), size=2000,
                    accepted=sum(k == kind for k, _ in rows), rejected=0, sha256=key(kind + ".log"),
                    imported_at="2025-01-01T10:00:00Z") for kind in ("conn", "http", "dns")]
    events = [dict(id=key(str(i)), source_id=key(k), kind=k, fields=fields, line=i + 1,
                   offset=i, sha256=key(k + ".log"), sensor=key("capture"), ts=fields["ts"],
                   conn_count=1 if k != "dns" else 0) for i, (k, fields) in enumerate(rows)]
    return events, sources


def test_actual_vnext_results_reach_c_and_replay():
    events, sources = window()
    result = analyze_window(events, sources)
    assert result["signals"][0]["decision"] == "POSITIVE"
    assert result["signals"][1]["decision"] == "NOT_APPLICABLE"
    assert result["risk"] == "UNKNOWN"
    assert set(result["supporting"]) <= {e["id"] for e in events if e["kind"] == "http"}
    assert result["supporting"]
    telemetry.validate_observation_bundle(result["observation"], events=result["normalized"])
    graph.validate_interaction_graph(result["graph"])
    features.validate_feature_bundle(result["features"])
    detection.validate_explanation(result["explanation"], result["detection"])
    card = result["candidate"]
    cards.validate_incident(card)
    assert card["incident_status"] == "CANDIDATE"
    assert card["review_status"] == "NEW"
    assert analytical.summarize(result["results"])["category"] == "REVIEW"
    doc = card["inputs"][0]
    assert {d["id"] for d in doc["detections"]} == {s["id"] for s in result["signals"]}
    assert {e["id"] for e in events} <= {e["id"] for e in doc["events"]}
    assert result["results"][0]["checksums"]["output"] == result["detection"]["canonical_digest"]


@pytest.mark.parametrize("kind", ["conn", "http", "dns"])
def test_one_event_is_not_a_negative_or_a_positive(kind):
    events, sources = window()
    event = next(e for e in events if e["kind"] == kind)
    source = next(s for s in sources if s["kind"] == kind)
    for field in ("uid", "id.orig_p", "id.resp_p", "duration", "orig_pkts", "status_code", "uri"):
        event["fields"].pop(field, None)
    event["fields"]["id.orig_h"] = "2001:db8::1"
    result = analyze_window([event], [source])
    assert not result["candidate"]
    assert {s["decision"] for s in result["signals"]} <= {"ABSTAIN", "UNAVAILABLE_TELEMETRY", "NOT_APPLICABLE"}
    assert result["report"]["category"] == "INSUFFICIENT_DATA"
    assert all(r["score"] is None for r in result["results"])
    groups = {g["group_id"]: g for g in result["features"]["groups"]}
    assert len(groups["legacy_network_v2"]["ordered_feature_names"]) == 51
    assert groups["legacy_network_v2"]["status"] == "UNSUPPORTED"
    if kind == "http":
        assert "error_ratio" not in groups["http_behavior_v1"]["values"]
        assert "request_rate" not in groups["http_behavior_v1"]["values"]
    if kind == "conn":
        assert result["normalized"][0]["event_type"] == "network.connection"
        assert "bytes" not in result["normalized"][0]["payload"]
    if kind == "dns":
        values = groups["dns_v1"]["values"]
        assert values["nxdomain_ratio"] == 1
        assert "mean_answer_count" not in values and "query_rate" not in values


def test_http_only_is_supported_and_d2_cannot_run():
    events, sources = window()
    sources[1]["rejected"] = 2
    result = analyze_window(events[1:5], [sources[1]])
    assert result["signals"][0]["decision"] == "POSITIVE"
    assert result["results"][0]["coverage"] == "PARTIAL"
    assert result["signals"][1]["decision"] == "UNAVAILABLE_TELEMETRY"
    assert "TCP" in result["signals"][1]["reason"]
    assert result["results"][1]["decision"] == "MISSING_DATA"
    assert set(result["supporting"]) == {e["id"] for e in events[1:4]}
    assert result["contradicting"] == [events[4]["id"]]
    assert result["uncertain_links"] == 4


def test_missing_status_or_equal_timestamps_abstain_without_fabricated_rates():
    events, sources = window()
    events[2]["fields"]["status_code"] = None
    outcome = analyze_window(events, sources)
    assert outcome["signals"][0]["decision"] == "ABSTAIN"
    assert not outcome["candidate"]
    events[2]["fields"]["status_code"] = 404
    for event in events[1:5]:
        event["ts"] = event["fields"]["ts"] = START + 2
    outcome = analyze_window(events, sources)
    assert outcome["signals"][0]["decision"] == "ABSTAIN"
    assert not outcome["candidate"]
    assert all("event_rate" not in g["values"] for g in outcome["features"]["groups"])


@pytest.mark.parametrize("change", ["sensor", "sha256", "source", "offset", "timestamp", "window", "duplicate"])
def test_reject_foreign_references_and_reuse(change):
    events, sources = window()
    e = events[1]
    if change == "sensor":
        e["sensor"] = key("other")
    elif change == "sha256":
        e["sha256"] = key("other")
    elif change == "source":
        e["source_id"] = sources[0]["id"]
    elif change == "offset":
        e["offset"] = events[2]["offset"]
    elif change == "timestamp":
        e["ts"] = START + 1
    elif change == "window":
        e["ts"] = e["fields"]["ts"] = START + 60
    elif change == "duplicate":
        events.append(e)
    with pytest.raises(ValueError):
        analyze_window(events, sources)


def test_order_independent_snapshot_and_untrusted_wall_clock():
    events, sources = window()
    first = analyze_window(events, sources)
    second = analyze_window(events[::-1], sources[::-1])
    assert first == second
    graph = first["candidate"]["reconstruction"]
    strict = [edge for edge in graph["relations"] if edge["type"] == "PRECEDES"]
    assert len(strict) == 3 and all(edge["basis"].startswith("local:") for edge in strict)
    assert all(row["status"] == "UNKNOWN" for row in first["sessions"].values())


@pytest.mark.parametrize("problem", [None, "gap", "duplicate", "ported", "ambiguous_uid", "expired", "missing_end"])
def test_c5_hypothesis_requires_unique_flow_and_unbroken_depth(problem):
    events, sources = window()
    for i, path in [(1, "/login"), (4, "/logout")]:
        events[i]["fields"].update(method="POST", uri=path, status_code=200)
    if problem == "gap":
        events[2]["fields"]["trans_depth"] = 10
    elif problem == "duplicate":
        events[3]["fields"]["trans_depth"] = 2
    elif problem == "ported":
        events[2]["fields"]["id.orig_p"] += 1
    elif problem == "ambiguous_uid":
        for event in events:
            event["conn_count"] = 2
    elif problem == "expired":
        events[0]["fields"]["duration"] = 3
    elif problem == "missing_end":
        del events[0]["fields"]["duration"]
    outcome = analyze_window(events, sources)
    status = "UNKNOWN" if problem else "HYPOTHESIS"
    assert {row["status"] for row in outcome["sessions"].values()} == {status}
    assert outcome["uncertain_links"] == {"ported": 2, "ambiguous_uid": 5, "expired": 2, "missing_end": 5}.get(problem, 1)


def test_processing_failure_is_not_safe_or_positive(monkeypatch):
    def fail(_):
        raise ValueError("untrusted diagnostic")

    events, sources = window()
    monkeypatch.setattr(detection, "detect", fail)
    result = analyze_window(events, sources)
    assert result["signals"][0]["decision"] == "PROCESSING_ERROR"
    assert result["results"][0]["decision"] == "ERROR"
    assert result["candidate"] is None
    assert "untrusted diagnostic" not in repr(result)


def test_b32_projection_preserves_opaque_key_and_does_not_count_r0_twice():
    events, sources = window()
    result = analyze_window(events, sources)
    original = result["b_result"]
    d1 = result["results"][0]
    assert set(original["methods"]) == {"D1", "D2"}
    assert original["methods"]["D1"]["state"] == "positive"
    assert d1["detector_id"] == "D1" and d1["decision"] == "POSITIVE"
    assert d1["score"] == original["methods"]["D1"]["score"]
    assert d1["observation_id"] == original["id"] and "/" in original["id"]
    assert result["candidate"]["incident_id"] == "window." + analytical.digest(original["id"])
    assert original["observation_ref"] == result["observation"]["bundle_id"]


@pytest.mark.parametrize("damage", ["event", "projection", "b_state", "evidence", "feature", "candidate"])
def test_verify_rejects_cross_layer_reference_damage(damage):
    from backend.app.studies.analysis import validate_window

    events, sources = window()
    window_data = analyze_window(events, sources)
    brief = [dict(id=e["id"], kind=e["kind"], offset=e["offset"], source_id=e["source_id"])
             for e in sorted(events, key=lambda e: (e["ts"], e["id"]))]
    validate_window(window_data, brief)
    if damage == "event":
        brief[1]["offset"] += 1
    elif damage == "projection":
        window_data["signals"][0]["decision"] = "NEGATIVE"
    elif damage == "b_state":
        window_data["b_result"]["methods"]["D1"]["state"] = "negative"
    elif damage == "evidence":
        window_data["supporting"] = [events[0]["id"]]
    elif damage == "feature":
        window_data["features"]["observation_ref"]["bundle_id"] = "obs_" + key("other")
    elif damage == "candidate":
        window_data["candidate"]["inputs"][0]["detections"][0]["provenance"] = key("other")
    with pytest.raises(ValueError):
        validate_window(window_data, brief)


@pytest.mark.parametrize(("paths", "expected"), [
    (("/status", "/health", "/status"), "NEGATIVE"),
    (("/status", "/status", "/status"), "ABSTAIN"),
])
def test_b32_negative_and_abstention_are_distinct(paths, expected):
    events, sources = window()
    for i, path in enumerate(paths, 1):
        events[i]["ts"] = START + i
        events[i]["fields"].update(ts=START + i, status_code=200, uri=path)
    outcome = analyze_window(events[:4], sources)
    d1 = outcome["results"][0]
    assert d1["decision"] == expected
    assert (d1["score"] is None) == (expected == "ABSTAIN")
    assert outcome["b_result"]["methods"]["D1"]["state"] == expected.lower()
    assert outcome["candidate"] is None


def test_overlapping_intervals_are_not_strict_clock_order():
    events, sources = window()
    data = analyze_window(events, sources)
    assert data["normalized"][0]["temporal"]["duration_ms"] == 45000
    assert {link["time_relation"] for link in data["links"] if link["connection_id"]} == {"OVERLAP_UNKNOWN"}
    assert all(link["time_relation"] == "UNKNOWN" for link in data["links"] if not link["connection_id"])


def test_swapped_sides_are_rejected_even_when_all_ids_resolve():
    from backend.app.studies.analysis import validate_window

    events, sources = window()
    value = analyze_window(events, sources)
    value["supporting"], value["contradicting"] = value["contradicting"], value["supporting"]
    with pytest.raises(ValueError):
        validate_window(value, sorted(events, key=lambda e: (e["ts"], e["id"])))
