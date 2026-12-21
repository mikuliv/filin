from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lab_console.app import create_app
from lab_console.config import Settings
from lab_console.v0473_validations import VALIDATION_TOKEN, V0473_VIEWS, validation_view

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "ml/reports/v0_4_7_3"


def load(name: str): return json.loads((REPORT / name).read_text(encoding="utf-8"))


def test_protocol_and_51_strict_contracts_exist() -> None:
    assert (ROOT / "incident_reconstruction/protocols/v0_4_7_3_protocol_r1.yaml").is_file()
    schemas = sorted((ROOT / "lab_console/contracts/v0_4_7_3").glob("*.schema.json"))
    assert len(schemas) == 51
    assert all(json.loads(path.read_text(encoding="utf-8"))["additionalProperties"] is False for path in schemas)


def test_archived_catalog_arithmetic() -> None:
    catalog, novelty, isolation = load("control_data_catalog.json"), load("scenario_novelty_assessment.json"), load("data_isolation_report.json")
    assert catalog["session_count"] == 36 and catalog["source_object_count"] == 6480 and catalog["scored_window_count"] == 6192
    assert catalog["real_data_input_count"] == catalog["personal_data_input_count"] == 0
    assert len(catalog["sessions"]) == catalog["session_count"]
    assert catalog["warmup_window_count"] + catalog["scored_window_count"] == catalog["source_object_count"]
    assert len(novelty["entries"]) == catalog["session_count"]
    assert len({item["domain"] for item in isolation["checks"]}) == len(isolation["checks"])


def test_missing_and_partial_comparison_never_establish_isolation(tmp_path, monkeypatch):
    from tools.lab_console import v0473_stage as stage

    monkeypatch.setattr(stage, "ROOT", tmp_path)
    row = {"object_token": "row", "capture_token": "cap", "session_token": "s", "features": {"x": 1}}
    catalog = {"sessions": [{"scenario_token": "demo", "session_token": "s"}]}
    novelty, isolation = stage.novelty_and_isolation([row], catalog)
    assert novelty["status"] == isolation["status"] == "NOT_ASSESSABLE"
    assert all(c["overlap_count"] is None for c in isolation["checks"])
    # Нарушение находится во втором пакете. Чтение только первого пропустит его.
    root = tmp_path / "runtime/lab_console/v0_4_7/validations"
    for name in ("blind-1", "blind-2"):
        path = root / name / "inference/input-package.json"
        path.parent.mkdir(parents=True)
        other = {**row, "object_token": "other", "features": {"x": 2}}
        path.write_text(json.dumps({"rows": [other if name == "blind-1" else row]}), encoding="utf-8")
    _, isolation = stage.novelty_and_isolation([row], catalog)
    by_domain = {c["domain"]: c for c in isolation["checks"]}
    assert isolation["status"] == "failed"
    assert by_domain["object_id"]["overlap_count"] == 1
    assert by_domain["normalized_feature_row"]["status"] == "failed"
    assert by_domain["derived_copy"]["status"] == "NOT_ASSESSABLE"


def test_archived_role_and_blindness_declarations() -> None:
    roles, blindness = load("role_assignments.json"), load("blindness_report.json")
    assert len(roles["roles"]) == 5 and roles["technical_separation_enforced"] is True
    inference = next(row for row in roles["roles"] if row["role"] == "inference_operator")
    assert inference["label_access"] is False
    assert blindness["status"] == "passed" and blindness["pre_unlock_label_access_count"] == 0


def test_archived_commitment_and_unlock_counts_agree() -> None:
    commitments, unlock = load("prediction_commitments.json"), load("label_unlock_record.json")
    assert len(commitments) == 2 and all(row["created_before_label_unlock"] and row["frozen"] for row in commitments)
    assert unlock["prediction_commitment_count"] == 2 and unlock["unlock_count"] == 1 and unlock["invalid_unlock_count"] == 0


