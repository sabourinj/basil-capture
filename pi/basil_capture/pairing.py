"""Pairing with Basil Server, and running from the configuration it hands out.

Basil Server's admin page shows a pairing code as a QR code holding
`basilpair:<server address>/<code>`. Scanning it here (or typing it on the web
admin page) sends the code to the server's POST /api/basil/devices/pair, which
answers with this Pi's own API key and its configuration: the scan settings an
admin sets on the server, the user's MQTT broker, and this device's MQTT topic
prefix. All of that is kept in state/device.json beside config.yaml (mode 0600:
it holds the key and the broker password), so the Pi starts from it even while
the server is down.

Which configuration runs:
  * state/device.json exists: the server's. config.yaml still supplies what is
    the Pi's own (scanner, web admin, offline queue path, reject patterns).
  * otherwise config.yaml's grocy and mqtt sections, as before pairing existed.
    Such a Pi can still be paired by scanning a code.
  * neither: the Pi waits for a pairing code.

While paired, a heartbeat thread reports to the server every minute. When the
server says the configuration changed, or that the key is no longer valid (the
device was removed), main.py restarts itself to pick that up.
"""
import json
import os
import platform
import re
import secrets
import socket
import subprocess
import threading
import time
import uuid

import requests

PAIR_PREFIX = "basilpair:"
HEARTBEAT_SEC = 60
TIMEOUT = 10
PI_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Every MQTT topic the Pi and its display use, under the device's prefix. The
# Indicator builds the same names from its `topic_prefix` substitution.
TOPIC_SUFFIXES = {
    "status_topic": "status",
    "availability_topic": "availability",
    "ready_topic": "ready",
    "history_topic": "history",
    "undo_topic": "undo",
    "list_topic": "shopping_list",
    "result_sec_topic": "settings/result_sec",
    "scan_mode_topic": "settings/scan_mode",
    "repeat_topic": "repeat",
    "print_topic": "print_label",
    "queue_topic": "queue_depth",
}

# Server settings that belong in config.yaml's grocy and behavior sections
GROCY_SETTINGS = ("consume_amount", "spoil_on_consume", "shopping_list_id",
                  "shopping_list_amount")
BEHAVIOR_SETTINGS = ("consume_timeout_sec", "result_display_sec")


class PairError(Exception):
    """Pairing or talking to the server failed; the message says why."""


class Unpaired(Exception):
    """The server no longer knows this device's key: it was removed."""


def state_path(config_path):
    return os.path.join(os.path.dirname(os.path.abspath(config_path)),
                        "state", "device.json")


def parse_pair_scan(text):
    """(server address, code) for a scanned `basilpair:` code, else None.

    HID scanners type lowercase, so the prefix is matched without case; the
    server accepts the code in any case too."""
    text = (text or "").strip()
    if not text.lower().startswith(PAIR_PREFIX):
        return None
    rest = text[len(PAIR_PREFIX):]
    server, _, code = rest.rpartition("/")
    if not re.match(r"^https?://[^\s/]+", server, re.IGNORECASE) or not code:
        return None
    return server.rstrip("/"), code


def parse_typed(server, code):
    """A code typed on the web admin page: either a whole `basilpair:...`, or
    a server address and a code."""
    whole = parse_pair_scan(code)
    if whole:
        return whole
    server = (server or "").strip().rstrip("/")
    if server.endswith("/api"):
        server = server[:-4]
    if not re.match(r"^https?://[^\s/]+", server, re.IGNORECASE):
        raise PairError("The server's address must look like http://192.168.1.10:9283")
    code = re.sub(r"[\s-]", "", code or "")
    if not code:
        raise PairError("Type the pairing code shown on Basil Server's admin page")
    return server, code


