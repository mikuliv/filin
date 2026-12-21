from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_event_hash_chain(self):
        self.check_schema()
        chain = load("hash_chain_audit.json")
        self.assertTrue(chain["event_hash_chain_passed"])
        self.assertFalse(chain["violations"])
