"""Сквозные сценарии FastAPI на реальной SQLite и малых журналах Zeek."""
from contextlib import closing
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from backend.app.studies.api import create_app
from tools.vnext.contracts import canonical_digest

HEADERS = {"X-Filin": "1"}
BASE = "/api/studies"
FLOW = {"ts": 1700000040, "uid": "Cdemo", "id.orig_h": "192.0.2.1",
        "id.orig_p": 52000, "id.resp_h": "192.0.2.2", "id.resp_p": 80}
CONN = {**FLOW, "proto": "tcp", "duration": 45, "conn_state": "SF",
        "orig_bytes": 100, "resp_bytes": 180, "orig_pkts": 7, "resp_pkts": 6}
HTTP = [{**FLOW, "ts": FLOW["ts"] + delta, "trans_depth": index + 1,
         "method": "GET", "host": "test.invalid", "uri": uri, "status_code": code,
         "request_body_len": 0, "response_body_len": 42}
        for index, (delta, uri, code) in enumerate(
            [(.1, "/alpha", 404), (1, "/beta", 404), (2, "/gamma", 404), (40, "/delta", 200)])]
DNS = {**FLOW, "uid": "D1", "id.resp_p": 53, "query": "test.invalid", "rcode": "0"}


def lines(*rows):
    return b"\r\n".join(json.dumps(row).encode() for row in rows)


def upload(client, files, shared=True):
    return client.post(BASE, data={"name": "Проверка", "shared": str(shared).lower()},
                       files=[("files", (name, body)) for name, body in files])


def client_for(path):
    return TestClient(create_app(path), headers=HEADERS)


def test_empty_and_local_only(tmp_path):
    with client_for(tmp_path / "study.db") as client:
        assert client.get(BASE).json() == []
        assert client.get(BASE, headers={"Host": "invalid.example"}).status_code == 400
        assert client.post(BASE, headers={"Origin": "https://invalid.example"}).status_code == 403
        assert client.get("/api/v1/predict").status_code == 404


def test_preflight_bad_lines_and_deduplication(tmp_path):
    body = lines({**CONN, "extension": "extra"}) + b"\r\n \n{broken\n" + lines({**CONN, "uid": "B"})
    files = [("arbitrary.log", body), ("dns.log", lines(DNS))]
    with client_for(tmp_path / "study.db") as client:
        study = upload(client, files).json()
        assert study["status"] == "preview"
        assert study["counts"] == {"conn": 2, "dns": 1, "http": 0}
        assert study["sources"][0]["diagnostics"][0]["line"] == 3
        assert study["rejected"] == 1
        repeat = upload(client, files[::-1]).json()
        assert repeat["duplicate"] and repeat["id"] == study["id"]
        assert len(client.get(BASE).json()) == 1
        root = f"{BASE}/{study['id']}"
        events = client.get(root + "/events?kind=conn").json()
        assert {e["line"] for e in events["items"]} == {1, 4}
        first = next(e for e in events["items"] if e["line"] == 1)
        record = client.get(root + "/events/" + first["id"]).json()
        assert record["offset"] == record["byte_offset"] == 0
        assert record["fields"]["extension"] == "extra"
        assert json.loads(record["raw"])["uid"] == "Cdemo"
        assert record["sha256"] == study["sources"][0]["sha256"]
        assert client.get(root + "/events?q=192.0.2.1").json()["total"] == 3
        assert client.get(root + "/events?q=missing").json()["total"] == 0


def test_no_arbitrary_paths_and_unsupported(tmp_path):
    with client_for(tmp_path / "study.db") as client:
        assert upload(client, [("../escape.log", lines(CONN))]).status_code == 422
        assert upload(client, [("x.zip", b"PK\x03\x04binary")]).status_code == 422
        assert upload(client, [("conn.log", b"irrelevant\n")]).status_code == 422
        assert upload(client, [("conn.log", lines(CONN)), ("more.log", lines({**CONN, "uid": "C1"}))]).status_code == 422
        assert client.get(BASE).json() == []


