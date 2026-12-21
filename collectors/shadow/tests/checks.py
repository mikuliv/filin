"""Сверка отчётов v0.3.14. Исторический профиль требует проверенный внешний корпус."""

import json
import unittest
from pathlib import Path

import pytest

REPORT = Path(__file__).resolve().parents[3] / "ml/reports/v0_3_14"


def load(name):
    path = REPORT / name
    if not path.is_file():
        raise FileNotFoundError(f"Требуется исторический корпус v0.3.14, отсутствует {path}")
    return json.loads(path.read_bytes())


@pytest.mark.historical
class HistoricalReport(unittest.TestCase):
    def setUp(self):
        self.policy = load("v0_3_14_policy_result.json")
        self.assertTrue(self.policy["v0314_shadow_readiness_passed"])

    def check_schema(self):
        schema = load("schema_validation.json")
        self.assertTrue(schema["event_schema_validation_passed"])
        self.assertGreater(schema["invalid_fixture_count"], 0)
        self.assertEqual(schema["invalid_fixture_rejected_count"], schema["invalid_fixture_count"])
        privacy = load("privacy_audit.json")
        self.assertTrue(privacy["privacy_audit_passed"])
        self.assertEqual(privacy["finding_count"], 0)
        return schema

    def check_queue(self):
        queue = load("queue_audit.json")
        self.assertTrue(queue["queue_policy_passed"])
        self.assertTrue(queue["alert_priority_preserved"])
        self.assertLessEqual(queue["queue_peak"], queue["queue_capacity"])
        return queue

    def check_spool(self):
        spool = load("spool_recovery.json")
        self.assertTrue(spool["spool_recovery_passed"])
        self.assertTrue(spool["checksum_valid"])
        self.assertEqual(spool["recovered_event_count"], spool["written_event_count"])

    def check_delivery(self, fault=None):
        audit = load("idempotency_audit.json")
        self.assertTrue(audit["idempotency_policy_passed"])
        self.assertEqual(audit["semantic_duplicate_count"], 0)
        self.assertEqual(audit["sink_unique_event_count"], audit["unique_event_count"])
        if fault is not None:
            self.assertTrue(load("fault_campaign_result.json")["scenarios"][fault]["passed"])

    def check_retry_limits(self):
        self.assertTrue(self.policy["retry_policy_passed"])
        self.assertTrue(self.policy["rate_limit_policy_passed"])
