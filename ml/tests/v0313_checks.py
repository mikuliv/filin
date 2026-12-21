"""Сверка отчётов v0.3.13 в проверенном историческом корпусе."""

import hashlib
import json
from pathlib import Path

import yaml

from ml.experiments.v0_3_13.common import ATTACK_CLASSES

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "ml/reports/v0_3_13"
CFG = ROOT / "ml/experiments/v0_3_13"


def load(name):
    path = REPORT / name
    if not path.is_file():
        raise FileNotFoundError(f"Требуется исторический корпус v0.3.13, отсутствует {path}")
    return json.loads(path.read_bytes())


def check_stage(policy):
    timings = load("stage_timings.json")
    assert 0 < timings["prediction_wall_seconds"] <= timings["full_stage_wall_seconds"]
    assert 0 < timings["bootstrap_wall_seconds"] <= timings["full_stage_wall_seconds"]
    completion = yaml.safe_load((REPORT / "regression_bundle_completion.yaml").read_bytes())
    assert completion["stage_id"] == "v0.3.13" and completion["regression_bundle_complete"]
    assert completion["immutable_prediction_sha256"] == policy["immutable_prediction_sha256"]
    for field, name in (
        ("policy_result_sha256", "v0_3_13_policy_result.json"),
        ("regression_bundle_manifest_sha256", "regression_bundle_manifest.yaml"),
        ("immutable_prediction_sha256", "immutable_prediction_manifest.json"),
    ):
        assert hashlib.sha256((REPORT / name).read_bytes()).hexdigest() == completion[field], name


BREAKDOWNS = {
    "per_class_metrics": 5,
    "per_group_metrics": 5,
    "per_length_metrics": 4,
    "per_run_metrics": 10,
    "per_variant_metrics": 25,
}


def check_metrics(slug, policy):
    window = load("window_metrics.json")
    episode = load("episode_metrics.json")
    assert window["row_count"] == 700 and window["macro_f1"] >= 0.90
    assert episode["episode_count"] == 200 and episode["attack_episode_recall"] >= 0.90
    if slug == "calibration_metrics":
        actual = load("calibration_metrics.json")
        limits = yaml.safe_load((CFG / "metric_policy.yaml").read_bytes())["calibration"]
        for key in ("joint_ece", "joint_brier"):
            assert 0 <= actual[key] <= limits[key + "_max"], key
        assert policy["calibration_policy_passed"]
    elif slug == "controls":
        controls = load("control_metrics.json")
        assert controls["physical_order_control_completed"]
        assert controls["canonical_result_sha256"] == controls["reverse_input_result_sha256"]
        assert not controls["physical_order_metrics_affect_v0313_pass_fail"]
    elif slug == "conformal_metrics":
        values = load("conformal_metrics.json")
        assert values["empirical_coverage_overall"] >= 0.85
        assert min(values["coverage_per_class"].values()) >= 0.75
    elif slug == "stateful_metrics":
        state = load("stateful_metrics.json")
        assert state["first_alert_suppression_count"] == state["cross_run_contamination_count"] == 0
    elif slug in BREAKDOWNS:
        breakdown = load(slug + ".json")
        assert len(breakdown) == BREAKDOWNS[slug]
        if slug == "per_class_metrics":
            assert set(breakdown) == set(ATTACK_CLASSES)
            assert all(row["support_episodes"] == 20 for row in breakdown.values())
        else:
            rows = [r["episode"] if slug == "per_run_metrics" else r for r in breakdown.values()]
            expected = 100 if slug == "per_variant_metrics" else episode["episode_count"]
            assert sum(r["episode_count"] for r in rows) == expected


