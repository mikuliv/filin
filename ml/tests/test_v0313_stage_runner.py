import unittest

import pytest

from ml.experiments.v0_3_13.common import CLASSES
from ml.experiments.v0_3_13.run_v0_3_13 import evaluate
from ml.tests.v0313_checks import check


@pytest.mark.historical
class CheckV0313(unittest.TestCase):
    def test_stage_runner(self):
        check("stage_runner")


class StageEvaluation(unittest.TestCase):
    def test_alert_is_in_second_window_even_with_reversed_input(self):
        records = []
        metadata = {}
        for order, label, state in (
            (1, "benign", "benign"),
            (2, "beacon", "pre_alert_pending:beacon"),
            (3, "beacon", "alert_emitted:beacon"),
        ):
            key = str(order)
            metadata[key] = dict(true_class=label, episode_class=label, episode_id=label)
            records.append(dict(
                benchmark_id="fixture", run_id="run", activity_key="activity",
                immutable_row_id=key, causal_order=order, top_class=label,
                joint_class_probabilities={c: float(c == label) for c in CLASSES},
                conformal_set=[label], primary_state=state, event_flags=[],
                strong_evidence=False, weak_evidence=label == "beacon",
            ))
        metrics, episodes = evaluate(records[::-1], metadata)
        self.assertEqual(metrics["row_count"], 3)
        self.assertEqual(metrics["episode"]["episode_count"], 2)
        self.assertEqual(metrics["episode"]["detection_by_first_window"], 0)
        self.assertEqual(metrics["episode"]["detection_by_second_window"], 1)
        self.assertEqual(metrics["stateful"]["pre_alert_pending_count"], 1)
        self.assertEqual(metrics["stateful"]["alert_emitted_count"], 1)
        self.assertEqual({e["label"]: e["alert_window"] for e in episodes},
                         {"benign": None, "beacon": 2})

        records[2]["causal_order"] = 2
        with self.assertRaisesRegex(ValueError, "Duplicate causal order"):
            evaluate(records, metadata)

