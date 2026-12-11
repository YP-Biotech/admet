"""Generation guards use positive observations and can only pause."""
import unittest
from unittest.mock import Mock, patch

import numpy as np

from admet.guards import Guard, GuardTrip


class GuardTests(unittest.TestCase):
    def test_missing_frames_and_legacy_guard_actions(self):
        engine = Mock()
        engine.preview_frame.return_value = None
        guard = Guard(engine, {}, {"fps": 1, "frames": True, "budget": True, "scale": True,
                                  "pressure": {"action": "estop"}}, True)
        self.assertEqual(guard.limits, {"drift": 10.0})                       # the walls only when asked for
        guard.check()
        self.assertEqual(Guard(engine, {}, {"walls": True}, True).limits, {"walls": 8.0, "drift": 10.0})
        self.assertEqual(Guard(engine, {}, {"walls": 12, "drift": False}, True).limits, {"walls": 12.0})
        self.assertEqual(Guard(engine, {}, {"walls": {"limit": 6, "hold_s": 1}}, False).limits, {"drift": 10.0})

    def test_only_sustained_wall_displacement_pauses(self):
        engine = Mock()
        guard = Guard(engine, {}, {"walls": {"action": "repeat_step"}}, True)
        now = [0]
        with patch("admet.guards.time.monotonic", lambda: now[0]):
            for second in range(20):
                frame = np.full((80, 60), 200, dtype=np.uint8)
                offset = 10 if second >= 10 else 0
                frame[[15 + offset, 65 + offset]] = 20
                engine.preview_frame.return_value = frame
                now[0] = second
                try:
                    guard.check()
                except GuardTrip as trip:
                    self.assertGreaterEqual(second, 13)
                    self.assertEqual(trip.event["action"], ["pause"])
                    return
        self.fail("sustained wall displacement was missed")