def test_archived_recovery_claim_has_no_declared_losses() -> None:
    recovery = load("inference_recovery_record.json")
    assert recovery["status"] == "recovered" and recovery["result_identical_to_uninterrupted_reference"] is True
    assert recovery["loss_count"] == recovery["duplicate_count"] == 0


def test_recompute_metrics_from_published_confusion_counts() -> None:
    for participant in load("evaluation_bundle.json")["participants"].values():
        scores = participant["metrics"]
        matrix = scores["confusion_matrix"]["values"]
        total = sum(sum(row) for row in matrix)
        assert total == 6192
        hits = sum(row[i] for i, row in enumerate(matrix))
        assert hits / total == pytest.approx(scores["accuracy"])
        recall = [row[i] / sum(row) for i, row in enumerate(matrix) if i]
        assert sum(recall) / len(recall) == pytest.approx(scores["attack_macro_recall"])


def test_replayed_criteria_do_not_use_constants_for_missing_review():
    from tools.lab_console.v0473_stage import source_criterion_results

    participants = load("evaluation_bundle.json")["participants"]
    active, proposal = (participants[key]["metrics"] for key in ("active_candidate", "proposal"))
    resolution = load("previous_failure_resolution_assessment.json")["assessments"]
    unresolved = sum(row["unresolved_issue"] for row in resolution)
    process = {"unresolved_critical_difference_count": unresolved, "unresolved_previous_failure_count": unresolved}
    rows = source_criterion_results(process, active, proposal)
    failures = {row["source"] for row in rows if row["status"] == "failed"}
    assert failures == {row["source"] for row in load("blind_acceptance_gate.json")["results"]
                        if row["status"] == "failed"}
    assert next(r for r in rows if r["source"].endswith("-manual_review"))["status"] == "NOT_ASSESSABLE"
    mutated = source_criterion_results(process, active, {**proposal, "attack_macro_recall": 0.94})
    changed = {a["source"] for a, b in zip(rows, mutated) if a["status"] != b["status"]}
    assert changed == {"blind-gate-14-proposal_attack_macro_recall", "corrective-gate-09-attack_macro_recall"}


def test_negative_scientific_result_is_preserved_honestly() -> None:
    decision, resolution = load("final_decision.json"), load("previous_failure_resolution_assessment.json")
    assert decision["decision"] == "failed_validation" and decision["v0_4_7_3_procedure_passed"] is True
    assert decision["internal_blind_validation_passed"] is decision["v0_4_8_allowed"] is False
    assert decision["next_allowed_stage"] == "v0.4.7.4" and decision["candidate_registration_performed"] is False
    assert resolution["previous_failure_count"] == 6 and resolution["resolved_previous_failure_count"] == 3


@pytest.mark.parametrize(("version", "positive", "negative"), [
    ("v0_4_6", 120, 200), ("v0_4_7_1", 96, 160),
    ("v0_4_7_2", 136, 224), ("v0_4_7_3", 160, 280),
])
def test_generated_expectations_are_never_counted_as_executions(version, positive, negative):
    from tools.lab_console.historical_campaigns import classify, summarize

    rows = list(classify(REPORT.parent / version))
    assert len({item["scenario_id"] for item in rows}) == positive + negative
    assert sum(item["kind"] == "positive" for item in rows) == positive
    assert all(row["status"] == "GENERATED_EXPECTATION" for row in rows)
    assert all(row["expected"] and not row["evidence"] for row in rows)
    assert summarize(rows)["verified_executions"] == 0


def test_reject_manifest_mutations_for_the_right_reason(tmp_path):
    from tools.lab_console import verify_v0473

    file = tmp_path / "row.json"
    file.write_bytes(b"{}")
    entry = {"path": file.name, "sha256": hashlib.sha256(b"{}").hexdigest()}
    assert verify_v0473.entry_error(tmp_path, entry) is None
    file.write_bytes(b"[]")
    assert verify_v0473.entry_error(tmp_path, entry) == "bundle_entry_mismatch:row.json"
    assert verify_v0473.entry_error(tmp_path, {**entry, "path": "../row.json"}) == "path_traversal"
    assert verify_v0473.entry_error(tmp_path, {**entry, "path": str(file)}) == "absolute_path"


