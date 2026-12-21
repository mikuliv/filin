from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_exporter(self):
        self.check_delivery()
        self.assertEqual(load("fail_safe_audit.json")["unaccounted_drop_count"], 0)
