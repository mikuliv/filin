from collectors.shadow.tests.checks import HistoricalReport


class ShadowCheck(HistoricalReport):
    def test_event_forbidden_fields(self):
        self.check_schema()
