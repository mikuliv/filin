from __future__ import annotations

import pytest

from ml.experiments.v0_3_17_1.stage_result import (
    historical_v0317_status,
    identity_status,
)


def test_tracked_contract_anchors_are_unchanged() -> None:
    anchors = identity_status()
    anchors.pop("candidate_artifact")
    assert len(anchors) == 6 and all(anchors.values())


@pytest.mark.historical
def test_candidate_and_contract_anchors_are_unchanged() -> None:
    assert all(identity_status().values())


def test_historical_v0317_critical_artifacts_are_unchanged() -> None:
    assert all(historical_v0317_status().values())
