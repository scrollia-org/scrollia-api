"""Tell the owner's phone, through ntfy, that readers reported something.

Anyone can report, and the topic also carries the money alarms of
donations/alerts.py: a flood of reports must not bury those. So one message goes
out at once and the next ones wait an hour; reports made meanwhile share the
message sent at its end. ntfy is an outside service: only counts, never names or
texts. Without the `ntfy-topic` file alerts are off.
"""
from __future__ import annotations

import sys
import threading
import time

import accounts
from donations import alerts

PAUSE = 3600        # seconds between messages
RETRY = 300         # after a failed one

_lock = threading.Lock()
_timer: threading.Timer | None = None
_not_before = 0.0


def reported() -> None:
    """Something was reported: a message will go out, now or when the pause ends."""
    global _timer
    with _lock:
        if _timer is not None or not alerts.topic():
            return
        _timer = threading.Timer(max(0.0, _not_before - time.monotonic()), _send)
        _timer.daemon = True
        _timer.start()


def _send() -> None:
    global _timer, _not_before
    with _lock:  # Before counting: a report from here on asks for another message
        _timer = None
        _not_before = time.monotonic() + PAUSE
    try:
        comments = sum(1 for c in accounts.reported() if not c["hidden"])  # The hidden ones are settled
        alerts.send(alerts.topic(), "Scrollia: reports to review",
                    f"Comments: {comments}. Readers: {len(accounts.reported_readers())}.", "default")
    except (OSError, ValueError) as exc:
        print(f"report alerts: {type(exc).__name__}", file=sys.stderr)  # The error could name the topic
        with _lock:
            _not_before = time.monotonic() + RETRY
        reported()
