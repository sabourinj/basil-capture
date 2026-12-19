"""The web admin's copy of the Indicator's main screen.

Fed through MqttTap.record(), as test_mqtt_tap is, and checked against what
refresh_screen in hmi/basil-hmi.yaml draws for the same messages.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from basil_capture.mqtt_tap import MqttTap  # noqa: E402

CFG = {"host": "unused", "status_topic": "basil/fridge/status",
       "availability_topic": "basil/fridge/availability",
       "scan_mode_topic": "basil/fridge/settings/scan_mode"}
NOW = 1700000000


class IndicatorScreenTest(unittest.TestCase):
    def setUp(self):
        import web_admin
        self.render = lambda: web_admin.indicator_inner(self.tap, now=NOW)
        self.tap = MqttTap(CFG)
        self.tap._connected = True
        self.tap.record("basil/fridge/availability", "online")

    def status(self, **kw):
        self.tap.record("basil/fridge/status", json.dumps({"ts": NOW, **kw}))

    def test_idle_shows_ready_and_the_mode(self):
        self.tap.record("basil/fridge/settings/scan_mode", "opened")
        self.status(status="idle", title="Ready")
        out = self.render()
        self.assertIn("Ready to Scan", out)
        self.assertIn("ind-reticle", out)
        self.assertIn("<span>Opened</span>", out)
        self.assertIn("aria-label='settings'", out)
        self.assertNotIn("ind-bar", out)

    def test_a_result_takes_its_colour_title_and_buttons(self):
        self.status(status="success", title="Consumed", body="Oat milk",
                    badge="2 left", timeout_ms=6000, undo_id="12", list_id="4",
                    repeat_id="r", print_id="")
        out = self.render()
        self.assertIn("--bg:#A5D6A7;--ink:#5D3A50", out)  # dark ink on green
        for text in ("Consumed", "Oat milk", "2 left", "aria-label='undo'",
                     "aria-label='list'", "+1", "animation-duration:6000ms"):
            self.assertIn(text, out)
        self.assertNotIn("print", out)
        self.assertNotIn("ind-pill", out)

    def test_buttons_go_when_the_countdown_ends(self):
        self.status(status="success", title="Consumed", timeout_ms=6000,
                    undo_id="12", ts=NOW - 10)
        out = self.render()
        self.assertNotIn("aria-label='undo'", out)
        self.assertNotIn("ind-bar", out)

    def test_found_is_dark_with_white_ink(self):
        self.status(status="found", title="Looked up", body="<Rice>",
                    print_id="7", timeout_ms=6000)
        out = self.render()
        self.assertIn("--bg:#422939;--ink:#FFFFFF", out)
        self.assertIn("&lt;Rice&gt;", out)
        self.assertIn("aria-label='print'", out)

    def test_offline_screens(self):
        self.tap.record("basil/fridge/availability", "offline")
        self.assertIn("waiting for scanner...", self.render())
        self.tap._connected = False
        self.assertIn("can&#x27;t reach server...", self.render())

    def test_the_scanner_card_says_whether_the_indicator_is_up(self):
        import web_admin
        card = lambda: web_admin.scanner_inner(self.tap)
        self.assertIn("<dt>Indicator</dt><dd>&mdash;", card())
        self.tap.record("basil/fridge/indicator/availability", "offline")
        self.assertIn("<dt>Indicator</dt><dd><span class=warn>offline", card())
        self.tap.record("basil/fridge/indicator/availability", "online")
        self.assertIn("<dt>Indicator</dt><dd>online", card())

    def test_the_screen_sits_in_the_scanner_card(self):
        import web_admin
        card = web_admin.capture_card(self.tap)
        self.assertIn("class='card scan'><h2>Status</h2>", card)
        self.assertIn("id=scanner", card)
        self.assertIn("id=indicator", card)




class UnpairedScreenTest(IndicatorScreenTest):
    def test_scan_to_pair_shows_the_qr(self):
        self.status(status="unpaired", title="Scan to Pair", body="192.168.1.5:8088",
                    qr="http://192.168.1.5:8088/")
        out = self.render()
        self.assertIn("Scan to Pair", out)
        self.assertIn("ind-qr", out)
        self.assertNotIn("ind-pill", out)


class ScannerCardTest(unittest.TestCase):
    def test_an_unpaired_pi_has_no_mode(self):
        import web_admin
        tap = MqttTap(CFG)
        tap._connected = True
        tap.record("basil/fridge/settings/scan_mode", "consume")
        tap.record("basil/fridge/status", json.dumps({"status": "unpaired"}))
        out = web_admin.scanner_inner(tap)
        self.assertIn("not paired", out)
        self.assertNotIn("Consume", out)


class CreditTest(unittest.TestCase):
    def test_every_page_ends_with_the_credit(self):
        import web_admin
        out = web_admin.page("<p>hi</p>").decode("utf-8")
        self.assertIn("<footer class=credit>Developed with \u2764\ufe0f in Massachusetts by Justin Sabourin</footer>", out)
        self.assertLess(out.index("</main>"), out.index("<footer"))


if __name__ == "__main__":
    unittest.main()
