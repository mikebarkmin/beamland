import threading
import unittest
from unittest.mock import Mock

from clevershare_linux import pincode, session
from clevershare_linux.protocol import Cmd


class PinPrivacy(unittest.TestCase):
    def test_invalid_pin_is_not_echoed(self):
        for value in ("BAD!", "ABC!?Z"):
            with self.subTest(value=value), self.assertRaises(pincode.PinError) as error:
                pincode.candidates(value)
            self.assertNotIn(value, str(error.exception))

    def test_connect_payload_is_sent_but_not_logged(self):
        client = session.ControlSession.__new__(session.ControlSession)
        client.sock = Mock()
        client.seq = 0
        client._lock = threading.Lock()
        with self.assertLogs(session.log, level="DEBUG") as logs:
            client.send(Cmd.CONNECT_REQUEST, {"pinCode": "TAABBB"})
        self.assertIn(b"TAABBB", client.sock.sendall.call_args.args[0])
        self.assertNotIn("TAABBB", " ".join(logs.output))
