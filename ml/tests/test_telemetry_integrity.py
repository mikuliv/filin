import json
import pytest

from lab.sensor.zeek_log_parser import parse_zeek_log
from collectors.zeek_collector.parser import parse_conn
from ml.features.network_sensor_v4 import aggregate_network_sensor_v4
from ml.experiments.v0_3_15_4.feature_v2 import AssetState, extract


@pytest.mark.parametrize("eol", ["\r\n", "\n"])
@pytest.mark.parametrize("tail", ["", "\n", "\n  \n"])
def test_empty_lines(tmp_path, eol, tail):
    path = tmp_path / "events.jsonl"
    path.write_bytes((eol.join([" ", '{"ts":1}', "", "   ", '{"ts":2}']) + tail).encode())
    assert parse_zeek_log(path) == [{"ts": 1}, {"ts": 2}]


@pytest.mark.parametrize("bad", ["{}\n\n{bad}\n{}", "#fields\tx\ty\n1", "[]", "garbage\n{}"])
def test_bad_row(tmp_path, bad):
    log = tmp_path / "conn.log"
    log.write_text(bad)
    with pytest.raises(ValueError, match="line"):
        parse_zeek_log(log)


@pytest.mark.parametrize("code", [0, "0", "NOERROR"])
def test_bytes_http_dns(code):
    def event(kind, **row):
        return dict(correlation_status="assigned", sensor_log_type=kind, raw=row)

    values = aggregate_network_sensor_v4([
        event("conn", orig_bytes=5, resp_bytes=9),
        event("dns", rcode=code),
        *(event("http", status_code=x) for x in [399, 400, 499, 500, 599]),
    ])
    assert values["dns_success_count"] == 1
    assert values["total_bytes"] == 14
    assert values["http_error_rate"] == .8
    assert values["http_4xx_count"] == values["http_5xx_count"] == 2


def test_window_duration_and_protocol(tmp_path):
    (tmp_path / "conn.log").write_text("\n".join(json.dumps(dict(ts=i, proto=p)) for i, p in enumerate(["icmp", "udp", "tcp"])))
    for duration in [0, -1, float("nan")]:
        with pytest.raises(ValueError, match="duration"):
            extract(tmp_path, AssetState(4), "run", window_duration_seconds=duration)
    v, meta = extract(tmp_path, AssetState(4), "run", window_duration_seconds=2)
    assert v["tcp_flow_share"] == v["udp_flow_share"] == pytest.approx(1/3)
    assert v["flows_per_second"] == 1.5
    assert meta["sources"]["http"] == "MISSING_SOURCE"
    (tmp_path / "http.log").write_text("")
    _, meta = extract(tmp_path, AssetState(4), "run", window_duration_seconds=2)
    assert meta["sources"]["http"] == "NO_EVENTS"


def test_split_preserves_missing_source_and_empty_window(tmp_path):
    from ml.experiments.v0_3_15_4.run_campaign import _split_zeek_logs

    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "conn.log").write_text('{"ts":10,"proto":"tcp"}\n{"ts":12,"proto":"tcp"}\n')
    (batch / "http.log").write_text('{"ts":12,"method":"GET","status_code":200}\n')
    output = tmp_path / "windows"
    _split_zeek_logs(batch, output, base=10, window_count=2)
    for index, expected in enumerate(("NO_EVENTS", "OBSERVED")):
        window = output / f"window_{index:03d}"
        _, meta = extract(window, AssetState(4), "run", window_duration_seconds=2)
        assert meta["sources"] == {"conn": "OBSERVED", "http": expected, "dns": "MISSING_SOURCE"}
        assert not (window / "dns.log").exists()


def test_split_rejects_stale_logs_before_writing(tmp_path):
    from ml.experiments.v0_3_15_4.run_campaign import _split_zeek_logs

    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "conn.log").write_text('{"ts":10}\n')
    output = tmp_path / "windows"
    stale = output / "window_001" / "dns.log"
    stale.parent.mkdir(parents=True)
    stale.write_text("previous")
    with pytest.raises(RuntimeError, match="stale_zeek_logs"):
        _split_zeek_logs(batch, output, base=10, window_count=2)
    assert stale.read_text() == "previous"
    assert not (output / "window_000").exists()


def test_diagnostics_do_not_certify_single_unlock():
    from ml.experiments.v0_3_15_4.audit_and_finalize import audit_unlock_report

    report = audit_unlock_report()
    assert report["status"] == "UNVERIFIED"
    for field in ("unlocked_after_pre_audit_lock", "audit_label_read_count", "audit_inference_call_count",
                  "repeated_inference_count", "tuning_after_unlock_count", "candidate_changed_after_unlock"):
        assert report[field] is None


def test_physical_line_is_not_event_offset(tmp_path, monkeypatch):
    from lab.vnext import labctl
    monkeypatch.setattr(labctl, "ARTIFACT_ROOT", tmp_path)
    case = tmp_path / "runs/session"
    (case / "zeek").mkdir(parents=True)
    (case / "capture").mkdir()
    (case / "capture/traffic.pcap").write_bytes(b"fixture")
    target = {"target_id": "local", "instance_id": "one", "network_scope": "docker_internal"}
    (case / "generator-result.json").write_text(json.dumps({"target_capabilities": target}))
    row = {"ts": 1700000000, "id.orig_h": "192.0.2.1", "id.resp_h": "192.0.2.2",
           "id.orig_p": 50000, "id.resp_p": 80, "proto": "tcp", "orig_pkts": 1}
    (case / "zeek/conn.log").write_text("\n{}\n\n" + json.dumps(row))
    events, _, _ = labctl.normalize(case, row["id.orig_h"], row["id.resp_h"], False)
    provenance = events[0]["provenance"]
    assert provenance["raw_evidence"]["record_offset"] == 1
    assert provenance["source_record_id"] == provenance["raw_evidence"]["evidence_id"] + ":1"


def test_invalid_zeek_types():
    from collectors.zeek_collector.parser import parse_zeek_record

    with pytest.raises(ValueError, match="unknown Zeek log_type"):
        parse_zeek_record({}, "unknown")
    for key, value in [("ts", "123"), ("uri", 5), ("auth_success", 1), ("id.orig_h", [])]:
        with pytest.raises(ValueError, match=key):
            parse_zeek_record({key: value}, "conn")
    for value in [-1, 65536, True, "80"]:
        with pytest.raises(ValueError, match="id.orig_p"):
            parse_conn({"ts": 1, "id.orig_p": value})
    assert parse_conn({"ts": 1, "id.orig_p": 65535})["source_port"] == 65535


def test_d2_missing_tcp_and_opaque_window_id():
    from ml.tests.test_incident_intelligence_c45 import result
    from tools.incident_intelligence.analytical import candidate, validate

    key = "pair42/01/session/1"
    for coverage, missing in [("PARTIAL", []), ("FULL", ["TCP"]), ("UNKNOWN", [])]:
        with pytest.raises(ValueError, match="D2"):
            validate(result("POSITIVE", detector_id="D2", coverage=coverage, missing=missing))
    row = result("ABSTAIN", detector_id="D2", observation_id=key, missing=["TCP"])
    packet = candidate([row], grounds="Проверка пропуска")
    assert packet["results"][0]["observation_id"] == key
    assert packet["report"]["category"] == "INSUFFICIENT_DATA"
