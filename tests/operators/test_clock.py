# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
"""Offline checks for the suite's own timing (no cluster): deadlines must survive a wall-clock jump."""
import pathlib
import time
import unittest
from unittest import mock

import nx

HERE = pathlib.Path(__file__).resolve().parent


class WallClockJump(unittest.TestCase):
    def test_wait_until_survives_wall_clock_jump(self):
        # Each wall-clock read jumps 10 minutes, as after a VM suspend; the condition holds on the third poll.
        wall = iter(range(0, 10**6, 600))
        polls = iter([False, False, True])
        with mock.patch.object(time, "time", side_effect=lambda: float(next(wall))):
            self.assertTrue(nx.wait_until(lambda: next(polls), 90, "condition", interval=0))

    def test_suite_measures_time_with_the_monotonic_clock(self):
        offenders = [f"{p.name}:{n}" for p in sorted(HERE.glob("*.py")) if p.name != "test_clock.py"
                     for n, line in enumerate(p.read_text().splitlines(), 1) if "time.time(" in line]
        self.assertEqual(offenders, [], "use time.monotonic() for deadlines and durations")


if __name__ == "__main__":
    unittest.main()