def analyze(client, files, shared=True):
    preview = upload(client, files, shared)
    assert preview.status_code == 200, preview.text
    root = BASE + "/" + preview.json()["id"]
    started = client.post(root + "/analyze")
    assert started.status_code == 202 and started.json()["status"] == "running"
    current = client.get(root).json()
    assert current["status"] == "ready", current["error"]
    return root, current


ALL = [("conn.log", lines(CONN)), ("http.log", lines(*HTTP)), ("dns.log", lines(DNS))]


def test_full_review_persists_across_restart_and_analysis(tmp_path):
    path = tmp_path / "study.db"
    with client_for(path) as client:
        root, current = analyze(client, ALL)
        assert current["counts"] == {"conn": 1, "http": 4, "dns": 1}
        assert current["case_count"] == current["window_count"] == current["positive_count"] == 1
        positives = client.get(root + "/signals?kind=http&decision=POSITIVE").json()
        assert positives["total"] == 1
        signal = positives["items"][0]
        window = client.get(root + "/windows/" + signal["window_id"]).json()
        assert window["features"]["groups"] and window["observation"]["aggregation"]["event_count"] == 6
        assert window["candidate"]["incident_status"] == "CANDIDATE"
        link = root + "/cases/" + signal["case_id"]
        case = client.get(link).json()
        assert case["status"] == "NEW" and case["history"][0]["version"] == 1
        assert len(case["supporting"]) == 3 and len(case["contradicting"]) == 1
        event = client.get(root + "/events/" + case["supporting"][0]).json()
        assert json.loads(event["raw"])["status_code"] == 404
        assert event["source_name"] == "http.log"
        assert client.post(link, json={"status": "CONFIRMED", "version": 1}).status_code == 422
        added = client.post(link, json={"version": 1, "text": "Первая запись"}).json()
        note_id = added["notes"][0]["id"]
        assert client.post(link, json={"version": 1, "text": "Конкурент"}).status_code == 409
        edited = client.post(link, json={"version": 2, "text": "Уточнено", "note_id": note_id})
        assert edited.json()["notes"][0]["text"] == "Уточнено"
        assert client.post(link, json={"status": "UNDER_REVIEW", "version": 3}).status_code == 200
        assert client.post(link, json={"status": "CONFIRMED", "version": 4}).status_code == 200
    with client_for(path) as client:
        assert client.get(BASE).json()[0]["id"] == current["id"]
        detail = client.get(link).json()
        assert detail["history"][1]["text"] == "Первая запись"
        assert detail["notes"][0]["text"] == "Уточнено" and detail["status"] == "CONFIRMED"
        again, after = analyze(client, ALL[::-1])
        assert again == root and after["case_count"] == 1
        assert client.get(link).json() == detail
        assert client.get(root + "/cases?status=CONFIRMED&sort=risk").json()["total"] == 1
        assert client.get(root + "/cases?status=NEW").json()["total"] == 0


@pytest.mark.parametrize("kind", ["conn", "http", "dns"])
def test_single_sources_do_not_invent_full_coverage(tmp_path, kind):
    with client_for(tmp_path / "study.db") as client:
        root, study = analyze(client, [(kind + ".log", lines(dict(conn=CONN, http=HTTP[0], dns=DNS)[kind]))])
        assert study["case_count"] == study["positive_count"] == 0
        assert client.get(root + "/cases").json()["items"] == []
        decisions = client.get(root + "/signals").json()["items"]
        assert all(row["reason"] for row in decisions)
        if kind != "conn":
            assert any(r["decision"] == "UNAVAILABLE_TELEMETRY" and r["method"].startswith("D2") for r in decisions)
        else:
            assert any(r["decision"] == "NOT_APPLICABLE" and r["method"].startswith("D2") for r in decisions)