def test_all_37_console_views_are_safe_and_russian() -> None:
    assert len(V0473_VIEWS) == 37
    for view in V0473_VIEWS:
        payload = validation_view(view)
        assert payload["view_label"] and payload["status"] == "Проверка не пройдена"
        assert payload["candidate_registration_allowed"] is payload["activation_allowed"] is payload["automatic_promotion_allowed"] is False
        assert payload["threshold_change_allowed"] is payload["retraining_allowed"] is payload["post_unlock_inference_allowed"] is False


def test_browser_and_read_api_expose_all_views(tmp_path: Path) -> None:
    app = create_app(Settings(token="v0473-test-token", runtime_dir=tmp_path), tmp_path / "console.sqlite3")
    client = TestClient(app)
    assert client.post("/login", data={"token": "v0473-test-token"}, follow_redirects=False).status_code == 303
    for view in V0473_VIEWS:
        page = client.get(f"/ui/v0473-validations/{view}")
        assert page.status_code == 200 and "v0473_blind_validation_v1" in page.text
    assert client.get("/api/console/v1/v0473-validations").status_code == 200
    assert client.get(f"/api/console/v1/v0473-validations/{VALIDATION_TOKEN}/evaluation").status_code == 200


def test_mutating_api_requires_csrf_strict_schema_and_state_order(tmp_path: Path) -> None:
    app = create_app(Settings(token="v0473-api-token", runtime_dir=tmp_path), tmp_path / "console.sqlite3"); client = TestClient(app)
    client.post("/login", data={"token": "v0473-api-token"})
    assert client.post("/api/console/v1/v0473-validations", json={"protocol_revision": "v0_4_7_3_protocol_r1", "role": "control_data_custodian"}).status_code == 403
    page = client.get("/ui/v0473-validations/summary").text
    import re
    match = re.search(r'data-csrf="([^"]+)"', page)
    assert match
    headers = {"x-csrf-token": match.group(1), "content-type": "application/json"}
    created = client.post("/api/console/v1/v0473-validations", headers=headers, json={"protocol_revision": "v0_4_7_3_protocol_r1", "role": "control_data_custodian"})
    assert created.status_code == 200
    body = created.json(); op = {"role": "control_data_custodian", "capability_token": body["capability_token"], "expected_revision": 0}
    assert client.post(f'/api/console/v1/v0473-validations/{body["validation_token"]}/run-active', headers=headers, json=op).status_code == 400
    assert client.post(f'/api/console/v1/v0473-validations/{body["validation_token"]}/validate', headers=headers, json=op).status_code == 200
    assert client.post("/api/console/v1/v0473-validations", headers=headers, json={"protocol_revision": "v0_4_7_3_protocol_r1", "role": "control_data_custodian", "extra": 1}).status_code == 422


def test_no_registration_activation_promotion_or_upload_routes(tmp_path) -> None:
    app = create_app(Settings(token="safe", runtime_dir=tmp_path), tmp_path / "routes.sqlite3")
    routes = {route.path for route in app.routes if "v0473" in route.path}
    assert not any(word in route for route in routes for word in ("register", "activate", "promote", "retrain", "threshold", "upload", "command"))


def test_manifest_is_self_consistent() -> None:
    manifest_path = REPORT / "v0_4_7_3_bundle_manifest.json"
    expected = (REPORT / "v0_4_7_3_bundle_manifest.sha256").read_text(encoding="ascii").split()[0]
    assert hashlib.sha256(manifest_path.read_bytes()).hexdigest() == expected
    for row in load("v0_4_7_3_bundle_manifest.json")["entries"]:
        assert hashlib.sha256((REPORT / row["path"]).read_bytes()).hexdigest() == row["sha256"]
