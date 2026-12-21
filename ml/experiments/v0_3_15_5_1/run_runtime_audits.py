from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from collectors.shadow.candidate_registry import ContractValidationError, _privacy_findings, validate_v2
from collectors.shadow.durable_runtime import ControlledTokenBucket
from collectors.shadow.fault_registry import get_scenario
from collectors.shadow.integrated_exporter import IntegratedPassiveExporter, SimulatedCrash
from collectors.shadow.integrated_sink import FaultInjectingSink, LocalIdempotentSink

ROOT = Path(__file__).resolve().parents[3]
RUNTIME = ROOT / "runtime/v0_3_15_5_1"
REPORT = RUNTIME / "diagnostics"
FAULTS = ["sink_timeout", "temporary_unavailable", "rate_limited", "connection_reset_after_send", "duplicate_ack", "malformed_ack", "unknown_ack", "exporter_restart", "sink_restart", "crash_after_ack_before_checkpoint", "queue_full", "clock_backward_jump"]


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sha(path: Path) -> str: return hashlib.sha256(path.read_bytes()).hexdigest()
def read(path: Path): return json.loads(path.read_text(encoding="utf-8"))
def rows(path: Path): return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
def write(path: Path, value: object): path.parent.mkdir(parents=True, exist_ok=True); path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def run_faults() -> dict:
    events = rows(RUNTIME / "events.jsonl"); predictions = rows(RUNTIME / "predictions.jsonl")
    prediction_index = {item["prediction_id"]: item for item in predictions}
    validator = lambda event: bool(validate_v2(event, prediction_index=prediction_index))
    results = []
    for index, name in enumerate(FAULTS):
        definition = get_scenario(name); root = RUNTIME / "faults" / name
        if name == "sink_restart":
            evidence = {"scenario_name": name, "registry_injector": definition.injector, "injection_count": 0,
                        "observable_effect": False, "effect": "NOT_EXECUTED", "oracle_passed": None,
                        "recovery_condition_met": None, "unsupported": True, "passed": False}
            results.append({**evidence, "evidence_sha256": digest(evidence)})
            continue
        if root.exists(): shutil.rmtree(root)
        event = events[index]
        passed = False; effect = ""; injection = 1
        try:
            if name == "clock_backward_jump":
                ticks = iter([10.0, 9.0, 11.0]); bucket = ControlledTokenBucket(10, 10, clock=lambda: next(ticks)); before = bucket.tokens; wait = bucket.consume(1)
                passed = wait >= 0 and bucket.tokens <= before; effect = "negative_elapsed_clamped"
            elif name == "queue_full":
                sink = LocalIdempotentSink(event_validator=validator); exporter = IntegratedPassiveExporter(sink, root, capacity=1, batch_size=1, event_validator=validator)
                first = exporter.submit(event); second = exporter.submit(events[index + 20]); exporter.drain()
                passed = first.accepted and (not second.accepted or second.evicted is not None) and exporter.reconciliation()["unaccounted_drop_count"] == 0
                effect = "bounded_queue_decision_observed"
            elif name == "exporter_restart":
                sink = LocalIdempotentSink(event_validator=validator); first = IntegratedPassiveExporter(sink, root, batch_size=50, event_validator=validator)
                first.submit(event); second = IntegratedPassiveExporter(sink, root, batch_size=50, event_validator=validator); recovered = second.recover(); second.drain()
                passed = recovered == 1 and len(sink.events) == 1 and second.reconciliation()["pending_events"] == 0; effect = "durable_spool_recovered"
            elif name == "crash_after_ack_before_checkpoint":
                sink = LocalIdempotentSink(event_validator=validator); first = IntegratedPassiveExporter(sink, root, batch_size=50, crash_at="after_ack_before_checkpoint", event_validator=validator)
                first.submit(event)
                try: first.drain()
                except SimulatedCrash: pass
                second = IntegratedPassiveExporter(sink, root, batch_size=50, event_validator=validator); recovered = second.recover(); second.drain()
                passed = recovered == 1 and len(sink.events) == 1 and second.metrics["duplicate_delivery"] == 1; effect = "duplicate_delivery_deduplicated"
            else:
                sink = FaultInjectingSink(name, event_validator=validator); exporter = IntegratedPassiveExporter(sink, root, batch_size=50, event_validator=validator)
                exporter.submit(event); exporter.drain()
                if name in {"malformed_ack", "unknown_ack"}:
                    recovery = IntegratedPassiveExporter(sink, root, batch_size=50, event_validator=validator); recovery.recover(); recovery.drain()
                    passed = recovery.reconciliation()["pending_events"] == 0 and len(sink.events) == 1
                    effect = "ack_failed_closed_then_recovered"
                else:
                    passed = sink.injection_count > 0 and exporter.reconciliation()["pending_events"] == 0 and len(sink.events) == 1
                    effect = "injector_effect_and_bounded_recovery"
                injection = sink.injection_count
        except Exception as exc:
            effect = "sanitized_failure:" + type(exc).__name__; passed = False
        evidence = {"scenario_name": name, "registry_injector": definition.injector, "injection_count": injection, "observable_effect": bool(effect),
            "effect": effect, "oracle_passed": passed, "recovery_condition_met": passed, "unsupported": False, "passed": passed}
        evidence["evidence_sha256"] = digest(evidence); results.append(evidence)
    passed_count = sum(item["passed"] for item in results)
    unsupported = sum(item["unsupported"] for item in results)
    report = {"schema_version": "v031551_fault_results_v1", "fault_scenario_count": len(results), "fault_passed_count": passed_count,
        "fault_failed_count": len(results) - passed_count - unsupported, "fault_unsupported_count": unsupported, "fault_subset_passed": passed_count == len(FAULTS) == 12, "scenarios": results}
    write(REPORT / "fault_execution_results.json", report); return report


