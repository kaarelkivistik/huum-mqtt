"""Integration test: drive the asyncio TCP server with a fake controller.

Feeds real captured frames and checks the server parses them, fires callbacks,
replies to the handshake with a 0x02, and (through wire()) turns MQTT commands
into the right controller commands.
"""

import asyncio
import os
import sys
import unittest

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


class FakeBridge:
    duration_hours = 3

    def __init__(self):
        self.avail = []

    async def publish_availability(self, online):
        self.avail.append(online)

    async def publish_discovery(self):
        pass

    async def publish_state(self):
        pass


async def _read_command(r):
    return await asyncio.wait_for(r.readexactly(24), timeout=2)


async def _assert_nothing_sent(test, r):
    with test.assertRaises(asyncio.TimeoutError):
        await asyncio.wait_for(r.read(1), timeout=0.1)


class TestTcpServer(unittest.IsolatedAsyncioTestCase):
    async def _wired(self, **wire_kwargs):
        from huum.main import wire
        from huum.state import DeviceState

        tcp = HuumTcpServer(ping_frequency=60, host="127.0.0.1", port=0)
        bridge = FakeBridge()
        state = DeviceState()
        wire(tcp, bridge, state, {"target": 69}, **wire_kwargs)
        await tcp.start()
        return state, bridge, tcp

    async def _connect(self, tcp):
        r, w = await asyncio.open_connection("127.0.0.1", tcp.port)
        w.write(HANDSHAKE)
        await asyncio.wait_for(r.readexactly(7), timeout=2)
        self.addCleanup(w.close)
        return r, w

    async def _wired_controller(self, **wire_kwargs):
        state, bridge, tcp = await self._wired(**wire_kwargs)
        r, w = await self._connect(tcp)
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

    async def test_setpoint_before_heat_is_confirmed_is_sent(self):
        state, bridge, r, _ = await self._wired_controller()

        await bridge.on_set_mode("heat")
        first = await _read_command(r)
        self.assertEqual(first[1], 69)

        # Automations send the setpoint right after the mode, before the
        # controller has confirmed the heat command.
        await bridge.on_set_temperature(60)
        resent = await _read_command(r)
        self.assertEqual((resent[0], resent[1]), (0x07, 60))
        self.assertIsNotNone(p._le_to_ts(resent[7:11]))  # an ON, not an OFF
        self.assertEqual(state.target_temperature, 60)

    async def test_setpoint_before_off_is_confirmed_resends_off(self):
        state, bridge, r, w = await self._wired_controller()
        w.write(STATE_START)
        await asyncio.sleep(0.05)
        self.assertTrue(state.heating)

        await bridge.on_set_mode("off")
        await _read_command(r)

        # Not an ON: heating must not restart. The OFF carries the new
        # setpoint so the controller's confirmation doesn't revert it.
        await bridge.on_set_temperature(60)
        resent = await _read_command(r)
        self.assertEqual((resent[0], resent[1]), (0x07, 60))
        self.assertIsNone(p._le_to_ts(resent[7:11]))
        self.assertEqual(state.target_temperature, 60)

    async def test_unconfirmed_off_does_not_expire(self):
        state, bridge, r, w = await self._wired_controller(confirm_window=0.05)
        w.write(STATE_START)
        await asyncio.sleep(0.05)

        await bridge.on_set_mode("off")
        await _read_command(r)
        await asyncio.sleep(0.1)

        # Some firmware never confirms an OFF with a 0x08; the last report
        # still says heating, but a setpoint must not restart the heater.
        await bridge.on_set_temperature(60)
        resent = await _read_command(r)
        self.assertIsNone(p._le_to_ts(resent[7:11]))

    async def test_late_heat_report_does_not_cancel_off(self):
        _, bridge, r, w = await self._wired_controller()

        await bridge.on_set_mode("heat")
        await _read_command(r)
        await bridge.on_set_mode("off")
        await _read_command(r)
        # The controller's report for the earlier heat arrives after our off.
        w.write(STATE_START)
        await asyncio.sleep(0.05)

        await bridge.on_set_temperature(60)
        resent = await _read_command(r)
        self.assertIsNone(p._le_to_ts(resent[7:11]))  # an OFF, not an ON

    async def test_dropped_off_still_rules_out_heat(self):
        _, bridge, tcp = await self._wired()
        r, w = await self._connect(tcp)

        await bridge.on_set_mode("heat")
        await _read_command(r)
        w.close()
        await asyncio.sleep(0.05)
        await bridge.on_set_mode("off")  # no controller: dropped
        r, _ = await self._connect(tcp)

        await bridge.on_set_temperature(60)
        resent = await _read_command(r)
        self.assertIsNone(p._le_to_ts(resent[7:11]))  # an OFF, not an ON

    async def test_dropped_command_is_not_pending(self):
        _, bridge, tcp = await self._wired()

        await bridge.on_set_mode("heat")  # no controller: dropped
        r, _ = await self._connect(tcp)

        await bridge.on_set_temperature(60)
        await _assert_nothing_sent(self, r)

    async def test_state_report_replaces_unconfirmed_command(self):
        _, bridge, r, w = await self._wired_controller()

        await bridge.on_set_mode("heat")
        await _read_command(r)
        # The controller reports it isn't heating (e.g. it refused the start).
        w.write(STATE_STOP)
        await asyncio.sleep(0.05)

        await bridge.on_set_temperature(60)
        await _assert_nothing_sent(self, r)

    async def test_unconfirmed_command_expires(self):
        _, bridge, r, _ = await self._wired_controller(confirm_window=0.05)

        await bridge.on_set_mode("heat")
        await _read_command(r)
        await asyncio.sleep(0.1)

        # Never confirmed: a later setpoint must not start the heater.
        await bridge.on_set_temperature(60)
        await _assert_nothing_sent(self, r)


if __name__ == "__main__":
    unittest.main()
