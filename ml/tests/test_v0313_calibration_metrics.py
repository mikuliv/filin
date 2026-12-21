import json
import math
import unittest
from unittest.mock import patch

import pytest

from ml.experiments.v0_3_13.calibration_evaluation import extract
from ml.experiments.v0_3_13.common import CLASSES
from ml.experiments.v0_3_13.evaluate_window import evaluate
from ml.tests import v0313_checks as reports


@pytest.mark.historical
class CheckV0313(unittest.TestCase):
    def test_calibration_metrics(self):
        reports.check("calibration_metrics")
        summary = (reports.REPORT / "v0_3_13_summary.md").read_text(encoding="utf-8")
        calibration = summary.split("## Calibration\n", 1)[1].strip().splitlines()[0]
        self.assertEqual(reports.load("calibration_metrics.json"), json.loads(calibration))


class Calibration(unittest.TestCase):
    def test_confidence_and_accuracy_in_one_bin(self):
        # Один из двух одинаковых прогнозов верен. Brier усредняется по шести классам.
        probabilities = dict.fromkeys(CLASSES, 0.0)
        probabilities.update(benign=0.75, beacon=0.25)
        record = dict(
            top_class="benign",
            joint_class_probabilities=probabilities,
            conformal_set=["benign"],
            strong_evidence=False,
        )
        result = extract(evaluate(["benign", "beacon"], [record, record.copy()]))
        self.assertAlmostEqual(result["joint_ece"], 0.25)
        self.assertAlmostEqual(result["joint_brier"], 5 / 48)
        self.assertAlmostEqual(result["joint_log_loss"], -math.log(0.75 * 0.25) / 2)
        self.assertAlmostEqual(result["gate_brier"], 5 / 16)

    def test_failed_calibration_cannot_hide_behind_good_f1(self):
        fixture = {
            "v0_3_13_policy_result.json": {
                "v0313_holdout_completed": True, "calibration_policy_passed": True,
            },
            "window_metrics.json": {"row_count": 700, "macro_f1": 1.0},
            "episode_metrics.json": {"episode_count": 200, "attack_episode_recall": 1.0},
            "calibration_metrics.json": {"joint_ece": 0.10, "joint_brier": 0.10},
        }
        with patch.object(reports, "load", side_effect=fixture.__getitem__):
            reports.check("calibration_metrics")
            for key in ("joint_ece", "joint_brier"):
                with self.subTest(key=key), patch.dict(fixture["calibration_metrics.json"], {key: 0.101}):
                    with self.assertRaisesRegex(AssertionError, key):
                        reports.check("calibration_metrics")

