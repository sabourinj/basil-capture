"""GS1 Digital Link QR codes get past reject_patterns and reach the server intact.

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

from basil_capture.grocy_client import GrocyClient  # noqa: E402
from basil_capture.scan_filter import (  # noqa: E402
    compile_patterns, is_gs1_digital_link, is_rejected)

ACCEPTED = [
    "https://id.gs1.org/01/09506000134352",
    "https://brand.example.com/p/01/00012345678905/10/LOT?17=270131",
]
REJECTED = [
    "https://www.example.com/promo?gtin=09506000134352",
    "https://id.gs1.org/01/09506000134353",   # bad check digit
    "https://x.example/01/12345",             # too short for a GTIN-14
    "www.example.com",
]


class RejectExemptionTest(unittest.TestCase):
    def test_digital_links_pass_the_default_patterns(self):
        default = compile_patterns(None)
        for code in ACCEPTED:
            with self.subTest(code=code):
                self.assertTrue(is_gs1_digital_link(code))
                self.assertFalse(is_rejected(code, default))

    def test_other_web_addresses_are_still_rejected(self):
        default = compile_patterns(None)
        for code in REJECTED:
            with self.subTest(code=code):
                self.assertFalse(is_gs1_digital_link(code))
                self.assertTrue(is_rejected(code, default))

    def test_digital_links_are_exempt_from_user_patterns_too(self):
        mine = compile_patterns([r"gs1", r"example"])
        for code in ACCEPTED:
            with self.subTest(code=code):
                self.assertFalse(is_rejected(code, mine))
        self.assertTrue(is_rejected("https://example.com/", mine))

    def test_plain_codes_are_untouched(self):
        default = compile_patterns(None)
        for code in ("4006381333931", "grcy:p:1:x", "09506000134352"):
            with self.subTest(code=code):
                self.assertFalse(is_gs1_digital_link(code))
                self.assertFalse(is_rejected(code, default))

    def test_other_schemes_are_not_digital_links(self):
        self.assertFalse(is_gs1_digital_link("ftp://id.gs1.org/01/09506000134352"))


class Recorder:
    def __init__(self):
        self.urls = []

    def post(self, url, **kw):
        self.urls.append(url)
        return Reply(200, [{"transaction_id": "t1"}])

    def get(self, url, **kw):
        self.urls.append(url)
        return Reply(200, {"product": {"id": 7, "name": "Beans"},
                           "stock_amount": 2})


class Reply:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class EncodedPathTest(unittest.TestCase):
    def setUp(self):
        self.client = GrocyClient.__new__(GrocyClient)
        self.client.base_url = "http://basil.test/api"
        self.client.session = self.session = Recorder()
        self.client.timeout = 1
        self.client._lock = threading.Lock()

    def consume(self, barcode):
        self.client.consume_by_barcode(barcode)
        return self.session.urls

    def test_digital_link_is_one_path_segment(self):
        urls = self.consume("https://id.gs1.org/01/09506000134352?x=1#f")
        base = "http://basil.test/api/stock/products/by-barcode/"
        code = "https%3A%2F%2Fid.gs1.org%2F01%2F09506000134352%3Fx%3D1%23f"
        self.assertEqual(urls[0], base + code + "/consume")
        self.assertTrue(urls[1:])
        for url in urls[1:]:
            self.assertEqual(url, base + code)

    def test_data_matrix_group_separator_is_escaped(self):
        urls = self.consume("010950600013435210LOT\x1d17270131")
        self.assertIn("/by-barcode/010950600013435210LOT%1D17270131/consume",
                      urls[0])

    def test_plain_upc_is_unchanged(self):
        urls = self.consume("4006381333931")
        self.assertEqual(
            urls[0],
            "http://basil.test/api/stock/products/by-barcode/4006381333931/consume")

    def test_grocycode_colons_are_escaped(self):
        urls = self.consume("grcy:p:1:x")
        self.assertIn("/by-barcode/grcy%3Ap%3A1%3Ax/consume", urls[0])


if __name__ == "__main__":
    unittest.main()
