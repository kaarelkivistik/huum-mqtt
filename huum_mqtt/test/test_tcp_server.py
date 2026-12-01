"""Integration test: drive the asyncio TCP server with a fake controller.

Feeds real captured frames and checks the server parses them, fires callbacks,
replies to the handshake with a 0x02, and (through wire()) keeps device state
in sync.
"""

import asyncio
import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from huum import protocol as p  # noqa: E402
from huum.tcp_server import HuumTcpServer  # noqa: E402

HANDSHAKE = bytes.fromhex(
    "0b80f3da4cea0c0000000000000000000000000000000000000000000000"
    "00005551342d342e342e31382e302d35633161346337352d313600000000"
    "00005551342e3220455520576946690000"
)
STATE_START = bytes.fromhex("084700000000034638c96a5646c96a4738c96a000000000100")
STATE_STOP = bytes.fromhex("0847000000000300000000000000008538c96a000000000100")
SENSOR_IDLE = bytes.fromhex("0917003c26020000000000")
# Echo from UQ4 EU WiFi, firmware UQ4-4-2.2.1218-3a6ea3ae-4, 70 °C, 3 h.
CTRL_ON_ECHO = bytes.fromhex("07460000000003ebee0d6b1b190e6bebee0d6becc5ef1000")


class FakeBridge:
    duration_hours = 3

    def __init__(self):
        self.avail = []
        self.state_publishes = 0

    async def publish_availability(self, online):
        self.avail.append(online)

    async def publish_discovery(self):
        pass

    async def publish_state(self):
        self.state_publishes += 1


async def _read_command(r):
    return await asyncio.wait_for(r.readexactly(24), timeout=2)


async def _echo_command(r, w):
    """Send our next 0x07 back verbatim, as the 2.2.1218 firmware does (seen
    for ON; assumed for OFF)."""
    frame = await _read_command(r)
    w.write(frame)
    await asyncio.sleep(0.05)
    return frame


