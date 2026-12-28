"""Alerts of reports: at once, without floods, losing none and naming nobody."""
import unittest
from unittest import mock

import report_alerts


class ReportAlertsTest(unittest.TestCase):
    def setUp(self):
        self.now, self.timers, self.sent = 1000.0, [], []
        test = self

        class Timer:
            def __init__(self, delay, run):
                self.delay, self.run = delay, run
                test.timers.append(self)

            def start(self):
                pass

        self.topic = mock.Mock(return_value="secret-topic")
        self.send = mock.Mock(side_effect=lambda *message: self.sent.append(message))
        for patch in (
            mock.patch.object(report_alerts, "_timer", None),
            mock.patch.object(report_alerts, "_not_before", 0.0),
            mock.patch.object(report_alerts.threading, "Timer", Timer),
            mock.patch.object(report_alerts.time, "monotonic", lambda: self.now),
            mock.patch.object(report_alerts.alerts, "topic", self.topic),
            mock.patch.object(report_alerts.alerts, "send", self.send),
            mock.patch.object(report_alerts.accounts, "reported", lambda: [
                {"name": "Kind Ana", "text": "Hola", "hidden": 0}, {"name": "Kind Eva", "text": "Spam", "hidden": 1}]),
            mock.patch.object(report_alerts.accounts, "reported_readers", lambda: []),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_one_message_at_once_and_the_rest_share_the_next(self):
        report_alerts.reported()
        self.assertEqual(self.timers[0].delay, 0)
        self.timers[0].run()
        self.now += 600
        for _ in range(50):
            report_alerts.reported()
        self.assertEqual([t.delay for t in self.timers], [0, 3000])
        self.now += 3000
        self.timers[1].run()
        self.assertEqual(len(self.sent), 2)

    def test_names_nobody(self):
        report_alerts.reported()
        self.timers[0].run()
        self.assertEqual(self.sent[0][2], "Comments: 1. Readers: 0.")

    def test_a_failed_message_is_tried_again(self):
        self.send.side_effect = OSError("https://ntfy.sh/secret-topic")
        report_alerts.reported()
        with mock.patch("sys.stderr") as err:
            self.timers[0].run()
        self.assertNotIn("secret-topic", str(err.mock_calls))
        self.assertEqual([t.delay for t in self.timers], [0, 300])

    def test_off_without_a_topic(self):
        self.topic.return_value = None
        report_alerts.reported()
        self.assertEqual(self.timers, [])


if __name__ == "__main__":
    unittest.main()