def test_separate_extents_and_capture_domains(tmp_path):
    with client_for(tmp_path / "study.db") as client:
        root, separate = analyze(client, ALL[:2], shared=False)
        assert separate["window_count"] == 2
        later = {**CONN, "ts": CONN["ts"] + 3600}
        other, current = analyze(client, [("conn.log", lines(later)), ALL[1]])
        assert current["window_count"] == 2 and current["uncertain_links"] > 0
        assert any("не пересекаются" in text for text in current["limitations"])
        eid = client.get(root + "/events").json()["items"][0]["id"]
        assert client.get(other + "/events/" + eid).status_code == 404


def test_bad_provenance_and_failed_writes_do_not_approve(tmp_path):
    path = tmp_path / "study.db"
    with client_for(path) as client:
        root, _ = analyze(client, ALL)
        link = root + "/cases/" + client.get(root + "/cases").json()["items"][0]["id"]
        with sqlite3.connect(path) as db:
            db.execute("""CREATE TRIGGER reject_note BEFORE INSERT ON changes
                          BEGIN SELECT RAISE(FAIL,'locked'); END""")
        assert client.post(link, json={"version": 1, "text": "не записано"}).status_code == 503
        unchanged = client.get(link).json()
        assert unchanged["notes"] == [] and unchanged["version"] == 1
        with sqlite3.connect(path) as db:
            db.execute("UPDATE events SET record=json_set(record,'$.source_id','bad') WHERE kind='conn'")
        assert client.get(link).status_code == 409
        client.post(root + "/analyze")
        assert client.get(root).json()["status"] == "failed"


def test_renamed_source_keeps_record_identity_in_a_fresh_database(tmp_path):
    identities = []
    for name in ("conn.log", "архив наблюдений.jsonl"):
        with client_for(tmp_path / f"{name}.db") as client:
            study = upload(client, [(name, lines(CONN))]).json()
            events = f"{BASE}/{study['id']}/events"
            row, = client.get(events).json()["items"]
            detail = client.get(f"{events}/{row['id']}").json()
            assert detail["source_name"] == name
            assert detail["source_record_id"] == row["id"]
            identities.append((study["id"], detail["source_id"], row["id"]))
    assert identities[0] == identities[1]


@pytest.mark.parametrize("damage", ["event", "invalid_json", "brief", "signal", "case_list", "case_detail"])
def test_invalid_stored_records_return_conflict(tmp_path, damage):
    path = tmp_path / "study.db"
    with client_for(path) as client:
        root, _ = analyze(client, ALL)
        event, = client.get(root + "/events?kind=conn").json()["items"]
        case, = client.get(root + "/cases").json()["items"]
        with closing(sqlite3.connect(path)) as db, db:
            if damage == "event":
                db.execute("UPDATE events SET record=json_remove(record, '$.source_id') WHERE kind='conn'")
                route = "/events/" + event["id"]
            elif damage == "invalid_json":
                db.execute("UPDATE events SET record='{' WHERE kind='conn'")
                route = "/events/" + event["id"]
            elif damage == "brief":
                db.execute("UPDATE events SET brief=json_set(brief, '$.summary', 'wrong') WHERE kind='conn'")
                route = "/events?kind=conn"
            elif damage == "signal":
                db.execute("""UPDATE signals SET data=json_set(data,'$.decision','NEGATIVE')
                              WHERE decision='POSITIVE'""")
                route = "/signals?decision=POSITIVE"
            else:
                db.execute("UPDATE cases SET summary=json_set(summary, '$.title', 'wrong')")
                route = "/cases" if damage == "case_list" else "/cases/" + case["id"]
        assert client.get(root + route).status_code == 409


