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
                    repeat_id="", print_id="")
        out = self.render()
        self.assertIn("--bg:#A5D6A7;--ink:#5D3A50", out)  # dark ink on green
        for text in ("Consumed", "Oat milk", "2 left", "aria-label='undo'",
                     "aria-label='list'", "animation-duration:6000ms"):
            self.assertIn(text, out)
        self.assertNotIn("+1", out, "no +1 button (sabourinj/Basil#68)")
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

    def test_the_scanner_card_says_when_the_indicator_is_down(self):
        import web_admin
        card = lambda: web_admin.scanner_inner(self.tap)
        self.assertNotIn("Indicator is offline", card())
        self.tap.record("basil/fridge/indicator/availability", "offline")
        self.assertIn("The Indicator is offline. Scanning still works.", card())
        self.assertNotIn("<dt>Indicator</dt>", card())

    def test_the_screen_sits_in_the_scanner_card(self):
        import web_admin
        card = web_admin.capture_card(self.tap)
        self.assertIn(f"class='card scan'><h2>{web_admin.hi('status')}Status</h2>",
                      card)
        self.assertIn("id=scanner", card)
        self.assertIn("id=indicator", card)



    # -- the backlight, from basil/fridge/indicator/screen --------------------

    def screen(self, word):
        self.tap.record("basil/fridge/indicator/screen", word, retained=True)

    def screen_row(self):
        import re
        import web_admin
        return re.search(r"<dt>Screen</dt><dd>(.*?)</dd>",
                         web_admin.scanner_inner(self.tap)).group(1)

    def test_an_asleep_screen_is_shaded_and_says_so(self):
        self.status(status="idle")
        self.screen("asleep")
        out = self.render()
        self.assertIn("<div class=ind-dark></div><div class=ind-z>Asleep</div>", out)
        self.assertIn("aria-label='The Indicator screen, asleep'", out)
        self.assertIn("Ready to Scan", out)   # still drawn, under the shade
        self.assertEqual(self.screen_row(), "Asleep")

    def test_an_awake_screen_shows_what_it_shows(self):
        self.status(status="idle")
        self.screen("awake")
        self.assertNotIn("ind-dark", self.render())
        self.assertEqual(self.screen_row(), "Ready to scan")

    def test_older_firmware_that_never_says_is_shown_lit(self):
        self.status(status="idle")
        self.assertNotIn("ind-dark", self.render())
        self.assertEqual(self.screen_row(), "Ready to scan")

    def test_an_offline_display_is_offline_not_asleep(self):
        self.status(status="idle")
        self.screen("asleep")
        self.tap.record("basil/fridge/indicator/availability", "offline")
        self.assertNotIn("ind-dark", self.render())
        self.assertEqual(self.screen_row(), "Ready to scan")
        import web_admin
        self.assertIn("The Indicator is offline", web_admin.scanner_inner(self.tap))

    def test_without_the_broker_the_last_word_is_not_trusted(self):
        self.screen("asleep")
        self.tap._connected = False
        out = self.render()
        self.assertNotIn("ind-dark", out)
        self.assertIn("can&#x27;t reach server...", out)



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


class HealthTest(unittest.TestCase):
    """The Status card's one colored line, from the broker, the service, the queue and the Indicator."""

    def setUp(self):
        import web_admin
        self.web = web_admin
        self.tap = MqttTap(CFG)
        self.tap._connected = True
        self.tap.record("basil/fridge/availability", "online")
        self.tap.record("basil/fridge/indicator/availability", "online")
        self.tap.record("basil/fridge/status", json.dumps({"status": "idle"}))

    def level(self):
        return self.web.health(self.tap.snapshot())[0]

    def test_all_well_is_green(self):
        self.assertEqual("ok", self.level())
        self.assertIn("class='health ok' role=status>Healthy", self.web.scanner_inner(self.tap))

    def test_a_queue_or_a_dark_indicator_is_amber(self):
        self.tap.record("basil/fridge/indicator/availability", "offline")
        self.assertEqual("warn", self.level())
        self.tap.record("basil/fridge/indicator/availability", "online")
        self.tap.record(self.tap.queue_topic, "3")
        level, _, reasons = self.web.health(self.tap.snapshot())
        self.assertEqual("warn", level)
        self.assertIn("3 scans queued, waiting for Basil Server.", reasons)

    def test_no_server_is_amber_and_scans_queue(self):
        self.tap.record("basil/fridge/status", json.dumps({"status": "offline"}))
        self.assertEqual("warn", self.level())

    def test_service_down_unpaired_or_no_broker_is_red(self):
        self.tap.record("basil/fridge/availability", "offline")
        self.assertEqual("bad", self.level())
        self.tap.record("basil/fridge/availability", "online")
        self.tap.record("basil/fridge/status", json.dumps({"status": "unpaired"}))
        self.assertEqual("bad", self.level())
        self.tap.record("basil/fridge/status", json.dumps({"status": "idle"}))
        self.tap._connected, self.tap._error = False, "refused"
        self.assertEqual("bad", self.level())


class CreditTest(unittest.TestCase):
    def test_every_page_ends_with_the_credit(self):
        import web_admin
        out = web_admin.page("<p>hi</p>").decode("utf-8")
        self.assertIn("<footer class=credit>Developed with \u2764\ufe0f in Massachusetts by Justin Sabourin</footer>", out)
        self.assertNotIn("Grew from", out)
        self.assertLess(out.index("</main>"), out.index("<footer"))


if __name__ == "__main__":
    unittest.main()
