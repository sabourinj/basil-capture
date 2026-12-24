"""A label whose stock is gone reads "Already used" and the item's name, in full.

Basil Server refuses a grocycode for a stock entry that was used up or removed
with "That item isn't in stock any more: it was used up or removed". The
Capture used to cut every such sentence at 40 characters, which left
"That item isn't in stock any more: it wa" on the screen.

Run from pi/:  python3 -m unittest discover -s tests
"""
import os
import sys
import threading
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

from basil_capture.grocy_client import (  # noqa: E402
    SCREEN_TEXT_MAX, GrocyClient, GrocyError, shorten)

USED_UP = "That item isn't in stock any more: it was used up or removed"
LABEL = "grcy:p:12:x6650a1b2c3d4e"


class Reply:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class Server:
    """Refuses every booking with [refusal]; the lookup answers [lookup]."""

    def __init__(self, refusal, lookup):
        self.refusal = refusal
        self.lookup = lookup

    def post(self, url, **kw):
        return Reply(400, {"error_message": self.refusal})

    def get(self, url, **kw):
        return self.lookup


def client(refusal=USED_UP,
           lookup=Reply(200, {"product": {"id": 12, "name": "Chicken soup"},
                              "stock_amount": 0})):
    c = GrocyClient.__new__(GrocyClient)
    c.base_url = "http://basil.test/api"
    c.session = Server(refusal, lookup)
    c.timeout = 1
    c._lock = threading.Lock()
    return c


class AlreadyUsedTest(unittest.TestCase):
    def refused(self, c, call=None):
        with self.assertRaises(GrocyError) as caught:
            (call or c.consume_by_barcode)(LABEL)
        return caught.exception

    def test_consume_says_already_used_with_the_name(self):
        e = self.refused(client())
        self.assertEqual(e.title, "Already used")
        self.assertEqual(e.user_message, "Chicken soup")
        # The server answered: never queued for a retry
        self.assertFalse(e.server_side)
        # The server's own sentence still goes to the log, whole
        self.assertEqual(str(e), USED_UP)

    def test_open_says_already_used_too(self):
        c = client(refusal="That item isn't in stock unopened any more: "
                           "it was used up or removed")
        e = self.refused(c, c.open_by_barcode)
        self.assertEqual(e.title, "Already used")
        self.assertEqual(e.user_message, "Chicken soup")

    def test_without_the_name_it_still_says_what_happened(self):
        e = self.refused(client(lookup=Reply(500)))
        self.assertEqual(e.title, "Already used")
        self.assertEqual(e.user_message, "It was used up or removed")
        self.assertFalse(e.server_side)

    def test_other_refusals_keep_the_plain_error_title(self):
        e = self.refused(client(refusal="That item only has 0.5 left"))
        self.assertIsNone(e.title)
        self.assertEqual(e.user_message, "That item only has 0.5 left")


class ShortenTest(unittest.TestCase):
    def test_short_text_is_untouched(self):
        self.assertEqual(shorten("Out of stock"), "Out of stock")

    def test_long_text_is_cut_at_a_word(self):
        long = ("The server could not book this because the product's "
                "default location was deleted yesterday afternoon")
        out = shorten(long)
        self.assertLessEqual(len(out), SCREEN_TEXT_MAX)
        self.assertTrue(out.endswith("..."))
        # Every word kept is a whole word of the original
        for word in out[:-3].split():
            self.assertIn(word, long.split())

    def test_the_server_sentence_no_longer_ends_mid_word(self):
        # A 40-character cut used to end on "it wa"
        out = shorten(USED_UP)
        for word in out.removesuffix("...").split():
            self.assertIn(word, USED_UP.split())


if __name__ == "__main__":
    unittest.main()