def check(slug: str):
    policy = load("v0_3_13_policy_result.json")
    assert policy["v0313_holdout_completed"] is True
    if slug in {
        "campaign_counts", "seed_uniqueness", "episode_balance", "attack_class_balance",
        "benign_variant_balance", "episode_lengths", "condition_independence", "environment_profiles",
    }:
        campaign = load("campaign_integrity.json")
        assert (campaign["run_count"], campaign["marker_count"], campaign["scored_rows"],
                campaign["warmup_rows"], campaign["episode_count"]) == (10, 760, 700, 60, 200)
        assert len(set(campaign["seeds"])) == 10
        assert campaign["benign_episode_count"] == campaign["attack_episode_count"] == 100
        assert campaign["episode_length_counts"] == {"2": 50, "3": 50, "4": 50, "5": 50}
        assert all(campaign["episode_class_counts"][c] == 20 for c in ATTACK_CLASSES)
        assert list(campaign["benign_variant_counts"].values()) == [4] * 25
        assert len(set(campaign["environment_groups"])) == 5
        assert campaign["duplicate_run_configurations"] == 0
    elif slug in {"capture_counts", "capture_hashes", "capture_lock", "no_sensor_fallback"}:
        capture = load("capture_lock.json")
        assert capture["capture_count"] == capture["capture_hash_count"] == 760
        assert capture["duplicate_capture_hash_count"] == capture["missing_capture_count"] == 0
        assert capture["fallback_path_count"] == 0
    elif slug in {"activity_key", "causal_features", "episode_structure", "feature_schema",
                  "input_lock", "row_identity"}:
        feature = load("feature_integrity.json")
        assert feature["feature_count"] == 51 and feature["scored_row_count"] == 700
        assert feature["label_leakage_count"] == feature["future_leakage_count"] == 0
        if slug == "input_lock":
            assert load("holdout_input_lock.json")["feature_table_sha256"] == feature["feature_table_sha256"]
        else:
            field = "causal_feature" if slug == "causal_features" else slug
            assert feature[field + "_audit_passed"]
    elif slug in {"blind_access_audit", "blind_label_guard", "no_fit_guard",
                  "prediction_once", "prediction_resume"}:
        access = load("blind_access_audit.json")
        nofit = load("no_fit_audit.json")
        prediction = load("immutable_prediction_manifest.json")
        assert access["blind_access_audit_passed"] and nofit["no_fit_audit_passed"]
        assert prediction["record_count"] == len(prediction["records"]) == 700
        assert prediction["true_labels_included"] is False
        assert nofit["prediction_generation_count"] == 1
        assert nofit["fit_call_count"] == nofit["partial_fit_call_count"] == 0
    elif slug in {"causal_sort", "no_physical_order_fallback", "reverse_order_invariance",
                  "row_permutation_invariance", "worker_order_invariance"}:
        value = load("causal_order_invariance.json")
        assert value["causal_order_invariance_passed"] and value["profile_count"] == 7
        assert len(set(value["profile_hashes"].values())) == 1
    elif slug in BREAKDOWNS or slug in {"calibration_metrics", "conformal_metrics", "controls",
                                       "episode_metrics", "stateful_metrics", "window_metrics"}:
        check_metrics(slug, policy)
    elif slug == "bootstrap":
        assert load("bootstrap_intervals.json")["iterations"] == 5000
    elif slug in {"bundle_completion", "bundle_pre_manifest", "bundle_validation"}:
        assert load("regression_bundle_validation.json")["valid"] is True
        assert (REPORT / "regression_bundle_manifest.yaml").is_file()
        if slug == "bundle_pre_manifest":
            assert yaml.safe_load((REPORT / "regression_bundle_pre_manifest.yaml").read_bytes())["frozen_before_prediction"]
        elif slug == "bundle_completion":
            check_stage(policy)
    elif slug in {"performance_profile", "resource_monitor"}:
        assert load("stage_timings.json")["prediction_wall_seconds"] <= 120
        assert load("resource_summary.json")["sample_count"] > 0
    elif slug == "summary":
        text = (REPORT / "v0_3_13_summary.md").read_text(encoding="utf-8")
        assert "v0.3.13" in text and "## Conclusion" in text
    elif slug == "protocol_freeze":
        frozen = load("protocol_freeze.json")
        assert frozen["v0313_protocol_frozen"] and len(frozen["hashes"]["protocol"]) == 64
    elif slug in {"previous_stage_integrity", "candidate_integrity"}:
        previous = load("previous_stage_integrity.json")
        assert previous["v03122_positive_control_passed"] and previous["mismatches"] == {}
        assert previous["actual_hashes"] == previous["expected_hashes"]
    elif slug in {"catastrophic_failure", "episode_policy", "policy_result", "readiness",
                  "safety_policy", "stateful_policy", "variant_policy", "window_policy"}:
        assert policy["v0313_holdout_passed"] is True
        assert policy["candidate_ready_for_v0_3_14_shadow_readiness"] is True
        assert policy["candidate_ready_for_shadow_mode"] is False
        assert policy["sensor_ready_for_backend_integration"] is False
    elif slug == "checkpoint_resume":
        resume = load("resume_audit.json")
        assert resume["strict_resume_passed"] and not resume["prediction_repeated"]
        assert resume["immutable_prediction_sha256"] == policy["immutable_prediction_sha256"]
    elif slug == "scenario_independence":
        scenario = load("scenario_independence.json")
        assert not scenario["historical_seed_overlap"]
        assert scenario["unique_scenario_fingerprint_count"] == scenario["scenario_fingerprint_count"] == 200
    elif slug == "stage_runner":
        check_stage(policy)
    else:
        raise ValueError(f"Неизвестная проверка v0.3.13 {slug}")
