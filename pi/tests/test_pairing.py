"""Pairing with Basil Server (basil_capture/pairing.py), with a fake server."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from basil_capture import pairing  # noqa: E402

SERVER = "http://192.168.1.10:9283"
CONFIG = {
    "device": {"id": 3, "name": "pantry-pi", "kind": "capture"},
    "config_version": 1,
    "user": {"id": 1, "username": "admin"},
    "settings": {"consume_amount": 2, "spoil_on_consume": True, "shopping_list_id": 4,
                 "shopping_list_amount": 1, "consume_timeout_sec": 7,
                 "result_display_sec": 6, "beeps": {"success": "low_high"}},
    "mqtt": {"host": "192.168.1.10", "port": 1883, "username": "basil", "password": "secret",
             "tls": False, "topic_prefix": "basil/fridge", "client_id": "basil-capture-3"},
}


class Response:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.ok = status < 400

    def json(self):
        return self._body


class FakeServer:
    """Answers the three device routes the way Basil Server 0.2.0 does."""

    def __init__(self):
        self.calls = []
        self.code = "WTRXS9MK"
        self.key = "k" * 48
        self.version = 1
        self.revoked = False

    def post(self, url, json=None, timeout=None):
        return self.request("POST", url, json=json)

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.calls.append((method, url, json))
        path = url[len(SERVER):]
        if path == "/api/basil/devices/pair":
            if json["code"].upper() != self.code:
                return Response(403, {"error_message": "That pairing code is wrong, used or expired."})
            return Response(200, {"api_key": self.key, **self._config()})
        if (headers or {}).get("GROCY-API-KEY") != self.key or self.revoked:
            return Response(401, {"error_message": "Unauthorized"})
        if path == "/api/basil/devices/me/config":
            return Response(200, self._config())
        if path == "/api/basil/devices/me/heartbeat":
            return Response(200, {"config_version": self.version})
        return Response(404, {"error_message": "Not found"})

    def _config(self):
        return {**json.loads(json.dumps(CONFIG)), "config_version": self.version}


class PairingTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "state", "device.json")
        self.server = FakeServer()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_reads_a_scanned_code(self):
        self.assertEqual(pairing.parse_pair_scan(f"basilpair:{SERVER}/WTRXS9MK"), (SERVER, "WTRXS9MK"))
        # HID scanners type lowercase
        self.assertEqual(pairing.parse_pair_scan("BASILPAIR:https://basil.example.org/abc"),
                         ("https://basil.example.org", "abc"))
        for text in ("4006381333931", "https://example.org/x", "basilpair:", "basilpair:nohost/x",
                     f"basilpair:{SERVER}/"):
            self.assertIsNone(pairing.parse_pair_scan(text), text)

    def test_reads_a_typed_code(self):
        self.assertEqual(pairing.parse_typed(SERVER + "/api/", "wtrx-s9mk"), (SERVER, "wtrxs9mk"))
        self.assertEqual(pairing.parse_typed("", f"basilpair:{SERVER}/WTRXS9MK"), (SERVER, "WTRXS9MK"))
        with self.assertRaises(pairing.PairError):
            pairing.parse_typed("192.168.1.10", "WTRXS9MK")
        with self.assertRaises(pairing.PairError):
            pairing.parse_typed(SERVER, "")

    def test_pairing_saves_the_key_and_config(self):
        state = pairing.pair(SERVER, "wtrxs9mk", self.path, session=self.server)
        self.assertEqual(state["api_key"], self.server.key)
        self.assertEqual(state["device_id"], 3)
        sent = self.server.calls[0][2]
        self.assertEqual(sent["code"], "wtrxs9mk")
        self.assertTrue(sent["hostname"] and sent["hardware_id"])
        self.assertEqual(sent["name"], sent["hostname"])  # no name typed

    def test_pairing_sends_the_typed_name(self):
        pairing.pair(SERVER, self.server.code, self.path, name="  Pantry  ", session=self.server)
        self.assertEqual(self.server.calls[0][2]["name"], "Pantry")
        saved = pairing.load_state(self.path)
        self.assertEqual(saved["config"]["mqtt"]["topic_prefix"], "basil/fridge")
        if os.name == "posix":
            self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_a_wrong_code_says_why(self):
        with self.assertRaises(pairing.PairError) as ctx:
            pairing.pair(SERVER, "WRONG", self.path, session=self.server)
        self.assertIn("wrong, used or expired", str(ctx.exception))
        self.assertIsNone(pairing.load_state(self.path))

    def test_runs_from_the_servers_config(self):
        state = pairing.pair(SERVER, self.server.code, self.path, session=self.server)
        own = {"scanner": {"mode": "ssi", "device_path": "/dev/ttyACM0", "beeps": {"error": "3_short_high"}},
               "behavior": {"scan_min_length": 6, "offline_queue_path": "q.jsonl"},
               "web_admin": {"token": "x" * 10},
               "grocy": {"base_url": "https://old/api", "api_key": "old"},
               "mqtt": {"host": "old", "discovery": False}}
        cfg = pairing.effective_config(own, state)
        self.assertEqual(cfg["grocy"], {"base_url": SERVER + "/api", "api_key": self.server.key,
                                        "consume_amount": 2, "spoil_on_consume": True,
                                        "shopping_list_id": 4, "shopping_list_amount": 1})
        self.assertEqual(cfg["behavior"]["scan_min_length"], 6)  # the Pi's own
        self.assertEqual(cfg["behavior"]["consume_timeout_sec"], 7)  # the server's
        self.assertEqual(cfg["behavior"]["result_display_sec"], 6)
        self.assertEqual(cfg["scanner"]["beeps"], {"error": "3_short_high", "success": "low_high"})
        self.assertEqual(cfg["scanner"]["device_path"], "/dev/ttyACM0")
        mqtt = cfg["mqtt"]
        self.assertEqual((mqtt["host"], mqtt["username"], mqtt["password"]), ("192.168.1.10", "basil", "secret"))
        self.assertEqual(mqtt["status_topic"], "basil/fridge/status")
        self.assertEqual(mqtt["result_sec_topic"], "basil/fridge/settings/result_sec")
        self.assertEqual(mqtt["display_availability_topics"], ["basil/fridge/indicator/availability"])
        self.assertEqual(mqtt["client_id"], "basil-capture-3")
        self.assertIs(mqtt["discovery"], False)

    def test_keeps_the_pis_own_client_id(self):
        # Home Assistant's device id comes from it: pairing keeps the entities
        state = pairing.pair(SERVER, self.server.code, self.path, session=self.server)
        cfg = pairing.effective_config({"mqtt": {"client_id": "basil-capture-pi"}}, state)
        self.assertEqual(cfg["mqtt"]["client_id"], "basil-capture-pi")
        self.assertEqual(cfg["mqtt"]["host"], "192.168.1.10")

    def test_today_s_topics_for_the_first_device(self):
        # The first Capture gets basil/capture, so its display needs no change
        topics = pairing.topics("basil/capture")
        self.assertEqual(topics["status_topic"], "basil/capture/status")
        self.assertEqual(topics["queue_topic"], "basil/capture/queue_depth")
        self.assertEqual(topics["list_topic"], "basil/capture/shopping_list")

    def test_unpaired_uses_config_yaml(self):
        own = {"grocy": {"base_url": "https://g/api", "api_key": "a"}, "mqtt": {"host": "h"}}
        self.assertIs(pairing.effective_config(own, None), own)

    def test_no_broker_on_the_server_keeps_the_pis_own(self):
        state = pairing.pair(SERVER, self.server.code, self.path, session=self.server)
        state["config"]["mqtt"] = None
        cfg = pairing.effective_config({"mqtt": {"host": "mine"}}, state)
        self.assertEqual(cfg["mqtt"], {"host": "mine"})

    def test_heartbeat_refetches_a_changed_config(self):
        state = pairing.pair(SERVER, self.server.code, self.path, session=self.server)
        changed = []
        beat = pairing.Heartbeat(state, self.path, lambda: {"queue_depth": 0},
                                 on_change=lambda: changed.append(1), on_unpaired=None,
                                 session=self.server)
        beat.beat()
        self.assertEqual(changed, [])
        self.server.version = 2
        beat.beat()
        self.assertEqual(changed, [1])
        self.assertEqual(pairing.load_state(self.path)["config"]["config_version"], 2)
        self.assertEqual(self.server.calls[1][2]["queue_depth"], 0)

    def test_a_removed_device_unpairs_on_the_second_refusal(self):
        state = pairing.pair(SERVER, self.server.code, self.path, session=self.server)
        unpaired = []
        beat = pairing.Heartbeat(state, self.path, lambda: {}, on_change=None,
                                 on_unpaired=lambda: unpaired.append(1), session=self.server)
        self.server.revoked = True
        beat.beat()
        self.assertEqual(unpaired, [])
        self.assertIsNotNone(pairing.load_state(self.path))
        beat.beat()
        self.assertEqual(unpaired, [1])
        self.assertIsNone(pairing.load_state(self.path))

    def test_refresh_says_when_the_key_is_gone(self):
        state = pairing.pair(SERVER, self.server.code, self.path, session=self.server)
        self.server.revoked = True
        with self.assertRaises(pairing.Unpaired):
            pairing.refresh_config(state, self.path, session=self.server)


class WebAdminTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.config = os.path.join(self.dir, "config.yaml")
        with open(self.config, "w") as f:
            f.write('web_admin:\n  token: "0123456789"\nmqtt:\n  host: "old"\n')

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_the_card_and_the_broker_follow_the_pairing(self):
        import web_admin
        cfg = web_admin.load_config(self.config)
        self.assertEqual(cfg["mqtt"]["host"], "old")
        card = web_admin.pairing_card(cfg, "")
        self.assertIn("Not paired", card)
        self.assertIn("value=pair", card)
        self.assertIn("name=name", card)

        server = FakeServer()
        pairing.pair(SERVER, server.code, cfg["state_file"], session=server)
        cfg = web_admin.load_config(self.config)
        self.assertEqual(cfg["mqtt"]["host"], "192.168.1.10")
        self.assertEqual(cfg["mqtt"]["status_topic"], "basil/fridge/status")
        card = web_admin.pairing_card(cfg, "")
        self.assertIn(SERVER, card)
        self.assertIn("pantry-pi", card)
        self.assertIn("basil/fridge/", card)
        self.assertIn("value=unpair", card)

    def test_unpair_forgets_the_server(self):
        import web_admin
        cfg = web_admin.load_config(self.config)
        with self.assertRaises(web_admin.CommandError):
            web_admin.do_unpair(cfg)
        server = FakeServer()
        pairing.pair(SERVER, server.code, cfg["state_file"], session=server)
        # No systemctl here: it says to restart by hand
        def no_systemctl(cfg):
            raise web_admin.CommandError("no systemctl")
        real, web_admin.do_restart = web_admin.do_restart, no_systemctl
        try:
            message = web_admin.do_unpair(cfg)
        finally:
            web_admin.do_restart = real
        self.assertIn("Restart the service", message)
        self.assertIn("Unpaired", message)
        self.assertIsNone(pairing.load_state(cfg["state_file"]))


if __name__ == "__main__":
    unittest.main()


class AdminUrlTest(unittest.TestCase):
    def test_the_page_a_phone_can_open(self):
        self.assertEqual(pairing.admin_url({}), "")
        cfg = {"web_admin": {"token": "x" * 10, "host": "192.168.1.5", "port": 8090}}
        self.assertEqual(pairing.admin_url(cfg), "http://192.168.1.5:8090/")
        cfg["web_admin"]["host"] = "127.0.0.1"
        self.assertEqual(pairing.admin_url(cfg), "")
        cfg["web_admin"]["host"] = "0.0.0.0"
        self.assertTrue(pairing.admin_url(cfg).endswith(":8090/"))
        self.assertNotIn("0.0.0.0", pairing.admin_url(cfg))

    def test_a_setup_token_rides_in_the_link(self):
        cfg = {"web_admin": {"token": "x" * 10, "host": "192.168.1.5"}}
        self.assertEqual(pairing.admin_url(cfg, "abc"), "http://192.168.1.5:8088/?setup=abc")


class SetupTokenTest(unittest.TestCase):
    """The Scan to Pair QR code's sign-in link, end to end through the page."""

    def setUp(self):
        import threading
        from http.server import ThreadingHTTPServer
        import web_admin
        self.dir = tempfile.mkdtemp()
        config = os.path.join(self.dir, "config.yaml")
        with open(config, "w") as f:
            f.write('web_admin:\n  token: "0123456789"\n')
        web_admin.Handler.cfg = web_admin.load_config(config)
        web_admin.Handler.tap = None
        self.state = web_admin.Handler.cfg["state_file"]
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_admin.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.dir)

    def get(self, path):
        import requests
        return requests.get(self.url + path, allow_redirects=False, timeout=5)

    def test_the_link_signs_in_while_unpaired(self):
        token = pairing.new_setup_token(self.state)
        self.assertEqual(pairing.setup_token(self.state), token)
        res = self.get(f"/?setup={token}")
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["Location"], "/")
        self.assertIn("0123456789", res.headers["Set-Cookie"])
        # Strict would keep the cookie off the redirect after a camera app
        self.assertIn("SameSite=Lax", res.headers["Set-Cookie"])

    def test_the_token_in_the_address_signs_in(self):
        res = self.get("/?token=0123456789")
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["Location"], "/")
        self.assertIn("0123456789", res.headers["Set-Cookie"])
        self.assertEqual(self.get("/?token=wrong").status_code, 401)

    def test_a_wrong_or_old_link_does_not(self):
        pairing.new_setup_token(self.state)
        self.assertEqual(self.get("/?setup=guess").status_code, 401)
        self.assertEqual(self.get("/?setup=").status_code, 401)  # just the login page

    def test_pairing_ends_the_link(self):
        token = pairing.new_setup_token(self.state)
        pairing.pair(SERVER, FakeServer().code, self.state, session=FakeServer())
        self.assertEqual(pairing.setup_token(self.state), "")
        self.assertFalse(os.path.exists(pairing.setup_path(self.state)))
        self.assertEqual(self.get(f"/?setup={token}").status_code, 401)

    def test_sign_out_forgets_the_cookie(self):
        import requests
        res = requests.post(self.url + "/logout", allow_redirects=False, timeout=5)
        self.assertEqual(res.status_code, 303)
        self.assertIn("Max-Age=0", res.headers["Set-Cookie"])


