from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_queue(self):
        self.check_queue()