@pytest.mark.parametrize("damage", ["supporting", "offset"])
def test_recomputed_checksum_does_not_validate_false_references(tmp_path, damage):
    path = tmp_path / "study.db"
    with client_for(path) as client:
        root, _ = analyze(client, ALL)
        conn, = client.get(root + "/events?kind=conn").json()["items"]
        case, = client.get(root + "/cases").json()["items"]
        with closing(sqlite3.connect(path)) as db, db:
            window = json.loads(db.execute("SELECT data FROM windows").fetchone()[0])
            assert conn["id"] in window["event_ids"] and conn["id"] not in window["supporting"]
            if damage == "supporting":
                window["supporting"] = [conn["id"]]
            else:
                window["normalized"][0]["provenance"]["raw_evidence"]["record_offset"] += 1
            db.execute("UPDATE windows SET data=?,checksum=?", (json.dumps(window), canonical_digest(window)))
        assert client.get(root + "/windows/" + case["window_id"]).status_code == 409
        assert client.get(root + "/cases/" + case["id"]).status_code == 409


def test_repeat_refuses_corrupt_saved_basis_even_if_checksums_match(tmp_path):
    path = tmp_path / "study.db"
    with client_for(path) as client:
        root, _ = analyze(client, ALL)
        case, = client.get(root + "/cases").json()["items"]
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE windows SET data=json_set(data,'$.supporting',json('[]'))")
        assert client.get(root + "/windows/" + case["window_id"]).status_code == 409
        assert client.post(root + "/analyze").status_code == 202
        failed = client.get(root).json()
        assert failed["status"] == "failed" and failed["error"]


def test_running_excludes_another_import_and_recovers_after_restart(tmp_path):
    path = tmp_path / "study.db"
    with client_for(path) as client:
        root, _ = analyze(client, ALL)
        case, = client.get(root + "/cases").json()["items"]
        link = root + "/cases/" + case["id"]
        saved = client.post(link, json={"version": 1, "text": "До остановки"}).json()
        # Состояние после сохранения запуска и до публикации результатов.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE studies SET status='running'")
        assert client.post(root + "/analyze").status_code == 409
        assert upload(client, [ALL[0]]).status_code == 409
        assert len(client.get(BASE).json()) == 1
    with client_for(path) as client:
        interrupted = client.get(root).json()
        assert interrupted["status"] == "failed" and interrupted["error"]
        assert client.get(link).json() == saved
        assert client.post(root + "/analyze").status_code == 202
        assert client.get(root).json()["status"] == "ready"
        assert client.get(link).json() == saved
        assert upload(client, [ALL[0]]).status_code == 200


def test_model_file_is_rejected_at_upload_and_analysis(tmp_path):
    model = ("unrelated.joblib", b"\x00unrecognized binary data")
    with client_for(tmp_path / "study.db") as client:
        assert upload(client, [ALL[0], model]).status_code == 422
        response = client.post(BASE, data={"name": "Проверка"},
                               files=[("files", ALL[0]), ("model", model)])
        assert response.status_code == 422 and client.get(BASE).json() == []
        study = upload(client, ALL).json()
        root = f"{BASE}/{study['id']}"
        assert client.post(root + "/analyze", files={"model": model}).status_code == 422
        assert client.get(root).json()["status"] == "preview"
        assert client.post(root + "/analyze").status_code == 202
        finished = client.get(root).json()
        assert finished["status"] == "ready" and finished["positive_count"] == 1


def test_tsv_diagnostics_are_bounded_and_do_not_renumber_source_records(tmp_path):
    header = (b"#separator \\x09\n#path\tconn\n"
              b"#fields\tts\tproto\tid.orig_h\tid.resp_h\tconn_state\n"
              b"#types\ttime\tenum\taddr\taddr\tstring\n")
    prefix = header + b"bad\r\n" * 25 + b"\n"
    valid = b"1700000040\ttcp\t192.0.2.1\t192.0.2.2\tS0"
    with client_for(tmp_path / "study.db") as client:
        root, study = analyze(client, [("export.log", prefix + valid)])
        source, = study["sources"]
        assert source["kind"] == "conn" and source["format"] == "TSV"
        assert source["accepted"] == 1 and source["rejected"] == 25
        assert sum(source["errors"].values()) == 25
        assert [d["line"] for d in source["diagnostics"]] == list(range(5, 21))
        row, = client.get(root + "/events").json()["items"]
        detail = client.get(root + "/events/" + row["id"]).json()
        assert (detail["line"], detail["byte_offset"], detail["offset"]) == (31, len(prefix), 25)
        assert detail["raw"].encode() == valid


