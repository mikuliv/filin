from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_checkpoint(self):
        crash = load("crash_consistency.json")
        self.assertTrue(crash["crash_consistency_passed"])
        self.assertFalse(crash["checkpoint_skipped_uncommitted_event"])
