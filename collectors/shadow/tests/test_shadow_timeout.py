from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_timeout(self):
        self.check_delivery("sink_timeout")
