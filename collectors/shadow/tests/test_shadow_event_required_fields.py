from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_event_required_fields(self):
        schema = self.check_schema()
        self.assertTrue(all(case["rejected"] for case in schema["invalid_fixtures"]))
