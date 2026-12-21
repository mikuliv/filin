from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_schema_reject(self):
        self.check_schema()
        self.check_delivery("schema_rejection")
