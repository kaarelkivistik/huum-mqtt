# Changelog

## TBA

- HA state now updates after a start or stop sent from HA on controllers that
  answer with only a 0x07 echo of the command and no 0x08 (seen on
  `UQ4 EU WiFi`, firmware 2.2.1218). Only an exact echo of the last command is
  applied, and a 0x08 always takes precedence.
- On that firmware, changing the setpoint during a session started from HA now
  re-sends it to the heater. This also restarts the session timer.
- A heating session is shown as off once its end time passes, even if the
  controller doesn't report the end.

## 0.1.1

- The controller drops and re-opens its connection roughly every 40 minutes.
  Entities no longer flap to unavailable: the device is only marked offline
  after `offline_grace_seconds` (default 120) without a reconnect.
- Fix a replaced controller connection marking the device offline even though
  the new connection was already live.

## 0.1.0

- Initial release.
- Terminates the Huum controller plaintext protocol on TCP 6969.
- Exposes a climate entity via MQTT Discovery with current/target temperature
  and heating action derived from the controller's 0x08 state reports.
- Session duration (number) and session end-time (sensor) entities.
- Protocol encode/decode and framing covered by unit tests built from real
  packet captures.