@pytest.mark.parametrize("body,rejected", [(b"", 0), (b"broken\n\xff\n", 2)])
def test_typed_empty_or_damaged_source_cannot_run_analysis(tmp_path, body, rejected):
    header = b"#path\thttp\n#fields\tts\tid.orig_h\tid.resp_h\tmethod\n"
    with client_for(tmp_path / "study.db") as client:
        study = upload(client, [("http.log", header + body)]).json()
        source, = study["sources"]
        assert source["kind"] == "http" and source["rejected"] == rejected
        assert source["accepted"] == 0 and study["event_count"] == 0
        assert study["start"] is None and study["end"] is None and study["limitations"]
        assert client.post(f"{BASE}/{study['id']}/analyze").status_code == 422


@pytest.mark.parametrize("repeat", [False, True])
def test_publish_failure_rolls_back_the_whole_transaction(tmp_path, repeat):
    path = tmp_path / "study.db"
    with client_for(path) as client:
        preview = upload(client, ALL).json()
        root = f"{BASE}/{preview['id']}"
        if repeat:
            assert client.post(root + "/analyze").status_code == 202
            case, = client.get(root + "/cases").json()["items"]
            link = root + "/cases/" + case["id"]
            note = client.post(link, json={"version": 1, "text": "Сохранить до повтора"}).json()
        signals = client.get(root + "/signals").json()
        with closing(sqlite3.connect(path)) as db, db:
            # К этому моменту окно, дело и один сигнал успевают попасть в транзакцию.
            db.execute("""CREATE TRIGGER reject_second BEFORE INSERT ON signals
                          WHEN (SELECT count(*) FROM signals)=1
                          BEGIN SELECT RAISE(FAIL,'private_database_error'); END""")
        assert client.post(root + "/analyze").status_code == 202
        failed = client.get(root).json()
        assert failed["status"] == "failed" and failed["error"]
        assert "private_database_error" not in failed["error"]
        assert client.get(root + "/signals").json() == signals
        assert client.get(root + "/events").json()["total"] == 6
        if repeat:
            assert client.get(link).json() == note
            assert note["notes"][0]["text"] == "Сохранить до повтора"
        with closing(sqlite3.connect(path)) as db, db:
            if not repeat:
                for table in ("windows", "cases", "changes", "signals"):
                    assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
            db.execute("DROP TRIGGER reject_second")
        assert client.post(root + "/analyze").status_code == 202
        recovered = client.get(root).json()
        assert recovered["status"] == "ready" and recovered["case_count"] == 1


def test_import_limits_rollback_and_request_size(tmp_path, monkeypatch):
    from backend.app.studies import intake

    with client_for(tmp_path / "study.db") as client:
        files = [(f"{i}.log", lines({**CONN, "uid": str(i)})) for i in range(13)]
        assert upload(client, files, shared=False).status_code == 400
        assert client.post(BASE, content=b"", headers={"Content-Length": "99999999"}).status_code == 413
        monkeypatch.setattr(intake, "MAX_IMPORT_BYTES", 2000)
        assert upload(client, ALL).status_code == 422
        assert client.get(BASE).json() == []


def test_window_overflow_preserves_import_without_partial_analysis(tmp_path):
    with client_for(tmp_path / "study.db") as client:
        logs = lines(*[{**CONN, "uid": str(i)} for i in range(501)])
        root = BASE + "/" + upload(client, [("conn.log", logs)]).json()["id"]
        assert client.post(root + "/analyze").status_code == 202
        study = client.get(root).json()
        assert study["status"] == "failed" and "500" in study["error"]
        assert client.get(root + "/events?page=17").json()["total"] == 501
        assert client.get(root + "/signals").json()["total"] == 0
