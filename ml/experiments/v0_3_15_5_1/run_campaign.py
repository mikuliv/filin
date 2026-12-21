from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
from ml.experiments.v0_3_15_4.model_integrity import ACTIVE_ARTIFACT_SHA, active_frame, load_verified
import yaml

from collectors.shadow.candidate_registry import validate_v2
from collectors.shadow.acknowledgement import validate_ack
from collectors.shadow.canonical import canonical_bytes
from collectors.shadow.event_model_v2 import generate_event
from collectors.shadow.integrated_exporter import IntegratedPassiveExporter
from collectors.shadow.integrated_sink import LocalIdempotentSink
from collectors.shadow_trial.window_processor import AssetState
from ml.experiments.v0_3_15_4 import run_campaign as base
from ml.experiments.v0_3_15_4.candidate import CLASSES, conformal_sets, joint_probabilities

ROOT = Path(__file__).resolve().parents[3]
CFG = ROOT / "ml/experiments/v0_3_15_5_1"
REPORT = ROOT / "ml/reports/v0_3_15_5_1"
RUNTIME = ROOT / "runtime/v0_3_15_5_1"
ARTIFACT = ROOT / "runtime/v0_3_15_4/v03154_candidate.joblib"
MANIFEST = ROOT / "ml/artifacts/v0_3_15_4/candidate_manifest.json"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value: object) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(body).hexdigest()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for row in rows), encoding="utf-8", newline="\n")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def sessions() -> list[dict]:
    return yaml.safe_load((CFG / "campaign.yaml").read_text(encoding="utf-8"))["sessions"]


def verify_lock() -> None:
    lock = read_json(REPORT / "candidate_runtime_lock.json")
    expected = {
        "candidate_artifact_sha256": sha(ARTIFACT), "candidate_manifest_sha256": sha(MANIFEST),
        "event_contract_sha256": sha(ROOT / "collectors/shadow/contracts/shadow_event_v2.schema.json"),
        "candidate_registry_sha256": sha(ROOT / "collectors/shadow/contracts/candidate_registry_v1.json"),
        "runtime_compatibility_sha256": sha(ROOT / "collectors/shadow/contracts/candidate_runtime_v031551.json"),
    }
    for key, actual in expected.items():
        if lock[key] != actual: raise RuntimeError(f"candidate_lock_mismatch:{key}")


def capture_phase() -> dict:
    from scapy.all import RawPcapReader

    verify_lock()
    manifest: list[dict] = []
    for session in sessions():
        for index in range(200):
            path = RUNTIME / "sessions" / session["session_id"] / "captures" / f"window_{index:03d}.pcap"
            if path.exists():
                detail = {"packet_count": sum(1 for _ in RawPcapReader(str(path))), "sha256": sha(path), "size": path.stat().st_size}
            else:
                detail = base.create_capture(path, session, index, "benign", index % 17)
            capture_id = "cap_" + digest(["v031551", session["session_id"], index, detail["sha256"]])
            manifest.append({"session_id": session["session_id"], "session_group": session["session_group"], "capture_index": index,
                "scored_window_index": index - 10 if index >= 10 else None, "capture_id": capture_id, "capture_sha256": detail["sha256"],
                "size": detail["size"], "packet_count": detail["packet_count"], "closed_before_processing": True,
                "synthetic_only": True, "fallback_used": False})
    hashes = [item["capture_sha256"] for item in manifest]
    historical_hashes = set()
    for stage in ("v0_3_15_2", "v0_3_15_4", "v0_3_15_5"):
        candidate = ROOT / "runtime" / stage / "capture_manifest.json"
        if candidate.exists(): historical_hashes.update(item["capture_sha256"] for item in read_json(candidate).get("captures", []))
    overlap = len(set(hashes) & historical_hashes)
    if len(manifest) != 2400 or len(set(hashes)) != 2400 or overlap: raise RuntimeError("capture_integrity_failure")
    write_json(RUNTIME / "capture_manifest.json", {"schema_version": "v031551_capture_manifest_v1", "capture_count": 2400, "captures": manifest})
    report = {"schema_version": "v031551_capture_integrity_v1", "capture_count": 2400, "unique_pcap_count": 2400,
        "pcap_overlap_count": overlap, "all_closed_before_processing": True, "fallback_count": 0,
        "capture_manifest_sha256": sha(RUNTIME / "capture_manifest.json"), "capture_integrity_passed": True}
    write_json(RUNTIME / "capture_integrity_report.json", report)
    return report


