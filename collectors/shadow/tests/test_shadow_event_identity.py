from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_event_identity(self):
        self.check_schema()
        self.assertEqual(load("source_reconciliation.json")["event_without_source_count"], 0)
