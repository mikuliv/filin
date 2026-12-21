from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_spool_recovery(self):
        self.check_spool()