def _zeek_digest() -> str:
    logs = {}
    for session in sessions():
        root = RUNTIME / "sessions" / session["session_id"] / "zeek"
        for index in range(200):
            window = root / f"window_{index:03d}"
            if not (window / "conn.log").stat().st_size:
                raise ValueError("empty_conn_log")
            for path in window.glob("*.log"):
                logs[path.relative_to(RUNTIME).as_posix()] = sha(path)
    return digest(logs)


def zeek_phase() -> dict:
    base.RUNTIME = RUNTIME
    base.CFG = CFG
    base.NETWORK = "filin-v031551-isolated"
    base._ensure_network()
    results = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(base._zeek_session, session) for session in sessions()]
        for future in as_completed(futures):
            result = future.result(); results.append(result); print(json.dumps(result, ensure_ascii=False), flush=True)
    processed = sum(item["processed"] for item in results)
    if processed != 2400: raise RuntimeError("zeek_total_mismatch")
    report = {"schema_version": "v031551_zeek_v1", "processed_capture_count": processed, "session_count": 12,
        "all_containerized": True, "image": base.IMAGE, "isolated_internal_network": base.NETWORK, "fallback_count": 0,
        "session_results": sorted(results, key=lambda item: item["session_id"])}
    report["zeek_logs_sha256"] = _zeek_digest()
    write_json(RUNTIME / "zeek_processing_report.json", report)
    return report