class TestTcpServer(unittest.IsolatedAsyncioTestCase):
    async def _wired_controller(self):
        from huum.main import wire
        from huum.state import DeviceState

        tcp = HuumTcpServer(ping_frequency=60, host="127.0.0.1", port=0)
        bridge = FakeBridge()
        state = DeviceState()
        wire(tcp, bridge, state, {"target": 70})
        await tcp.start()

        r, w = await asyncio.open_connection("127.0.0.1", tcp.port)
        w.write(HANDSHAKE)
        await asyncio.wait_for(r.readexactly(7), timeout=2)
        return state, bridge, r, w

    async def test_handshake_and_state(self):
        got = {}
        server = HuumTcpServer(ping_frequency=60, host="127.0.0.1", port=0)
        server.on_handshake = lambda hs: got.__setitem__("hs", hs)
        server.on_state_report = lambda s: got.__setitem__("state", s)
        await server.start()

        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        # Send handshake, then the heating state report, coalesced.
        writer.write(HANDSHAKE + STATE_START)
        await writer.drain()

        # Server should reply to the handshake with a 0x02 frequency update.
        reply = await asyncio.wait_for(reader.readexactly(7), timeout=2)
        self.assertEqual(reply[0], 0x02)
        self.assertEqual(reply[5], 60)  # our ping frequency

        await asyncio.sleep(0.05)  # let dispatch finish
        writer.close()

        self.assertEqual(got["hs"].device_name, "UQ4.2 EU WiFi")
        self.assertTrue(got["state"].heating)
        self.assertEqual(got["state"].target_temperature, 71)

    async def test_unsolicited_control_is_ignored(self):
        controls, sensors = [], []
        server = HuumTcpServer(ping_frequency=60, host="127.0.0.1", port=0)
        server.on_control = controls.append
        server.on_sensor = sensors.append
        await server.start()

        with self.assertLogs("huum.tcp_server", level="INFO") as logs:
            _, w = await asyncio.open_connection("127.0.0.1", server.port)
            # A 0x07 we never sent, then a 0x09 to show the stream was processed.
            w.write(CTRL_ON_ECHO + SENSOR_IDLE)
            await asyncio.sleep(0.05)
            w.close()

        self.assertEqual(controls, [])
        self.assertEqual(len(sensors), 1)
        self.assertIn(CTRL_ON_ECHO.hex(), "\n".join(logs.output))

    async def test_replaced_connection_does_not_fire_disconnect(self):
        disconnects = []
        server = HuumTcpServer(ping_frequency=60, host="127.0.0.1", port=0)
        server.on_disconnect = lambda: disconnects.append(1)
        await server.start()

        _, w1 = await asyncio.open_connection("127.0.0.1", server.port)
        await asyncio.sleep(0.05)
        _, w2 = await asyncio.open_connection("127.0.0.1", server.port)
        await asyncio.sleep(0.05)
        self.assertEqual(disconnects, [])  # old link torn down silently
        self.assertTrue(server.connected)

        w2.close()
        await asyncio.sleep(0.05)
        self.assertEqual(disconnects, [1])
        w1.close()

    async def test_offline_grace(self):
        from huum.main import wire
        from huum.state import DeviceState

        tcp = HuumTcpServer(ping_frequency=60, host="127.0.0.1", port=0)
        bridge = FakeBridge()
        wire(tcp, bridge, DeviceState(), {"target": 70}, offline_grace=0.2)
        await tcp.start()

        # Drop and reconnect within the grace period: never goes offline.
        r, w = await asyncio.open_connection("127.0.0.1", tcp.port)
        w.write(HANDSHAKE)
        await r.readexactly(7)
        w.close()
        await asyncio.sleep(0.05)
        r, w = await asyncio.open_connection("127.0.0.1", tcp.port)
        w.write(HANDSHAKE)
        await r.readexactly(7)
        await asyncio.sleep(0.3)
        self.assertNotIn(False, bridge.avail)

        # Stay away past the grace period: goes offline.
        w.close()
        await asyncio.sleep(0.3)
        self.assertEqual(bridge.avail[-1], False)

    async def test_echo_drives_heat_setpoint_and_off(self):
        state, bridge, r, w = await self._wired_controller()
        publishes = bridge.state_publishes

        await bridge.on_set_mode("heat")
        on = await _echo_command(r, w)
        self.assertEqual(on[0], 0x07)
        self.assertTrue(state.heating)
        self.assertEqual(
            state.heating_ends_at, p._le_to_ts(on[7:11]) + timedelta(hours=3)
        )
        self.assertGreater(bridge.state_publishes, publishes)

        await bridge.on_set_temperature(75)
        on = await _echo_command(r, w)
        self.assertEqual((on[0], on[1]), (0x07, 75))
        self.assertIsNotNone(p._le_to_ts(on[7:11]))  # an ON, not an OFF
        self.assertEqual(state.target_temperature, 75)

        # The idle 0x09 hint must not override the echo.
        w.write(SENSOR_IDLE)
        await asyncio.sleep(0.05)
        self.assertTrue(state.heating)

        await bridge.on_set_mode("off")
        await _echo_command(r, w)
        self.assertFalse(state.heating)
        self.assertIsNone(state.heating_ends_at)
        w.close()

    async def test_setpoint_does_not_restart_ended_session(self):
        state, bridge, r, w = await self._wired_controller()

        # A captured start whose session ended long ago, with no 0x09 since.
        w.write(STATE_START)
        await asyncio.sleep(0.05)
        self.assertTrue(state.heating)

        await bridge.on_set_temperature(75)
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(r.read(1), timeout=0.1)
        self.assertFalse(state.heating)
        self.assertIsNone(state.heating_ends_at)
        w.close()

    async def test_state_report_before_echo_wins(self):
        state, bridge, r, w = await self._wired_controller()

        await bridge.on_set_mode("heat")
        on = await _read_command(r)
        w.write(STATE_STOP + on)
        await asyncio.sleep(0.05)
        self.assertFalse(state.heating)
        self.assertEqual(state.target_temperature, 71)
        w.close()

    async def test_state_report_after_echo_wins(self):
        state, bridge, r, w = await self._wired_controller()

        await bridge.on_set_mode("heat")
        await _echo_command(r, w)
        self.assertTrue(state.heating)

        w.write(STATE_STOP)
        await asyncio.sleep(0.05)
        self.assertFalse(state.heating)
        self.assertEqual(state.target_temperature, 71)
        w.close()


if __name__ == "__main__":
    unittest.main()
