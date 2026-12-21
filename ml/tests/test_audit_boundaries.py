import pytest

from ml.analysis.v0310_contamination_audit import audit
from ml.experiments.v0_3_15_4 import train_candidate


def test_unobserved_boundaries_and_pending_reset(tmp_path):
    result = audit(tmp_path / "empty.json")
    assert result["status"] == "NOT_ASSESSED" and not result["contamination_audit_passed"]
    assert result["cross_episode_contamination_count"] is None
    rows = [dict(run_id=r, episode_id=e, sequence=s, state_before="observing")
            for r, e, s in [(1, 1, 1), (1, 1, 5), (1, 2, 6), (2, 1, 1)]]
    assert audit(tmp_path / "reset.json", rows)["contamination_audit_passed"]
    for i in [1, 2, 3]:
        changed = [dict(row) for row in rows]
        changed[i]["state_before"] = "pending:beacon"
        assert audit(tmp_path / f"leak-{i}.json", changed)["status"] == "FAILED"


def test_locked_candidate_rejected_before_data_access(monkeypatch):
    monkeypatch.setattr(train_candidate, "feature_rows", lambda: pytest.fail("training data accessed"))
    with pytest.raises(RuntimeError, match="must_not_be_retrained"):
        train_candidate.main()


def test_shadow_predictor_rejects_modified_file_before_loading(tmp_path, monkeypatch):
    from collectors.shadow_trial import pipeline

    path = tmp_path / "model.joblib"
    path.write_bytes(b"corrupted")
    monkeypatch.setattr(pipeline.joblib, "load", lambda _: pytest.fail("unverified deserialization"))
    with pytest.raises(ValueError, match="trial_artifact_integrity"):
        pipeline.OnlinePredictor(path)


def test_active_model_binds_named_sensor_features_to_the_frozen_order():
    import json
    from pathlib import Path
    from ml.experiments.v0_3_15_4.model_integrity import FEATURES, active_frame

    recipe = Path(__file__).resolve().parents[1] / "reports/v0_4_6/frozen_recipe.json"
    order = json.loads(recipe.read_bytes())["feature_order"]
    row = {name: index for index, name in enumerate(FEATURES)}
    frame = active_frame([row])
    assert list(frame.columns) == order and frame.iloc[0].to_dict() == row
    with pytest.raises(ValueError, match="feature_set"):
        active_frame([{**row, "extra": 0}])
    with pytest.raises(ValueError, match="non_finite"):
        active_frame([{**row, order[0]: float("nan")}])


def test_missing_history_requires_review(monkeypatch):
    from tools.licensing import audit_file_provenance as provenance

    monkeypatch.setattr(provenance, "first_seen", lambda: {})
    monkeypatch.setattr(provenance, "git", lambda *args: "README.md\0")
    monkeypatch.setattr(provenance, "canonical_sha256_many", lambda *args: {"README.md": "a" * 64})
    errors, result = provenance.audit()
    assert errors == [{"code": "missing_introduction", "path": "README.md"}]
    assert result["review_required_count"] == 1
    assert "first_commit" not in result["files"][0]