def contract_fixtures() -> dict:
    event = rows(RUNTIME / "events.jsonl")[0]; prediction = rows(RUNTIME / "predictions.jsonl")[0]
    index = {prediction["prediction_id"]: prediction}
    positives = []
    for event_type in ["decision_observation", "alert_emitted", "alert_continuation", "review_requested", "health_event", "drop_summary", "permanent_rejection_summary"]:
        fixture = json.loads(json.dumps(event)); fixture["event_type"] = event_type
        try: validate_v2(fixture, prediction_index=index); passed = True
        except ContractValidationError: passed = False
        positives.append({"event_type": event_type, "accepted": passed})
    mutations = {
        "unknown_candidate": ("candidate_ref.candidate_id", "v99999:0000000000000000", "candidate_not_registered"),
        "wrong_artifact_hash": ("candidate_ref.artifact_sha256", "0" * 64, "candidate_artifact_hash_mismatch"),
        "wrong_manifest_hash": ("candidate_ref.manifest_sha256", "0" * 64, "candidate_manifest_hash_mismatch"),
        "wrong_feature_contract": ("candidate_ref.feature_contract_sha256", "0" * 64, "feature_contract_mismatch"),
        "wrong_preprocessing_hash": ("candidate_ref.preprocessing_sha256", "0" * 64, "preprocessing_hash_mismatch"),
        "wrong_calibration_hash": ("candidate_ref.calibration_sha256", "0" * 64, "calibration_hash_mismatch"),
        "wrong_conformal_hash": ("candidate_ref.conformal_sha256", "0" * 64, "conformal_hash_mismatch"),
        "wrong_state_policy_hash": ("candidate_ref.state_policy_sha256", "0" * 64, "state_policy_hash_mismatch"),
        "wrong_registry_commitment": ("candidate_ref.registry_commitment_sha256", "0" * 64, "registry_commitment_mismatch"),
        "invalid_prediction_linkage": ("prediction_ref.prediction_sha256", "0" * 64, "prediction_linkage_mismatch"),
    }
    negatives = []
    for name, (path, value, expected) in mutations.items():
        fixture = json.loads(json.dumps(event)); cursor = fixture
        keys = path.split(".")
        for key in keys[:-1]: cursor = cursor[key]
        cursor[keys[-1]] = value
        code = None
        try: validate_v2(fixture, prediction_index=index)
        except ContractValidationError as exc: code = exc.code
        negatives.append({"fixture": name, "expected_error_code": expected, "actual_error_code": code, "rejected": code == expected})
    report = {"schema_version": "v031551_contract_fixtures_v1", "positive_fixture_count": 7, "positive_passed_count": sum(item["accepted"] for item in positives),
        "negative_fixture_count": len(negatives), "negative_rejected_count": sum(item["rejected"] for item in negatives), "positives": positives, "negatives": negatives,
        "fixtures_excluded_from_canonical_reconciliation": True, "contract_fixture_passed": all(item["accepted"] for item in positives) and all(item["rejected"] for item in negatives)}
    write(REPORT / "contract_fixture_report.json", report); return report


