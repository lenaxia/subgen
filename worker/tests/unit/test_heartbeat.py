"""Watchdog heartbeat: the only defense against a process wedge that
freezes all threads while the HTTP responder still answers probes (seen
in production: model download stalled 9h, zero visibility)."""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from dispatcher.heartbeat import Heartbeat


class TestHeartbeat:
    def test_touch_then_within_timeout_no_exit(self):
        exits = []
        hb = Heartbeat(timeout_s=10.0, _exit=lambda code: exits.append(code))
        hb.touch()
        hb._check()
        assert exits == []

    def test_stale_heartbeat_exits_process(self):
        exits = []
        clock = {"t": 100.0}
        hb = Heartbeat(timeout_s=10.0, clock=lambda: clock["t"], _exit=lambda code: exits.append(code))
        hb.touch()
        clock["t"] += 11.0
        hb._check()
        assert exits == [1], "stale heartbeat must exit(1) for k8s restart"

    def test_touch_resets_staleness(self):
        exits = []
        clock = {"t": 100.0}
        hb = Heartbeat(timeout_s=10.0, clock=lambda: clock["t"], _exit=lambda code: exits.append(code))
        hb.touch()
        clock["t"] += 8.0
        hb.touch()
        clock["t"] += 8.0
        hb._check()
        assert exits == [], "each touch restarts the staleness window"

    def test_zero_timeout_disables_watchdog(self):
        exits = []
        clock = {"t": 100.0}
        hb = Heartbeat(timeout_s=0, clock=lambda: clock["t"], _exit=lambda code: exits.append(code))
        hb.start()
        clock["t"] += 9999.0
        time.sleep(0.2)
        hb.stop()
        assert exits == [], "disabled watchdog never exits"

    def test_watchdog_thread_exits_on_staleness(self):
        exits = []
        clock = {"t": 100.0}
        hb = Heartbeat(timeout_s=2.0, clock=lambda: clock["t"], _exit=lambda code: exits.append(code), poll_s=0.1)
        hb.start()
        clock["t"] += 3.0
        deadline = time.time() + 5
        while not exits and time.time() < deadline:
            time.sleep(0.05)
        hb.stop()
        assert exits == [1]

    def test_thread_safety(self):
        hb = Heartbeat(timeout_s=60.0)
        threads = [threading.Thread(target=hb.touch) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        hb._check()
