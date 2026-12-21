from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_rate_limit(self):
        self.check_retry_limits()
        self.assertTrue(load("rate_limit_audit.json")["rate_limit_policy_passed"])
