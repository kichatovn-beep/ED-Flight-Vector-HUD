import time
import unittest
from unittest.mock import patch

import ed_flightvector_hud as module


class TransientFailureSource:
    def __init__(self):
        self.pid = 12345
        self.last_pid = 12345
        self.connection_status = "LIVE • TEST"
        self.calls = 0
        self.closed = False

    def read_sample(self):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("synthetic one-frame read failure")
        now = time.monotonic()
        return module.TelemetrySample(
            speed=42.0 + self.calls,
            sway=0.1,
            heave=-0.2,
            surge=0.3,
            pitch=0.0,
            roll=0.0,
            yaw=0.0,
            timestamp=now,
        )

    def diagnostics(self):
        return ["test source"]

    def close(self):
        self.closed = True


class FakeLogger:
    def __init__(self):
        self.events = []

    def event(self, **kwargs):
        self.events.append(kwargs)

    def sample(self, *args, **kwargs):
        return None

    def close(self):
        return None


class LiveLoopTests(unittest.TestCase):
    def test_worker_recovers_after_transient_read_exception(self):
        worker = module.TelemetryWorker(
            offsets={}, poll_hz=30, demo=False, state_reader=type("State", (), {"read": lambda self: {}})()
        )
        source = TransientFailureSource()
        worker.source = source
        with patch.object(module, "TelemetryCsvLogger", FakeLogger):
            worker.start()
            try:
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and worker.sample_count < 3:
                    time.sleep(0.01)
                self.assertGreaterEqual(source.calls, 3)
                self.assertGreaterEqual(worker.sample_count, 2)
                self.assertTrue(worker.is_alive())
                self.assertIsNotNone(worker.last_sample_time)
                self.assertEqual(worker.last_worker_error, "")
            finally:
                worker.stop()
                worker.join(timeout=2.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(source.closed)


if __name__ == "__main__":
    unittest.main()