def aggregate(faults: dict, fixtures: dict) -> None:
    runtime = read(RUNTIME / "integrated_runtime_report.json"); event = read(RUNTIME / "event_manifest.json"); captures = read(RUNTIME / "capture_integrity_report.json")
    predictions = read(RUNTIME / "prediction_integrity_report.json"); provenance = read(RUNTIME / "feature_provenance_report.json")
    from ml.experiments.v0_3_15_5_1.run_campaign import verify_delivery, _verified_stream

    stream, _ = _verified_stream()
    percentiles = verify_delivery(runtime, stream)
    write(REPORT / "capture_integrity_report.json", captures); write(REPORT / "prediction_integrity_report.json", predictions); write(REPORT / "feature_provenance_report.json", provenance)
    write(REPORT / "integrated_runtime_report.json", runtime)
    matching = (runtime["event_sets_equal"] and runtime["source_event_count"] == event["source_event_count"]
                and runtime["canonical_pending_event_count"] == runtime["unaccounted_drop_count"] == 0)
    write(REPORT / "source_sink_reconciliation_report.json", {"event_sets_equal": runtime["event_sets_equal"],
                                                       "source_sink_reconciliation_passed": matching})
    if (runtime.get("scope") != "local_batch_submit_and_drain"
            or runtime["batch_samples_sha256"] != sha(RUNTIME / "batch_samples.jsonl")):
        raise ValueError("unverified_batch_samples")
    write(REPORT / "exact_latency_report.json", {
        "scope": runtime["scope"], "batch_count": runtime["batch_count"],
        "batch_percentiles_ms": percentiles,
        "capture_to_sink_p95_ms": None, "capture_to_sink_p99_ms": None,
        "exact_latency_policy_passed": False, "status": "NOT_ESTIMABLE"})
    write(REPORT / "resource_report.json", {
        "throughput_events_s": runtime["throughput_events_s"],
        "process_tree_cpu_average_percent": None, "peak_rss_mib": None,
        "performance_policy_passed": False, "resource_policy_passed": False,
        "status": "NOT_ESTIMABLE", "reason": "process_tree_not_monitored"})
    raw_ack = RUNTIME / "raw_ack/raw_ack.jsonl"
    targets = {"event_sample": rows(RUNTIME / "events.jsonl")[0], "registry": read(ROOT / "collectors/shadow/contracts/candidate_registry_v1.json"),
        "provenance_report": provenance, "runtime_report": runtime, "fault_report": faults, "ack_sample": rows(raw_ack)[0]}
    findings = sum((_privacy_findings(value) for value in targets.values()), [])
    negative_values = [{"label": "attack"}, {"feature_vector": [1]}, {"password": "secret"}, {"ip_address": "192.0.2.1"}, {"hostname": "host"}, {"email": "a@example.invalid"}, {"authorization": "bearer x"}, {"filesystem_path": "C:\\Users\\name\\x"}]
    detection = sum(bool(_privacy_findings(value)) for value in negative_values)
    write(REPORT / "privacy_report.json", {
        "targets": sorted(targets), "privacy_finding_count": len(findings),
        "negative_fixture_count": len(negative_values), "negative_fixture_detection_rate": detection / len(negative_values),
        "sample_passed": not findings and detection == len(negative_values),
        "privacy_policy_passed": None})


def main() -> int:
    faults = run_faults(); fixtures = contract_fixtures(); aggregate(faults, fixtures)
    print(json.dumps({"faults": faults["fault_passed_count"], "fixtures_passed": fixtures["contract_fixture_passed"]}))
    return 0 if faults["fault_subset_passed"] and fixtures["contract_fixture_passed"] else 1


if __name__ == "__main__": raise SystemExit(main())