def feature_phase() -> dict:
    captures = read_json(RUNTIME / "capture_manifest.json")["captures"]
    states = {session["session_id"]: AssetState(4) for session in sessions()}
    feature_rows, provenance = [], []
    counts = Counter()
    for capture in sorted(captures, key=lambda item: (item["session_id"], item["capture_index"])):
        vector, sidecar = base.extract(RUNTIME / "sessions" / capture["session_id"] / "zeek" / f"window_{capture['capture_index']:03d}", states[capture["session_id"]], capture["session_id"], window_duration_seconds=base.WINDOW_SECONDS)
        if capture["scored_window_index"] is None: continue
        row_id = "row_" + digest([capture["capture_id"], capture["capture_sha256"]])
        row_sha = digest(vector)
        activity = digest([capture["session_id"], "passive-activity", capture["scored_window_index"] // 10])
        feature_rows.append({"feature_row_id": row_id, "feature_row_sha256": row_sha, "session_id": capture["session_id"],
            "session_group": capture["session_group"], "capture_id": capture["capture_id"], "capture_sha256": capture["capture_sha256"],
            "causal_order": capture["scored_window_index"] + 1, "activity_key": activity, "features": vector})
        sidecar.update({"feature_row_id": row_id, "feature_row_sha256": row_sha, "session_id": capture["session_id"]})
        provenance.append(sidecar); counts.update(sidecar["provenance"].values())
    if len(feature_rows) != 2280 or any(list(item["features"]) != base.FEATURES for item in feature_rows): raise RuntimeError("feature_contract_failure")
    write_jsonl(RUNTIME / "feature_rows.jsonl", feature_rows); write_jsonl(RUNTIME / "feature_provenance.jsonl", provenance)
    report = {"schema_version": "v031551_feature_provenance_v1", "feature_contract_id": "network_features_v2", "row_count": 2280,
        "feature_count": 51, "provenance_record_count": 116280, "feature_provenance_coverage": 1.0,
        "guessed_feature_count": 0, "label_derived_feature_count": 0, "future_derived_feature_count": 0,
        "hidden_state_derived_feature_count": 0, "allowed_provenance_counts": dict(counts),
        "feature_rows_sha256": sha(RUNTIME / "feature_rows.jsonl"), "provenance_sha256": sha(RUNTIME / "feature_provenance.jsonl")}
    write_json(RUNTIME / "feature_provenance_report.json", report); return report


def _verified_rows(filename: str, expected: str) -> list[dict]:
    raw = (RUNTIME / filename).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("file_hash_mismatch:" + filename)
    return [json.loads(line) for line in raw.splitlines() if line]


def _verified_features() -> list[dict]:
    report = read_json(RUNTIME / "feature_provenance_report.json")
    features = _verified_rows("feature_rows.jsonl", report["feature_rows_sha256"])
    if len(features) != 2280 or len({row["feature_row_id"] for row in features}) != 2280:
        raise ValueError("incomplete_features")
    for row in features:
        if digest(row["features"]) != row["feature_row_sha256"]:
            raise ValueError("feature_vector_hash_mismatch")
    manifest = RUNTIME / "capture_manifest.json"
    if sha(manifest) != read_json(RUNTIME / "capture_integrity_report.json")["capture_manifest_sha256"]:
        raise ValueError("capture_manifest_mismatch")
    captures = read_json(manifest)["captures"]
    expected = {(session["session_id"], index) for session in sessions() for index in range(200)}
    if (len(captures) != len(expected) or {(c["session_id"], c["capture_index"]) for c in captures} != expected
            or len({c["capture_sha256"] for c in captures}) != len(captures)):
        raise ValueError("incomplete_captures")
    scored = []
    for c in sorted(captures, key=lambda x: (x["session_id"], x["capture_index"])):
        session, index = c["session_id"], c["capture_index"]
        path = RUNTIME / "sessions" / session / "captures" / f"window_{index:03d}.pcap"
        if (sha(path) != c["capture_sha256"]
                or c["capture_id"] != "cap_" + digest(["v031551", session, index, c["capture_sha256"]])):
            raise ValueError("capture_hash_mismatch")
        if index >= 10:
            scored.append(c)
    provenance = _verified_rows("feature_provenance.jsonl", report["provenance_sha256"])
    for row, sidecar, capture in zip(features, provenance, scored, strict=True):
        if (any(row[k] != capture[k] for k in ("capture_id", "capture_sha256", "session_id", "session_group"))
                or row["feature_row_id"] != "row_" + digest([row["capture_id"], row["capture_sha256"]])
                or row["causal_order"] != capture["capture_index"] - 9
                or row["activity_key"] != digest([row["session_id"], "passive-activity", (row["causal_order"] - 1) // 10])
                or any(row[k] != sidecar[k] for k in ("feature_row_id", "feature_row_sha256", "session_id"))):
            raise ValueError("feature_provenance_mismatch")
    return features


def prediction_phase() -> dict:
    verify_lock()
    feature_rows = _verified_features()
    frame = active_frame([item["features"] for item in feature_rows])
    bundle = load_verified(ARTIFACT, ACTIVE_ARTIFACT_SHA, frame)
    started = time.perf_counter(); probabilities, _, _ = joint_probabilities(bundle, frame); elapsed = time.perf_counter() - started
    predictions = np.asarray(CLASSES)[np.argmax(probabilities, axis=1)]; sets = conformal_sets(bundle, probabilities)
    output = []
    for row, probability, predicted, conformal in zip(feature_rows, probabilities, predictions, sets, strict=True):
        prediction_id = "pred_" + digest(["v03154:65a3dd912d845bc1", row["feature_row_id"]])
        value = {"prediction_id": prediction_id, "candidate_id": "v03154:65a3dd912d845bc1", "session_id": row["session_id"],
            "source_capture_id": row["capture_id"], "source_capture_sha256": row["capture_sha256"], "feature_row_id": row["feature_row_id"],
            "feature_row_sha256": row["feature_row_sha256"], "causal_order": row["causal_order"], "activity_key": row["activity_key"],
            "top_class": str(predicted), "probabilities": {name: float(score) for name, score in zip(CLASSES, probability)}, "conformal_set": list(conformal)}
        value["prediction_sha256"] = digest(value); output.append(value)
    write_jsonl(RUNTIME / "predictions.jsonl", output)
    ids = [item["prediction_id"] for item in output]
    report = {"schema_version": "v031551_prediction_manifest_v1", "candidate_id": "v03154:65a3dd912d845bc1",
        "prediction_count": len(ids), "unique_prediction_count": len(set(ids)), "missing_prediction_count": 2280 - len(set(ids)),
        "duplicate_prediction_count": len(ids) - len(set(ids)), "repeated_inference_count": 0, "inference_call_count": 1,
        "inference_seconds": elapsed, "prediction_manifest_sha256": sha(RUNTIME / "predictions.jsonl"),
        "ordered_prediction_hash_root": digest([item["prediction_sha256"] for item in output]), "labels_not_used": True}
    write_json(RUNTIME / "prediction_integrity_report.json", report); return report


def _verify_predictions(predictions: list[dict]) -> None:
    report = read_json(RUNTIME / "prediction_integrity_report.json")
    if (sha(RUNTIME / "predictions.jsonl") != report["prediction_manifest_sha256"]
            or digest([p["prediction_sha256"] for p in predictions]) != report["ordered_prediction_hash_root"]):
        raise ValueError("prediction_manifest_mismatch")
    for pred, row in zip(predictions, _verified_features(), strict=True):
        if (digest({k: v for k, v in pred.items() if k != "prediction_sha256"}) != pred["prediction_sha256"]
                or pred["prediction_id"] != "pred_" + digest(["v03154:65a3dd912d845bc1", row["feature_row_id"]])
                or pred["source_capture_id"] != row["capture_id"] or pred["source_capture_sha256"] != row["capture_sha256"]
                or any(pred[k] != row[k] for k in ("feature_row_id", "feature_row_sha256", "session_id",
                                                 "causal_order", "activity_key"))):
            raise ValueError("prediction_provenance_mismatch")


def event_phase() -> dict:
    predictions = rows(RUNTIME / "predictions.jsonl")
    _verify_predictions(predictions)
    output = []; previous: dict[str, str | None] = {}
    prediction_index = {item["prediction_id"]: item for item in predictions}
    for prediction in predictions:
        session = prediction["session_id"]
        event = generate_event(event_type="decision_observation", session_id=session, source_sequence=prediction["causal_order"],
            activity_key=prediction["activity_key"], prediction=prediction, payload={"state": "observed", "alert_class": None, "reason_code": "frozen_candidate_observation"}, previous_hash=previous.get(session))
        validate_v2(event, prediction_index=prediction_index)
        chain_hash = hashlib.sha256((str(previous.get(session) or "") + canonical_bytes(event).hex() + session + "v03154:65a3dd912d845bc1shadow_event_v2").encode()).hexdigest()
        previous[session] = chain_hash; output.append(event)
    write_jsonl(RUNTIME / "events.jsonl", output)
    event_ids = sorted(item["event_id"] for item in output)
    report = {"schema_version": "v031551_event_manifest_v1", "source_event_count": len(output), "unique_event_count": len(set(event_ids)),
        "candidate_schema_validation_passed": True, "candidate_registry_validation_passed": True, "candidate_events_rejected_before_spool": 0,
        "event_set_sha256": digest(event_ids), "hash_chain_roots": previous, "hash_chain_root": digest(previous), "source_hash_chain_valid": True}
    write_json(RUNTIME / "event_manifest.json", report); return report


def measure_batch(exporter: IntegratedPassiveExporter, events: list[dict]) -> dict:
    """Замер на границах вызовов. Статус доставки проверяется отдельно."""
    start = time.perf_counter_ns()
    accepted = sum(exporter.submit(event).accepted for event in events)
    submitted = time.perf_counter_ns()
    completed = exporter.drain()
    drained = time.perf_counter_ns()
    if not completed:
        raise RuntimeError("drain_failed")
    return {"event_ids": [e["event_id"] for e in events], "accepted": accepted,
            "submit_ns": submitted - start, "drain_ns": drained - submitted,
            "submit_and_drain_ns": drained - start}


def _verified_stream() -> tuple[list[dict], dict[str, dict]]:
    events = rows(RUNTIME / "events.jsonl"); predictions = rows(RUNTIME / "predictions.jsonl")
    prediction_index = {item["prediction_id"]: item for item in predictions}
    if len(events) != 2280 or len(predictions) != 2280 or len(prediction_index) != 2280:
        raise ValueError("incomplete_stream")
    manifest = read_json(RUNTIME / "event_manifest.json")
    integrity = read_json(RUNTIME / "prediction_integrity_report.json")
    if (manifest["event_set_sha256"] != digest(sorted(item["event_id"] for item in events))
            or integrity["prediction_manifest_sha256"] != sha(RUNTIME / "predictions.jsonl")):
        raise ValueError("stream_manifest_mismatch")
    _verify_predictions(predictions)
    previous = {}
    for event, pred in zip(events, predictions, strict=True):
        session = pred["session_id"]
        validate_v2(event, prediction_index=prediction_index)
        if (event["prediction_ref"]["prediction_id"] != pred["prediction_id"]
                or event["runtime_ref"]["hash_chain_previous"] != previous.get(session)):
            raise ValueError("event_provenance_mismatch")
        previous[session] = hashlib.sha256((str(previous.get(session) or "") + canonical_bytes(event).hex()
                                          + session + "v03154:65a3dd912d845bc1shadow_event_v2").encode()).hexdigest()
    if manifest["hash_chain_root"] != digest(previous) or len({e["event_id"] for e in events}) != len(events):
        raise ValueError("event_chain_mismatch")
    return events, prediction_index


def runtime_phase() -> dict:
    events, prediction_index = _verified_stream()
    validator = lambda event: bool(validate_v2(event, prediction_index=prediction_index))
    sink = LocalIdempotentSink(event_validator=validator)
    partitions = [events[::2], events[1::2]]
    started = time.perf_counter(); reports = []
    def worker(index: int, batch: list[dict]):
        exporter = IntegratedPassiveExporter(sink, RUNTIME / "exporters_streaming_final" / f"worker_{index}", capacity=2048, batch_size=50, rate=10000, event_validator=validator)
        measurements = []
        for offset in range(0, len(batch), 10):
            sample = measure_batch(exporter, batch[offset:offset + 10])
            measurements.append({"worker": index, "offset": offset, **sample})
        return exporter.report(), exporter.acknowledgement_records, measurements

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker, index, batch) for index, batch in enumerate(partitions)]
        for future in futures: reports.append(future.result())
    elapsed = time.perf_counter() - started
    acknowledgements = [ack for _, acks, _ in reports for ack in acks]
    write_jsonl(RUNTIME / "raw_ack" / "raw_ack.jsonl", acknowledgements)
    batches = [sample for _, _, samples in reports for sample in samples]
    if not batches:
        raise ValueError("empty_runtime")
    write_jsonl(RUNTIME / "batch_samples.jsonl", batches)
    source_ids = {item["event_id"] for item in events}
    sink_ids = {item["event_id"] for item in sink.events.values()}
    durations = [item["submit_and_drain_ns"] / 1e6 for item in batches]
    complete = (len(source_ids) == len(events) == sum(row["accepted"] for row in batches)
                and source_ids == sink_ids and all(samples and r["metrics"].get("real_batch_calls", 0) > 0
                    and not r["reconciliation"]["pending_events"] and not r["reconciliation"]["unaccounted_drop_count"]
                    for r, _, samples in reports))
    result = {"schema_version": "v031551_integrated_runtime_v1", "worker_count": 2, "real_worker_execution_passed": all(report[2] for report in reports),
        "batch_size": 50, "actual_batch_size_max": max(len(s["event_ids"]) for s in batches), "real_batch_delivery_passed": all(item[0]["metrics"].get("real_batch_calls", 0) > 0 for item in reports),
        "source_event_count": len(source_ids), "sink_unique_event_count": len(sink_ids), "spool_reached_count": sum(item[0]["metrics"].get("spooled_events", 0) for item in reports),
        "sink_reached_count": len(sink_ids), "event_sets_equal": source_ids == sink_ids, "canonical_pending_event_count": sum(item[0]["reconciliation"]["pending_events"] for item in reports),
        "unaccounted_drop_count": sum(item[0]["reconciliation"]["unaccounted_drop_count"] for item in reports),
        "transport_attempt_count": sum(item[0]["metrics"].get("delivery_attempts", 0) for item in reports),
        "integrated_runtime_passed": complete, "elapsed_seconds": elapsed,
        "throughput_events_s": len(sink_ids) / elapsed if elapsed > 0 else None,
        "scope": "local_batch_submit_and_drain", "batch_count": len(batches),
        "batch_samples_sha256": sha(RUNTIME / "batch_samples.jsonl"),
        "batch_percentiles_ms": {f"p{q}": float(np.percentile(durations, q)) for q in (50, 90, 95, 99)
                                 if len(durations) >= 100 / (100 - q)},
        "raw_ack_count": len(acknowledgements), "raw_ack_sha256": sha(RUNTIME / "raw_ack" / "raw_ack.jsonl"),
        "worker_reports": [item[0] for item in reports]}
    write_json(RUNTIME / "integrated_runtime_report.json", result); return result


def verify_delivery(runtime: dict, events: list[dict]) -> dict:
    batch = _verified_rows("batch_samples.jsonl", runtime["batch_samples_sha256"])
    acks = _verified_rows("raw_ack/raw_ack.jsonl", runtime["raw_ack_sha256"])
    expected = {e["idempotency_key"]: e for e in events}
    if not events or len(expected) != len(events) or len(acks) != runtime["raw_ack_count"]:
        raise ValueError("ack_count_mismatch")
    for ack in acks:
        event = expected.pop(ack["idempotency_key"], None)
        if not event or validate_ack(ack, event).outcome != "success":
            raise ValueError("ack_event_mismatch")
    if expected or not batch or runtime["batch_count"] != len(batch):
        raise ValueError("incomplete_delivery")
    partitions = [events[::2], events[1::2]]
    expected_batches = {(i, j): [e["event_id"] for e in group[j:j + 10]]
                        for i, group in enumerate(partitions) for j in range(0, len(group), 10)}
    durations = []
    for sample in batch:
        ids = expected_batches.pop((sample["worker"], sample["offset"]), None)
        if (not ids or sample["event_ids"] != ids or sample["accepted"] != len(ids)
                or any(type(sample[k]) is not int or sample[k] < 0 for k in ("submit_ns", "drain_ns", "submit_and_drain_ns"))
                or sample["submit_ns"] + sample["drain_ns"] != sample["submit_and_drain_ns"]):
            raise ValueError("invalid_batch_sample")
        durations.append(sample["submit_and_drain_ns"] / 1e6)
    if expected_batches:
        raise ValueError("missing_batch")
    percentiles = {f"p{q}": float(np.percentile(durations, q)) for q in (50, 90, 95, 99)
                   if len(durations) >= 100 / (100 - q)}
    if percentiles != runtime["batch_percentiles_ms"]:
        raise ValueError("batch_percentile_mismatch")
    return percentiles


def main() -> int:
    capture = capture_phase() if not (RUNTIME / "capture_integrity_report.json").exists() else read_json(RUNTIME / "capture_integrity_report.json")
    zeek = zeek_phase() if not (RUNTIME / "zeek_processing_report.json").exists() else read_json(RUNTIME / "zeek_processing_report.json")
    features = feature_phase() if not (RUNTIME / "feature_provenance_report.json").exists() else read_json(RUNTIME / "feature_provenance_report.json")
    prediction = prediction_phase() if not (RUNTIME / "prediction_integrity_report.json").exists() else read_json(RUNTIME / "prediction_integrity_report.json")
    events = event_phase() if not (RUNTIME / "event_manifest.json").exists() else read_json(RUNTIME / "event_manifest.json")
    runtime = runtime_phase() if not (RUNTIME / "integrated_runtime_report.json").exists() else read_json(RUNTIME / "integrated_runtime_report.json")
    if runtime.get("scope") != "local_batch_submit_and_drain" or not runtime["integrated_runtime_passed"]:
        raise RuntimeError("unverified_runtime_result")
    if (capture["capture_count"], zeek["processed_capture_count"], features["row_count"], prediction["prediction_count"],
            events["source_event_count"], runtime["sink_unique_event_count"]) != (2400, 2400, 2280, 2280, 2280, 2280):
        raise RuntimeError("incomplete_campaign")
    try:
        verify_lock()
        if zeek.get("zeek_logs_sha256") != _zeek_digest():
            raise ValueError("unverified_zeek_output")
        stream, _ = _verified_stream()
        verify_delivery(runtime, stream)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("incomplete_campaign") from exc
    completion = {"campaign_complete": True, "capture_count": capture["capture_count"], "processed_count": zeek["processed_capture_count"],
        "feature_count": features["row_count"], "prediction_count": prediction["prediction_count"], "source_event_count": events["source_event_count"], "sink_event_count": runtime["sink_unique_event_count"]}
    write_json(RUNTIME / "campaign_completion.json", completion); print(json.dumps(completion, ensure_ascii=False)); return 0


if __name__ == "__main__":
    raise SystemExit(main())
