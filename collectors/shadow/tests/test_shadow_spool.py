from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_spool(self):
        self.check_spool()