def load_state(path):
    try:
        with open(path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    if not state.get("server") or not state.get("api_key"):
        return None
    return state


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def setup_path(state_file):
    """Where an unpaired Pi keeps the setup token its QR code carries."""
    return os.path.join(os.path.dirname(state_file), "setup_token")


def new_setup_token(state_file):
    """A fresh token for the Scan to Pair QR code: it signs a phone in to the
    web admin page while this Pi is unpaired, and stops working once it pairs.
    The web admin runs as its own service, so the two share it through a
    file."""
    token = secrets.token_urlsafe(16)
    path = setup_path(state_file)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.replace(path + ".tmp", path)
    return token


def setup_token(state_file):
    """The current setup token, or "" when there is none or the Pi is paired."""
    if load_state(state_file) is not None:
        return ""
    try:
        with open(setup_path(state_file)) as f:
            return f.read().strip()
    except OSError:
        return ""


def forget(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def hardware_id():
    node = uuid.getnode()
    return ":".join(f"{(node >> s) & 0xff:02x}" for s in range(40, -1, -8))


def version():
    """The checkout's commit, which is Capture's version (it has no numbers)."""
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=PI_DIR,
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _error(res):
    try:
        message = res.json().get("error_message")
    except ValueError:
        message = None
    return message or f"Basil Server answered {res.status_code}"


def admin_url(file_cfg, setup=None):
    """This Pi's web admin page, for the unpaired screen's QR code, or "" when
    there is no page a phone could open. With `setup`, the link signs in."""
    web = file_cfg.get("web_admin") or {}
    if not web.get("token"):
        return ""
    host = str(web.get("host") or "0.0.0.0")
    if host.startswith("127.") or host in ("localhost", "::1"):
        return ""
    if host in ("0.0.0.0", "::"):
        host = lan_address()
    url = f"http://{host}:{int(web.get('port', 8088))}/"
    return url + f"?setup={setup}" if setup else url


def lan_address():
    """The address other devices reach this Pi at. Connecting a UDP socket
    sends nothing; it only picks the interface the default route uses."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            address = s.getsockname()[0]
        if not address.startswith("0."):
            return address
    except OSError:
        pass
    return socket.gethostname() + ".local"  # no network yet: mDNS


def pair(server, code, path, name=None, session=requests):
    """Pairs with the server, saves the state and returns it. The device is
    called `name` on the server, or this Pi's hostname."""
    try:
        res = session.post(f"{server}/api/basil/devices/pair", timeout=TIMEOUT, json={
            "code": code,
            "name": (name or "").strip() or socket.gethostname(),
            "hostname": socket.gethostname(),
            "hardware_id": hardware_id(),
            "version": version(),
            "platform": platform.platform(),
        })
    except requests.RequestException as e:
        raise PairError(f"Couldn't reach Basil Server at {server}: {e}")
    if res.status_code == 404:
        raise PairError(f"{server} is not a Basil Server that pairs devices "
                        "(it needs version 0.2.0 or later)")
    if not res.ok:
        raise PairError(_error(res))
    body = res.json()
    state = {
        "server": server,
        "api_key": body.pop("api_key"),
        "device_id": body["device"]["id"],
        "paired_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "config": body,
    }
    save_state(path, state)
    forget(setup_path(path))  # the QR code's sign-in link stops working
    return state


def _call(state, method, path, session=requests, **kw):
    try:
        res = session.request(method, f"{state['server']}/api/basil/devices/me/{path}",
                              headers={"GROCY-API-KEY": state["api_key"]},
                              timeout=TIMEOUT, **kw)
    except requests.RequestException as e:
        raise PairError(f"Couldn't reach Basil Server: {e}")
    # 401: the key was revoked. 404: the key works but is no device's.
    if res.status_code in (401, 404):
        raise Unpaired(_error(res))
    if not res.ok:
        raise PairError(_error(res))
    return res.json()


class LoginRefused(Exception):
    """Basil Server answered, and the answer is no."""


def check_login(state, username, password, session=requests):
    """Checks a Basil Server username and password for the web admin page,
    and returns the user. Only the server's admins get in. The server session
    this opens is closed again at once: the page keeps its own.

    Raises LoginRefused for a wrong password or a user who isn't an admin,
    and PairError when the server can't be reached."""
    server = state["server"]
    try:
        res = session.post(f"{server}/api/admin/login", timeout=TIMEOUT,
                           json={"username": username, "password": password})
        if res.status_code in (400, 401, 403):
            raise LoginRefused(_error(res))
        if not res.ok:
            raise PairError(_error(res))
        token = res.json()["token"]
        headers = {"BASIL-SESSION": token}
        try:
            me = session.request("GET", f"{server}/api/admin/me",
                                 headers=headers, timeout=TIMEOUT)
            if not me.ok:
                raise PairError(_error(me))
            me = me.json()
        finally:
            try:
                session.request("POST", f"{server}/api/admin/logout",
                                headers=headers, timeout=TIMEOUT)
            except requests.RequestException:
                pass
    except requests.RequestException as e:
        raise PairError(f"Couldn't reach Basil Server: {e}")
    user = me.get("user") or {}
    name = user.get("display_name") or user.get("username") or username
    if not me.get("is_admin"):
        raise LoginRefused(f"{name} isn't an admin on Basil Server.")
    return {"username": user.get("username") or username, "name": name}


def refresh_config(state, path, session=requests):
    """Fetches the device's config from the server and saves it."""
    state["config"] = _call(state, "GET", "config", session=session)
    save_state(path, state)
    return state


def heartbeat(state, status, session=requests):
    """Reports to the server; returns the server's config_version."""
    body = {"version": version(), **(status or {})}
    return _call(state, "POST", "heartbeat", session=session, json=body)["config_version"]


def topics(prefix):
    return {key: f"{prefix}/{suffix}" for key, suffix in TOPIC_SUFFIXES.items()}


def effective_config(file_cfg, state):
    """The configuration main.py runs with: config.yaml's, or the server's laid
    over the parts of config.yaml that are the Pi's own."""
    file_cfg = file_cfg or {}
    if state is None:
        return file_cfg
    server = state["config"]
    settings = server.get("settings") or {}
    cfg = dict(file_cfg)
    cfg["grocy"] = {
        "base_url": f"{state['server']}/api",
        "api_key": state["api_key"],
        **{k: settings[k] for k in GROCY_SETTINGS if k in settings},
    }
    behavior = dict(file_cfg.get("behavior") or {})
    behavior.update({k: settings[k] for k in BEHAVIOR_SETTINGS if k in settings})
    behavior.setdefault("consume_timeout_sec", 5)
    behavior.setdefault("scan_min_length", 4)
    cfg["behavior"] = behavior
    scanner = dict(file_cfg.get("scanner") or {})
    if settings.get("beeps"):
        scanner["beeps"] = {**(scanner.get("beeps") or {}), **settings["beeps"]}
    cfg["scanner"] = scanner
    broker = server.get("mqtt")
    own_mqtt = file_cfg.get("mqtt") or {}
    if broker:
        prefix = broker["topic_prefix"]
        cfg["mqtt"] = {
            "host": broker["host"],
            "port": broker.get("port", 1883),
            "username": broker.get("username"),
            "password": broker.get("password"),
            "tls": bool(broker.get("tls")),
            # Home Assistant knows the Pi by its client id (discovery builds
            # the device's id from it), so a client_id already in config.yaml
            # stays: pairing mustn't turn its entities into a new device.
            "client_id": own_mqtt.get("client_id") or broker.get("client_id")
                         or "basil-capture-pi",
            "discovery": own_mqtt.get("discovery", True),
            **topics(prefix),
            "display_availability_topics": [f"{prefix}/indicator/availability"],
        }
    else:
        # No broker set on the server: the Pi's own, if it has one
        cfg["mqtt"] = file_cfg.get("mqtt")
    return cfg


class Heartbeat(threading.Thread):
    """Reports to the server every minute. Calls on_change() when the server's
    config moved on (after saving it), and on_unpaired() when the server no
    longer knows the key, twice in a row so a server restart can't unpair."""

    def __init__(self, state, path, status, on_change, on_unpaired,
                 interval=HEARTBEAT_SEC, session=requests):
        super().__init__(daemon=True, name="basil-heartbeat")
        self.state, self.path, self.status = state, path, status
        self.on_change, self.on_unpaired = on_change, on_unpaired
        self.interval, self.session = interval, session
        self._stop = threading.Event()
        self._refused = 0

    def beat(self):
        try:
            current = heartbeat(self.state, self.status(), session=self.session)
            self._refused = 0
            if current != self.state["config"].get("config_version"):
                refresh_config(self.state, self.path, session=self.session)
                self.on_change()
        except Unpaired as e:
            self._refused += 1
            print(f"Basil Server refused this device's key ({e})")
            if self._refused >= 2:
                forget(self.path)
                self.on_unpaired()
        except PairError as e:
            print(f"Heartbeat failed: {e}")

    def run(self):
        while not self._stop.wait(self.interval):
            self.beat()

    def stop(self):
        self._stop.set()
