from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_event_size(self):
        self.assertTrue(self.check_schema()["event_size_policy_passed"])
