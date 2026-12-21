from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_unknown_ack(self):
        self.check_delivery()
