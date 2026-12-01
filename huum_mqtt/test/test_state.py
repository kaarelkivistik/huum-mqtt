"""DeviceState tests against real captured payloads (see PLAN.md).

Run: python3 -m unittest discover -s test   (from the huum-mqtt directory)
"""

import os
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huum import protocol as p  # noqa: E402
from huum.state import DeviceState  # noqa: E402

# Echo from UQ4 EU WiFi, firmware UQ4-4-2.2.1218-3a6ea3ae-4, 70 °C, 3 h.
ECHO_ON = p.parse_control(
    bytes.fromhex("07460000000003ebee0d6b1b190e6bebee0d6becc5ef1000")
)
SENSOR_IDLE = p.parse_sensor_reading(bytes.fromhex("0917003c26020000000000"))


class TestSessionExpiry(unittest.TestCase):
    def _heating(self, report: p.StateReport = ECHO_ON) -> DeviceState:
        state = DeviceState()
        state.apply_state_report(report)
        return state

    def test_still_heating_before_end(self):
        state = self._heating()
        state.expire(now=ECHO_ON.heating_ends_at - timedelta(seconds=1))
        self.assertTrue(state.heating)
        self.assertEqual(state.heating_ends_at, ECHO_ON.heating_ends_at)

    def test_off_once_end_passes(self):
        state = self._heating()
        state.expire(now=ECHO_ON.heating_ends_at)
        self.assertFalse(state.heating)
        self.assertIsNone(state.heating_ends_at)

    def test_no_end_time_is_left_alone(self):
        state = self._heating(replace(ECHO_ON, heating_ends_at=None))
        state.expire(now=ECHO_ON.heating_started_at + timedelta(days=1))
        self.assertTrue(state.heating)
        self.assertIsNone(state.heating_ends_at)

    def test_sensor_reading_expires_session(self):
        ended = datetime.now(tz=timezone.utc) - timedelta(minutes=1)
        state = self._heating(replace(ECHO_ON, heating_ends_at=ended))
        state.apply_sensor(SENSOR_IDLE)
        self.assertFalse(state.heating)
        self.assertIsNone(state.heating_ends_at)


if __name__ == "__main__":
    unittest.main()
