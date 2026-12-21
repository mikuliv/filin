from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_connection_reset(self):
        self.check_delivery("connection_reset_mid_batch")
