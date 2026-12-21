import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import pytest

from collectors.shadow.canonical import canonical_bytes
from collectors.shadow.event_model import generate
from collectors.shadow.hash_chain import verify
from collectors.shadow.in_memory_sink import InMemorySink
from collectors.shadow.privacy import validate as privacy_validate
from collectors.shadow.queue import BoundedEventQueue
from collectors.shadow.schema_validator import validate
from collectors.shadow.spool import BoundedSpool, SpoolCorruption
from collectors.shadow.tests import behavioral_helpers, checks


class EventCases:
    def test_timestamp_not_in_canonical_identity(self):
        event = self.events()[0]
        changed = dict(event, event_created_at="2099-01-01T00:00:00Z")
        self.assertEqual(canonical_bytes(event, identity=True), canonical_bytes(changed, identity=True))

    def test_schema_missing_required_rejected(self):
        event = self.events()[0]
        self.assertTrue(validate(event))
        del event["event_id"]
        with self.assertRaisesRegex(ValueError, "schema_validation_failed.*event_id"):
            validate(event)

    def test_sink_deduplicates(self):
        event = self.events()[0]
        sink = InMemorySink()
        self.assertEqual(sink.send(event)["status"], "accepted")
        self.assertEqual(sink.send(event)["status"], "duplicate_accepted")
        self.assertEqual((len(sink.events), sink.duplicates), (1, 1))

    def test_modified_event_detected(self):
        rows = self.events()
        self.assertTrue(verify(rows)["valid"])
        rows[0]["primary_state"] = "modified"
        result = verify(rows)
        self.assertFalse(result["valid"])
        self.assertIn({"index": 0, "reason": "modified_event"}, result["violations"])

    def test_missing_chain_link_detected(self):
        rows = self.events()
        self.assertTrue(verify(rows)["valid"])
        index = next(i for i, row in enumerate(rows) if row["previous_event_hash"])
        rows[index]["previous_event_hash"] = None
        result = verify(rows)
        self.assertFalse(result["valid"])
        self.assertIn({"index": index, "reason": "wrong_previous_hash"}, result["violations"])

    def test_queue_is_bounded(self):
        queue = BoundedEventQueue(2)
        for event in self.events()[:3]:
            queue.put(event)
        self.assertEqual((len(queue), queue.dropped), (2, 1))

    def test_alert_priority_wins(self):
        rows = self.events()
        observation = next(e for e in rows if e["event_type"] == "decision_observation")
        alert = next(e for e in rows if e["event_type"] == "alert_emitted")
        queue = BoundedEventQueue(1)
        self.assertTrue(queue.put(observation))
        self.assertTrue(queue.put(alert))
        self.assertEqual(queue.dropped, 1)
        self.assertEqual(queue.get(), alert)

    def test_spool_corruption_detected(self):
        with tempfile.TemporaryDirectory() as folder:
            spool = BoundedSpool(folder)
            event = self.events()[0]
            self.assertTrue(spool.write(event))
            self.assertEqual(spool.recover(), [event])
            next(Path(folder).glob("*.event")).write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(SpoolCorruption, "spool_parse_error"):
                spool.recover()

    def test_event_id_is_deterministic(self):
        ids = [e["event_id"] for e in self.events()]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(ids, [e["event_id"] for e in self.events()])

    def test_action_authority_absent(self):
        for event in self.events():
            self.assertEqual(event["action_authority"], "none")
            self.assertFalse(event["enforcement_allowed"])


class RequiredCases(EventCases, unittest.TestCase):
    def events(self):
        return behavioral_helpers.events(3, alert=True)

    def test_forbidden_token_rejected(self):
        with self.assertRaisesRegex(ValueError, "forbidden_key:.*token"):
            privacy_validate({"token": "fixture"})

    def test_raw_ip_rejected(self):
        with self.assertRaisesRegex(ValueError, "forbidden_pattern_"):
            privacy_validate({"message": "192.0.2.1"})

    def test_raw_feature_vector_rejected(self):
        with self.assertRaisesRegex(ValueError, "forbidden_key:.*feature_vector"):
            privacy_validate({"feature_vector": [1]})


@pytest.mark.historical
class HistoricalRequiredCases(EventCases, unittest.TestCase):
    def events(self):
        path = checks.REPORT.parent / "v0_3_13/immutable_prediction_manifest.json"
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(digest, "f31bc969f3c014561d15de4861104b0cff3c9b4135eb8e565bb7d84d68e94591")
        return generate(
            json.loads(data)["records"][:20],
            "5ede6f9365a45766d0d89ef5b25e08f4fd1bfd7c5b47a0e47f300bba5aa750f7",
            digest,
        )
