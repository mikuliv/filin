import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.schemas import IncidentCard, NetworkEvent
from app.incidents.service import IncidentService
from app.ml.inference import InferenceService
from app.rules.validator import validate_rule
from app.storage.repository import InMemoryIncidentRepository


class IncidentIntegrity(unittest.TestCase):
    def test_round_trip(self):
        service = IncidentService(InMemoryIncidentRepository(), InferenceService())
        for feature in ["unique_destination_ports", "periodic_beacon_score"]:
            with self.subTest(feature=feature):
                event = NetworkEvent(features={feature: 21}, protocol="audit: tcp")
                card = service.create_from_event(event, "unit")
                stored = IncidentCard.model_validate_json(service.get(card.incident_id).model_dump_json())
                self.assertEqual(stored.risk_level, "medium")
                self.assertEqual(stored.risk_level, stored.prediction.risk_level)
                self.assertEqual(yaml.safe_load(stored.sigma_rule)["detection"]["selection"]["Protocol"], event.protocol)
                result = validate_rule(stored.sigma_rule)
                self.assertEqual(result.status, "needs_review")
                self.assertIsNone(result.matched_events)

    def test_comments_are_not_a_detection(self):
        for text in ["# detection: condition:", "detection: [", "detection: {condition: missing}"]:
            self.assertEqual(validate_rule(text).status, "rejected")
