from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_retry(self):
        self.check_retry_limits()
        self.assertTrue(load("retry_audit.json")["retry_policy_passed"])
