from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_sink_idempotency(self):
        self.check_delivery()