class AccountServer(FakeServer):
    """FakeServer plus Basil Server's admin sign-in routes."""

    USERS = {"justin": ("right", True, "Justin"), "sam": ("right", False, "Sam")}

    def __init__(self):
        super().__init__()
        self.sessions = {}
        self.down = False

    def request(self, method, url, headers=None, json=None, timeout=None):
        import requests
        if self.down:
            raise requests.ConnectionError("refused")
        path = url[len(SERVER):]
        if path == "/api/admin/login":
            user = self.USERS.get(json["username"])
            if not user or user[0] != json["password"]:
                return Response(401, {"error_message": "Wrong username or password"})
            token = f"s{len(self.sessions)}"
            self.sessions[token] = json["username"]
            return Response(200, {"token": token})
        if path == "/api/admin/me":
            name = self.sessions[headers["BASIL-SESSION"]]
            pw, admin, display = self.USERS[name]
            return Response(200, {"user": {"username": name, "display_name": display},
                                  "is_admin": admin})
        if path == "/api/admin/logout":
            self.sessions.pop(headers["BASIL-SESSION"], None)
            return Response(204, None)
        return super().request(method, url, headers=headers, json=json, timeout=timeout)


class BasilSignInTest(unittest.TestCase):
    """A paired Pi's page signs in with Basil Server accounts."""

    def setUp(self):
        import threading
        from http.server import ThreadingHTTPServer
        import web_admin
        self.web_admin = web_admin
        self.dir = tempfile.mkdtemp()
        config = os.path.join(self.dir, "config.yaml")
        with open(config, "w") as f:
            f.write('web_admin:\n  token: "0123456789"\n')
        web_admin.Handler.cfg = web_admin.load_config(config)
        web_admin.Handler.tap = None
        self.state_file = web_admin.Handler.cfg["state_file"]
        self.server = AccountServer()
        pairing.pair(SERVER, self.server.code, self.state_file, session=self.server)
        real = pairing.check_login
        self.addCleanup(setattr, pairing, "check_login", real)
        pairing.check_login = lambda st, u, p: real(st, u, p, session=self.server)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_admin.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.web_admin.end_all_sessions()
        shutil.rmtree(self.dir)

    def post(self, path, data, cookie=None):
        import requests
        return requests.post(self.url + path, data=data, allow_redirects=False, timeout=5,
                             cookies={"basil_admin": cookie} if cookie else None)

    def sign_in(self, username="justin", password="right"):
        return self.post("/login", {"username": username, "password": password})

    def test_the_sign_in_screen_asks_for_a_basil_account(self):
        import requests
        body = requests.get(self.url + "/", timeout=5).text
        self.assertIn("name=username", body)
        self.assertNotIn("name=token", body)
        self.assertIn("192.168.1.10:9283", body)

    def test_an_admin_signs_in(self):
        res = self.sign_in()
        self.assertEqual(res.status_code, 303)
        sid = res.cookies["basil_admin"]
        self.assertNotEqual(sid, "0123456789")  # its own session, not the token
        self.assertEqual(self.web_admin.session_user(self.web_admin.Handler.cfg, sid)["name"],
                         "Justin")
        self.assertEqual(self.server.sessions, {})  # the server's session was closed

    def test_wrong_password_and_non_admins_are_refused(self):
        res = self.sign_in(password="wrong")
        self.assertEqual(res.status_code, 401)
        self.assertIn("Wrong username or password", res.text)
        res = self.sign_in("sam")
        self.assertEqual(res.status_code, 401)
        self.assertIn("Sam isn&#x27;t an admin", res.text)

    def test_with_the_server_down_the_token_is_offered(self):
        self.server.down = True
        res = self.sign_in()
        self.assertEqual(res.status_code, 503)
        self.assertIn("name=token", res.text)
        res = self.post("/login", {"token": "0123456789"})
        self.assertEqual(res.status_code, 303)

    def test_sign_out_and_unpairing_end_the_session(self):
        cfg = self.web_admin.Handler.cfg
        sid = self.sign_in().cookies["basil_admin"]
        self.post("/logout", {}, cookie=sid)
        self.assertIsNone(self.web_admin.session_user(cfg, sid))
        sid = self.sign_in().cookies["basil_admin"]
        pairing.forget(self.state_file)
        self.assertIsNone(self.web_admin.session_user(cfg, sid))
