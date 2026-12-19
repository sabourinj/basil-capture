"""A scan the server refuses (403: the device's user may not change Stock) says so.

Run from pi/:  python3 -m unittest discover -s tests
"""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import requests  # noqa: F401
except ImportError:
    stub = types.ModuleType("requests")
    stub.RequestException = type("RequestException", (Exception,), {})
    stub.Timeout = type("Timeout", (stub.RequestException,), {})
    stub.Session = object
    sys.modules["requests"] = stub

from basil_capture.grocy_client import GrocyClient, GrocyError  # noqa: E402


class Reply:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class Refusing:
    def post(self, url, **kw):
        return Reply(403, {"error_message": "You don't have access to change Stock"})

    get = post


class RefusedTest(unittest.TestCase):
    def setUp(self):
        self.client = GrocyClient.__new__(GrocyClient)
        self.client.base_url = "http://basil.test/api"
        self.client.session = Refusing()
        self.client.timeout = 1
        import threading
        self.client._lock = threading.Lock()

    def test_consume_says_not_allowed(self):
        with self.assertRaises(GrocyError) as caught:
            self.client.consume_by_barcode("4006381333931")
        self.assertEqual(caught.exception.user_message, "Not allowed")
        self.assertIn("change Stock", str(caught.exception))
        # The server answered: a refusal, not "try again later"
        self.assertFalse(caught.exception.server_side)


if __name__ == "__main__":
    unittest.main()
