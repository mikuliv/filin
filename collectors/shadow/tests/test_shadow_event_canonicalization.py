from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_event_canonicalization(self):
        self.check_schema()
        self.assertTrue(load("replay_equivalence.json")["all_replay_profiles_semantically_equivalent"])
