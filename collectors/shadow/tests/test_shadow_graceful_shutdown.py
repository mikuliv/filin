from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_graceful_shutdown(self):
        self.check_retry_limits()
        self.assertEqual(load("fail_safe_audit.json")["first_alert_lost_count"], 0)
