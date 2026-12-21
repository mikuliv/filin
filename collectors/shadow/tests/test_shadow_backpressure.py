from collectors.shadow.queue import BoundedEventQueue
from collectors.shadow.tests.behavioral_helpers import events
from collectors.shadow.tests.checks import HistoricalReport, load


class ShadowCheck(HistoricalReport):
    def test_backpressure(self):
        queue = self.check_queue()
        audit = load("backpressure_audit.json")
        self.assertTrue(audit["backpressure_policy_passed"])
        self.assertTrue(queue["backpressure_policy_passed"])
        self.assertFalse(audit["source_availability_affected"])
        self.assertGreater(queue["stress_critical_watermark_count"], 0)
        self.assertGreaterEqual(
            queue["stress_high_watermark_count"], queue["stress_critical_watermark_count"]
        )


def test_watermarks_reject_overflow_and_accept_after_drain():
    queue = BoundedEventQueue(capacity=4, high=0.5, critical=0.75)
    rows = events(5)
    for row in rows[:4]:
        assert queue.put(row)
    assert not queue.put(rows[4])
    report = queue.report()
    assert report["queue_peak"] == 4
    assert report["high_watermark_count"] == 3
    assert report["critical_watermark_count"] == 2
    assert report["dropped_event_count"] == 1
    assert queue.get() == rows[0]
    assert queue.put(rows[4])
    assert [queue.get() for _ in range(4)] == rows[1:]
