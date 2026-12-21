from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_duplicate_delivery(self):
        self.check_delivery("duplicate_delivery")
