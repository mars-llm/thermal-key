"""Deterministic tests for the shared, I/O-free heat load ramp."""

import unittest

from thermal import ThermalLoadRamp


class ThermalLoadRampTests(unittest.TestCase):
    def test_start_requires_observing_the_lowest_level(self):
        ramp = ThermalLoadRamp()
        self.assertEqual(ramp.next_level(2, 2, room_deficit_c=3, now=0), 0)
        self.assertEqual(ramp.next_level(2, 2, room_deficit_c=3, now=60), 0)
        self.assertEqual(ramp.next_level(0, 2, room_deficit_c=3, now=70), 0)
        self.assertEqual(ramp.next_level(0, 2, room_deficit_c=3, now=130), 1)

    def test_rise_speed_changes_with_the_room_temperature(self):
        for deficit, seconds in ((2, 60), (1, 120), (0.5, 240)):
            with self.subTest(deficit=deficit):
                ramp = ThermalLoadRamp()
                for elapsed in range(0, seconds, 30):
                    self.assertEqual(ramp.next_level(0, 2, room_deficit_c=deficit, now=elapsed), 0)
                self.assertEqual(ramp.next_level(0, 2, room_deficit_c=deficit, now=seconds), 1)
                self.assertEqual(ramp.next_level(1, 2, room_deficit_c=deficit, now=seconds + 1), 1)

    def test_cooling_and_lost_coverage_reset_wait_and_allow_reductions(self):
        ramp = ThermalLoadRamp()
        def step(now, level=0, ceiling=2):
            return ramp.next_level(level, ceiling, room_deficit_c=3, now=now)

        self.assertEqual(step(0), 0)
        self.assertEqual(step(30, ceiling=0), 0)
        self.assertEqual(step(60), 0)
        self.assertEqual(step(200), 0)  # No inference from elapsed time without samples.
        self.assertEqual(step(260), 1)
        self.assertEqual(step(261, level=2, ceiling=0), 0)
        self.assertIsNone(step(262, level=None))
        self.assertEqual(step(263, level=1), 0)

    def test_room_target_preempts_higher_ceiling_and_invalid_values_reset(self):
        ramp = ThermalLoadRamp()
        ramp.next_level(0, 2, room_deficit_c=3, now=0)
        self.assertEqual(ramp.next_level(1, 2, room_deficit_c=0, now=60), 0)
        self.assertIsNone(ramp.next_level(1, 2, room_deficit_c=None, now=90))
