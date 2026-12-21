# Clevershare interoperability

Beamland implements the sender side of the protocol observed with a Clevertouch
IMPACT board running Clevershare 5.9.2. This document describes the working
path in the client. Other firmware may behave differently.

## Connection and approval

The board advertises its room name over mDNS using `_airplay._tcp`. A local
PIN can also identify the board's address and control port. See
[`pincode.py`](../src/clevershare_linux/pincode.py) for the formats. Beamland
does not contact the vendor's cloud service to resolve internet codes.

Control messages are length-prefixed protobuf records over TCP with a JSON
payload. The sender uses header version 76 and the PC device type. The board
validates the PIN during connection. The application asks for approval to
share separately. The [command definitions](../src/clevershare_linux/protocol.py)
use pairs of command type and command ID.

| Step | Request | Reply |
| --- | --- | --- |
| Connect | 1/1 | 1/101 with the result |
| Request sharing | 6/2 | 6/102 with the negotiated media ports |
| Set orientation and dimensions | 6/4 | |
| Request full screen | 1/5 | 1/105 |
| Request touch-back | 6/6 | 6/106 with the UDP port |

The board can request a target frame rate with 6/105 and a key frame with
6/113. A stop message may end a cast while keeping the control session open
for another invitation.

## Media

Video uses H.264 Annex B over a separate TCP connection. Each packet has a
length, packet index and type. Parameter sets are sent separately. The
optional [CTCP feedback channel](../src/clevershare_linux/ctcp.py) lets the
sender estimate how far the receiver is behind and reduce queued video.
This estimate excludes rendering and touch processing.

The optional audio stream carries stereo AAC-LC at 44.1 kHz. Each frame has a
length and timestamp. This stream uses its own TCP connection and does not
share the video packet counter.

## Touch-back

Beamland sends heartbeats to the negotiated UDP port. The board sends pointer
events back to the heartbeat source port. A touch position is normalized to
0 through 65535 on each axis. Wheel messages use those fields for deltas.
The tested board reports mouse gestures rather than individual fingers or
pen pressure. See [input handling](../src/clevershare_linux/injector.py).

Use a trusted local network. The control and media channels are unencrypted.
Turn off touch control with `--no-touch` for a view-only session. Remove
receiver names, IP addresses, device identifiers and PINs before sharing logs.
