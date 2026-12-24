#!/usr/bin/env python3
"""A small web GUI for updating Basil Capture on the Pi, instead of SSH.

Shows the current branch and commit, lists the branches it can see, and offers
fetch / checkout / pull / restart. That is the whole feature set: it exists so
"try the other branch on the real hardware" is three taps on a phone rather
than finding a laptop.

It also listens on MQTT, read-only, so the page can say what the scanner is
actually doing - which mode it is in, what it last saw, whether it came back
after the restart you just asked for. See basil_capture/mqtt_tap.py.

Run as its own systemd service, separate from the capture service, so a crash
here can never stop scans - and so restarting the scanner from this page
doesn't restart the thing serving the page.

Security, because this does change what code the Pi runs:

  - A token is REQUIRED. With no `web_admin.token` in config.yaml the service
    refuses to start rather than coming up unprotected.
  - Every git call is a list of arguments to subprocess, never a shell string,
    so nothing typed in a browser can become a command.
  - A branch name is only accepted if it is in the list git itself just
    reported. That is an allowlist of real refs, not a pattern to outsmart.
  - The session cookie is HttpOnly and SameSite=Lax, and every action also
    carries the token in its POST body, so another site can't drive this one.

It is still a LAN tool with one shared password: keep it on a network you
trust, and don't forward the port.
"""
import hmac
import html
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote

import yaml

# Only needed for the MQTT panel. The page's real job is fixing a Pi that
# isn't working, so a missing paho must not be what stops it loading.
try:
    from basil_capture.mqtt_tap import MqttTap
except ImportError:                                     # pragma: no cover
    MqttTap = None
# Pairing with Basil Server needs requests; without it the card says so.
try:
    from basil_capture import pairing
except ImportError:                                     # pragma: no cover
    pairing = None

# Derive the repo from where this file lives, so the service works whatever
# the checkout is called and whoever owns it - the unit file's paths and the
# real ones have drifted before.
PI_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(PI_DIR)

GIT_TIMEOUT = 120          # a pull over a slow link, not a hung one
DEFAULT_SERVICE = "basil-capture"
COOKIE = "basil_admin"

# Basil Server sign-ins, in memory: restarting the web server signs everyone
# out. session id -> {"user": {...}, "expires": epoch seconds}
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
SESSION_SEC = 12 * 3600


def paired_state(cfg):
    return pairing.load_state(cfg["state_file"]) if pairing else None


def session_user(cfg, sid):
    """The Basil Server user a session belongs to, or None. A session ends
    with its time, and with the pairing it was checked against."""
    if not sid or paired_state(cfg) is None:
        return None
    with SESSIONS_LOCK:
        entry = SESSIONS.get(sid)
        if entry is None:
            return None
        if entry["expires"] < time.time():
            del SESSIONS[sid]
            return None
        return entry["user"]


def start_session(user):
    sid = secrets.token_urlsafe(32)
    with SESSIONS_LOCK:
        now = time.time()
        for old in [k for k, v in SESSIONS.items() if v["expires"] < now]:
            del SESSIONS[old]
        SESSIONS[sid] = {"user": user, "expires": now + SESSION_SEC}
    return sid


def end_all_sessions():
    with SESSIONS_LOCK:
        SESSIONS.clear()


def end_session(sid):
    with SESSIONS_LOCK:
        SESSIONS.pop(sid, None)
# One-shot cookie carrying an action's outcome across the redirect that
# follows it, so the result still has somewhere to appear once the POST
# has been turned into a GET.
FLASH = "basil_flash"
# Plenty for "Now on main" or a pull's summary, and small enough that a
# surprise (a merge dump, say) can't push the header past what a browser
# or the server will take.
FLASH_MAX = 2000


class CommandError(Exception):
    """A command the page ran came back non-zero."""


def run(args, cwd=REPO, timeout=GIT_TIMEOUT):
    """Run a command as a list of arguments. Never a shell string."""
    try:
        p = subprocess.run(args, cwd=cwd, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True)
    except subprocess.TimeoutExpired:
        raise CommandError(f"{args[0]} timed out after {timeout}s")
    except OSError as e:
        raise CommandError(f"{args[0]}: {e}")
    if p.returncode != 0:
        raise CommandError(p.stdout.strip() or f"{args[0]} failed "
                                               f"({p.returncode})")
    return p.stdout.strip()


def git(*args):
    return run(["git", *args])


# ------------------------------------------------------------------ repo state

def branches():
    """Every branch git can see, local and on origin, deduplicated.

    This doubles as the allowlist for checkout: a name that isn't here is not
    accepted, so there is nothing to sanitise.
    """
    # Full refnames, not %(refname:short): git shortens
    # refs/remotes/origin/HEAD to plain "origin", which would otherwise show
    # up as a branch you could try to check out.
    out = git("for-each-ref", "--format=%(refname)",
              "refs/heads", "refs/remotes/origin")
    names = []
    for line in out.splitlines():
        ref = line.strip()
        if ref == "refs/remotes/origin/HEAD":
            continue
        for prefix in ("refs/heads/", "refs/remotes/origin/"):
            if ref.startswith(prefix):
                short = ref[len(prefix):]
                break
        else:
            continue
        if short and short not in names:
            names.append(short)
    return sorted(names)


def local_only():
    """Branches that exist here but not on origin.

    Usually the leftovers of a merged PR whose branch was deleted on GitHub.
    They stay switchable - a branch made on the Pi would be unreachable
    otherwise - but the page says which they are, so nobody waits for an
    update that is never coming.
    """
    try:
        here = {r.strip()[len("refs/heads/"):]
                for r in git("for-each-ref", "--format=%(refname)",
                             "refs/heads").splitlines() if r.strip()}
        there = {r.strip()[len("refs/remotes/origin/"):]
                 for r in git("for-each-ref", "--format=%(refname)",
                              "refs/remotes/origin").splitlines() if r.strip()}
    except CommandError:
        return set()
    return here - there


def dirty():
    """Modified tracked files, which an update would fight over.

    Untracked files are deliberately not counted: config.yaml and venv/ are
    ignored, but a stray log or scratch script shouldn't block an update, and
    git itself refuses a checkout that would overwrite an untracked file - so
    that case still surfaces, as the error from git.
    """
    return bool(git("status", "--porcelain", "--untracked-files=no"))


def state():
    """Everything the page shows about the checkout."""
    info = {"repo": REPO, "error": None}
    try:
        info["branch"] = git("rev-parse", "--abbrev-ref", "HEAD")
        info["commit"] = git("log", "-1", "--format=%h %s")
        info["when"] = git("log", "-1", "--format=%cr")
        info["dirty"] = dirty()
        info["branches"] = branches()
        info["local_only"] = local_only()
        info["checked"] = checked_ago()
        info["check_error"] = _fetch["error"]
        try:
            counts = git("rev-list", "--left-right", "--count",
                         "@{upstream}...HEAD").split()
            info["behind"], info["ahead"] = int(counts[0]), int(counts[1])
        except (CommandError, IndexError, ValueError):
            # No upstream set: not an error, just nothing to compare against.
            info["behind"] = info["ahead"] = None
    except CommandError as e:
        info["error"] = str(e)
        info.setdefault("branches", [])
        info.setdefault("local_only", set())
        info.setdefault("checked", checked_ago())
        info.setdefault("check_error", _fetch["error"])
    return info


def service_log(service, lines=40):
    try:
        return run(["journalctl", "-u", service, "-n", str(lines),
                    "--no-pager"], timeout=20)
    except CommandError as e:
        return f"(could not read the log: {e})"


# ---------------------------------------------------------------------- actions

# Asking GitHub what is new was a button, which meant the page you were
# looking at was as current as you had remembered to make it. It happens on
# load now, throttled: a reload is the way to force one, and the actions that
# redirect back here (and a browser's double load) don't each pay for it.
AUTO_FETCH_SEC = 30
FETCH_TIMEOUT = 10
# "at" throttles; "ok_at" is what the page reports, so a failed attempt
# can't pass itself off as a check that worked.
_fetch = {"at": 0.0, "ok_at": None, "error": None, "ever": False}


def auto_fetch():
    """Fetch if the last one has gone stale. Never raises: being unable to
    reach GitHub is worth a line on the page, not an error instead of one."""
    now = time.monotonic()
    if _fetch["ever"] and now - _fetch["at"] < AUTO_FETCH_SEC:
        return
    try:
        run(["git", "fetch", "--prune", "origin"], timeout=FETCH_TIMEOUT)
        _fetch["error"] = None
        _fetch["ok_at"] = now
    except CommandError as e:
        _fetch["error"] = str(e)
    _fetch["at"] = now
    _fetch["ever"] = True


def checked_ago():
    """How long since the last fetch, in words, or None if there wasn't one."""
    if _fetch["ok_at"] is None:
        return None
    secs = int(time.monotonic() - _fetch["ok_at"])
    if secs < 10:
        return "just now"
    if secs < 90:
        return f"{secs} seconds ago"
    return f"{secs // 60} minutes ago"


def do_checkout(cfg, branch):
    if branch not in branches():
        raise CommandError(f"Unknown branch {branch!r}")
    if dirty():
        raise CommandError("Tracked files have uncommitted changes. "
                           "Sort them out over SSH first.")
    local = git("for-each-ref", "--format=%(refname:short)", "refs/heads")
    if branch in local.splitlines():
        git("checkout", branch)
    else:
        git("checkout", "-b", branch, "--track", f"origin/{branch}")
    return f"Now on {branch}. Restart the service to run it."


def do_pull(cfg):
    if dirty():
        raise CommandError("Tracked files have uncommitted changes. "
                           "Sort them out over SSH first.")
    # --ff-only so this can never invent a merge commit on the Pi.
    out = git("pull", "--ff-only")
    if "up to date" in out.lower():
        return out
    return f"{out}\nRestart the service to run it."


def do_restart_web(cfg):
    """Restart the web admin itself - the one thing it could not update.

    Not via systemctl: asking systemd to restart the unit you are serving
    from needs its own sudoers rule, and the client can be killed mid-job.
    The unit is Restart=on-failure, so exiting non-zero is all it takes;
    systemd brings us back after RestartSec. The exit is deferred by a
    couple of seconds so this request - and the browser's follow-up GET of
    the waiting page - are answered first.
    """
    if not os.environ.get("INVOCATION_ID"):
        # Started by hand, so nothing would bring it back.
        raise CommandError("Not running under systemd: restart it yourself.")

    def bye():
        print("Restarting on request from the web admin page", file=sys.stderr)
        sys.stderr.flush()
        # _exit, not sys.exit: we are in a thread, and a clean shutdown of a
        # server whose point is to stop serving buys nothing.
        os._exit(1)

    threading.Timer(2.0, bye).start()
    return "Restarting the web server"


def do_restart(cfg):
    service = cfg["service"]
    # -n so it fails loudly instead of hanging on a password prompt that
    # nobody is there to answer. See the README for the sudoers line.
    run(["sudo", "-n", "systemctl", "restart", service], timeout=30)
    return f"Restarted {service}"


def _restart_both(cfg, done):
    """After pairing or unpairing: the scanner service restarts to run with
    it, and this page, whose MQTT panel watches the same broker, follows."""
    try:
        do_restart(cfg)
    except CommandError:
        return done + " Restart the service to use it."
    try:
        do_restart_web(cfg)
    except CommandError:
        pass
    return done


def do_pair(cfg, form):
    if pairing is None:
        raise CommandError("Pairing needs the requests package: run setup.sh again.")
    try:
        server, code = pairing.parse_typed(form.get("server", [""])[0],
                                           form.get("code", [""])[0])
        state = pairing.pair(server, code, cfg["state_file"],
                             name=form.get("name", [""])[0])
    except pairing.PairError as e:
        raise CommandError(str(e))
    end_all_sessions()  # they were checked against the old pairing
    return _restart_both(cfg, f"Paired with {server} as "
                              f"{state['config']['device']['name']}.")


def do_unpair(cfg):
    if pairing is None or pairing.load_state(cfg["state_file"]) is None:
        raise CommandError("This Pi isn't paired.")
    pairing.forget(cfg["state_file"])
    end_all_sessions()
    return _restart_both(cfg, "Unpaired. Remove it on Basil Server's admin "
                              "page too, which revokes its key.")


# The cards' title icons, as on Basil Server's admin page: its own for Status
# and Account, and Material's in the same style for the cards only Capture
# has. Drawn once (SPRITE) and used by each <h2> (hi()).
ICONS = {
    "status": "M20 13H4c-.55 0-1 .45-1 1v6c0 .55.45 1 1 1h16c.55 0 1-.45 1-1v-6c0-.55-.45-1-1-1zM7 19c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2zM20 3H4c-.55 0-1 .45-1 1v6c0 .55.45 1 1 1h16c.55 0 1-.45 1-1V4c0-.55-.45-1-1-1zM7 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2z",
    "server": "M3.9 12c0-1.71 1.39-3.1 3.1-3.1h4V7H7c-2.76 0-5 2.24-5 5s2.24 5 5 5h4v-1.9H7c-1.71 0-3.1-1.39-3.1-3.1zM8 13h8v-2H8v2zm9-6h-4v1.9h4c1.71 0 3.1 1.39 3.1 3.1s-1.39 3.1-3.1 3.1h-4V17h4c2.76 0 5-2.24 5-5s-2.24-5-5-5z",
    "branch": "M14 4l2.29 2.29-2.88 2.88 1.42 1.42 2.88-2.88L20 10V4zm-4 0H4v6l2.29-2.29 4.71 4.7V20h2v-8.41l-5.29-5.3z",
    "service": "M13 3h-2v10h2V3zm4.83 2.17l-1.42 1.42C17.99 7.86 19 9.81 19 12c0 3.87-3.13 7-7 7s-7-3.13-7-7c0-2.19 1.01-4.14 2.58-5.42L6.17 5.17C4.23 6.82 3 9.26 3 12c0 4.97 4.03 9 9 9s9-4.03 9-9c0-2.74-1.23-5.18-3.17-6.83z",
    "logs": "M19 3H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zm-5 14H7v-2h7v2zm3-4H7v-2h10v2zm0-4H7V7h10v2z",
    "account": "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 3c1.66 0 3 1.34 3 3s-1.34 3-3 3-3-1.34-3-3 1.34-3 3-3zm0 14.2c-2.5 0-4.71-1.28-6-3.22.03-1.99 4-3.08 6-3.08 1.99 0 5.97 1.09 6 3.08-1.29 1.94-3.5 3.22-6 3.22z",
}
SPRITE = ("<svg width=0 height=0 style='position:absolute' aria-hidden=true>"
          + "".join(f"<symbol id=i-{k} viewBox='0 0 24 24'><path d='{d}'/></symbol>"
                    for k, d in ICONS.items())
          + "</svg>")


def hi(name):
    """A card title's icon, from SPRITE; nothing for a name it hasn't."""
    return (f"<svg class=hi aria-hidden=true><use href='#i-{name}'/></svg>"
            if name in ICONS else "")


def fold(key, title, summary, body, open_=False):
    """A card that folds to its heading, as on Basil Server's admin page. The
    page remembers which are open (POLL_JS); `open_` is the default before
    anything is remembered. Its icon is the one ICONS has for `key`."""
    return (f"<details class='card fold' data-fold={key}{' open' if open_ else ''}>"
            f"<summary><h2>{hi(key)}{html.escape(title)}</h2>"
            f"<span class=sum>{summary}</span></summary>{body}</details>")


def pairing_card(cfg, hidden):
    """Whether this Pi is paired with Basil Server, and the form that pairs it."""
    if pairing is None:
        return fold("server", "Basil Server", "Unavailable",
                    "<p class=hint style='margin:0'>Pairing needs the requests "
                    "package.</p>")
    state = pairing.load_state(cfg["state_file"])
    form = (f"<form method=post action='/act' class=pair>{hidden}"
            "<input type=hidden name=action value=pair>"
            "<input name=server placeholder='http://192.168.1.10:9283' "
            "aria-label='Basil Server address' spellcheck=false>"
            "<input name=code placeholder='Pairing code' aria-label='Pairing code' "
            "spellcheck=false autocomplete=off>"
            "<input name=name maxlength=100 aria-label='Name in Basil' "
            f"placeholder='Name in Basil (default {html.escape(socket.gethostname())})'>"
            "<button>{label}</button></form>")
    if state is None:
        # Open until you fold it: pairing is the first thing to do
        return fold("server", "Basil Server", "Not paired",
                "<p class=hint style='margin-top:0'>On Basil "
                "Server's admin page, open Capture devices and Add a Capture, "
                "then scan its QR code with this Pi's scanner, or type the "
                "server's address and the code here.</p>"
                + form.replace("{label}", "Pair"), open_=True)
    config = state.get("config") or {}
    broker = config.get("mqtt") or {}
    rows = [("Server", state["server"]),
            ("Device", f"{config.get('device', {}).get('name', '?')} "
                       f"(#{state.get('device_id')})"),
            ("Acts as", (config.get("user") or {}).get("username") or "?"),
            ("Topics", f"{broker['topic_prefix']}/…" if broker else
                       "no MQTT broker set on the server"),
            ("Paired", state.get("paired_at") or "?")]
    dl = "".join(f"<dt>{html.escape(k)}</dt><dd>{html.escape(str(v))}</dd>"
                 for k, v in rows)
    host = state["server"].split("://", 1)[-1].rstrip("/")
    return fold("server", "Basil Server", f"Paired · {html.escape(host)}",
            f"<dl>{dl}</dl>"
            "<p class=hint>This Pi's name and settings are changed on Basil "
            "Server's admin page, under Capture devices. It picks them up "
            "within a minute.</p>"
            "<details><summary class=hint>Pair with another server</summary>"
            + form.replace("{label}", "Pair") +
            "</details><div class=row style='margin-top:.75rem'>"
            f"<form method=post action='/act'>{hidden}"
            "<input type=hidden name=action value=unpair>"
            "<button class=secondary onclick=\"return confirm('Unpair this "
            "Pi? It stops scanning into Basil until it pairs again.')\">"
            "Unpair</button></form></div>")


ACTIONS = {
    "pair": lambda cfg, form: do_pair(cfg, form),
    "unpair": lambda cfg, form: do_unpair(cfg),
    "restart_web": lambda cfg, form: do_restart_web(cfg),
    "pull": lambda cfg, form: do_pull(cfg),
    "restart": lambda cfg, form: do_restart(cfg),
    "checkout": lambda cfg, form: do_checkout(cfg, form.get("branch", [""])[0]),
}


# ------------------------------------------------------------------------- page

# The credit line at the foot of every page, as in the Android app's About
CREDIT = "Developed with \u2764\ufe0f in Massachusetts by Justin Sabourin"

STYLE = """
:root { color-scheme: dark; }
body { margin:0; padding:1.5rem; font:16px/1.5 system-ui,sans-serif;
       background:#5D3A50; color:#fff; }
main { max-width:40rem; margin:0 auto; }
/* A card's own title: smaller and quieter than the page's, because it
   names a group of controls rather than the page. */
h2 { font-size:.95rem; font-weight:600; letter-spacing:.03em;
     text-transform:uppercase; color:#D3D3D3; margin:0 0 .75rem; }
/* A title's icon, as on Basil Server's admin page */
h2:has(> .hi) { display:flex; align-items:center; gap:.5em; }
h2 > .hi { width:1.3em; height:1.3em; flex:none; fill:#A5D6A7; }
/* As in the READMEs' headers and Basil Server's admin page: Basil, the
   leaf, then what this part of Basil is, lighter. The leaf is 32px tall and
   the wordmark's capitals stand a little shorter (caps at 0.82). */
h1 { margin:0 0 1rem; display:flex; align-items:center; gap:.25em;\n     font-family:Roboto,"Segoe UI",system-ui,-apple-system,sans-serif;\n     font-weight:700; font-size:calc(32px / .82); line-height:1; }\nh1 .module { font-weight:300; color:#D3D3D3; }\n.logo { height:32px; width:auto; aspect-ratio:804 / 615; flex:none; }
.card { background:#422939; border-radius:12px; padding:1rem 1.25rem;
        margin-bottom:1rem; }
dl { display:grid; grid-template-columns:auto 1fr; gap:.25rem 1rem; margin:0; }
dt { color:#D3D3D3; } dd { margin:0; word-break:break-word; }
button, select { font:inherit; padding:.6rem 1rem; border-radius:999px;
                 border:0; }
button { background:#fff; color:#5D3A50; font-weight:600; cursor:pointer; }
button.secondary { background:#8E6C88; color:#fff; }
select { flex:1 1 12rem; min-width:0; background:#5D3A50; color:#fff; }
/* Inline so the three action buttons sit in a row; the branch picker is a
   card of its own, so it gets the dropdown and its button on one line, and
   wraps them on a narrow phone rather than overflowing. */
form { display:inline; }
form.card { display:flex; gap:.5rem; align-items:center; flex-wrap:wrap; }
/* The branch picker shares a row with Update this branch, so it is a flex
   row of its own that grows: the select takes the slack, and on a narrow
   phone the whole thing wraps instead of overflowing. */
form.picker { display:flex; gap:.5rem; align-items:center; flex-wrap:wrap;
              flex:1 1 20rem; min-width:0; }
.row { display:flex; gap:.5rem; flex-wrap:wrap; }
/* An outcome is a sentence, not a terminal dump: no inner pre box, but
   pre-wrap so git's own line breaks survive. */
.msg, .err { white-space:pre-wrap; }
/* The app's two pale fills, with the app's DARKER purple as ink rather than
   DeepPurple. The displays use DeepPurple on these, but their error title is
   large type where 4.46:1 is fine; this banner is a 16px sentence, where the
   bar is 4.5 and 4.46 misses it. Same pairing, the other end of it. */
.msg { background:#A5D6A7; color:#422939; }
.err { background:#EF9A9A; color:#422939; }
.warn { color:#FFCC80; }
/* The Status card's overall health, as on Basil Server's admin page */
.health { display:flex; align-items:center; gap:.5rem; font-weight:600; margin:0 0 .75rem; }
.health::before { content:''; flex:none; width:.75rem; height:.75rem; border-radius:50%; background:currentColor; }
.health.ok { color:#A5D6A7; } .health.warn { color:#FFCC80; } .health.bad { color:#EF9A9A; }
.notes { margin:-.25rem 0 .75rem; padding-left:1.1rem; font-size:14px; color:#D3D3D3; }
.notes.warn li { color:#FFCC80; } .notes li + li { margin-top:.2rem; }
.hint { color:#D3D3D3; font-size:14px; margin:-.5rem 0 1rem; }
/* A note under a list of details gets room of its own */
dl + .hint { margin-top:.75rem; }
/* The credit line, as in the Android app's About */
.credit { max-width:40rem; margin:2rem auto 1rem; text-align:center;
          color:#D3D3D3; font-size:13px; opacity:.8; }
pre { background:#32202D; padding:.75rem; border-radius:8px; overflow:auto;
      font-size:12px; max-height:18rem; }
/* flex:1 so it shares the login card's row with the Unlock button rather
   than pushing it onto a line of its own. */
a { color:#fff; }
.log { font-size:12px; font-family:ui-monospace,monospace; }
.ev { padding:.4rem 0; border-top:1px solid #5D3A50; }
.ev:first-child { border-top:0; padding-top:0; }
.evhead { color:#D3D3D3; }
/* break-all, not break-word: a payload is one long JSON token with no
   spaces to break at, and it must not push the page sideways. */
.evbody { word-break:break-all; margin-top:.1rem; }
details summary { cursor:pointer; margin:.5rem 0; }
form.pair { display:flex; gap:.5rem; align-items:center; flex-wrap:wrap; }
form.signin input { font:inherit; padding:.6rem; border-radius:8px; border:0;
                    flex:1 1 12rem; min-width:0; }
form.signin .hint { flex-basis:100%; margin:.25rem 0 0; }
/* Collapsible cards, as on Basil Server's admin page */
details.fold > summary { display:flex; align-items:center; gap:.6rem; list-style:none; cursor:pointer;
  margin:-1rem -1.25rem; padding:1rem 1.25rem; border-radius:12px; user-select:none; }
details.fold > summary::-webkit-details-marker { display:none; }
details.fold > summary h2 { margin:0; }
details.fold > summary .sum { color:#D3D3D3; font-size:14px; flex:1; text-align:right;
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
details.fold > summary::after { content:''; flex:none; width:.5rem; height:.5rem;
  margin:0 .2rem 0 .1rem; border-right:2px solid #D3D3D3; border-bottom:2px solid #D3D3D3;
  transform:translateY(-25%) rotate(45deg); transition:transform .15s; }
details.fold[open] > summary::after { transform:translateY(25%) rotate(-135deg); }
details.fold[open] > summary { margin-bottom:.75rem; }
details.fold > summary:hover h2 { color:#fff; }
input[type=password], form.pair input { font:inherit; padding:.6rem; border-radius:8px;
                       border:0; flex:1 1 12rem; min-width:0; }
/* The two logs share one card: a tab strip, and a panel that stays closed
   until it is asked for. Closed is the default on purpose - the service log
   costs a journalctl on the Pi and the MQTT log costs a couple of hundred
   rendered messages, and neither is worth paying for on a page you opened
   to press a button. */
.tabs { display:flex; gap:.5rem; flex-wrap:wrap; }
.tab { background:#5D3A50; color:#fff; font-weight:600; }
.tab[aria-expanded=true] { background:#fff; color:#5D3A50; }
.panel { margin-top:1rem; }
.panel[hidden] { display:none; }
.panel pre { margin:0; max-height:22rem; }
/* The Indicator's screen. One --u is one of its 480 pixels, so every size
   below is the firmware's own number. */
/* Side by side where there's room; on a phone, the screen goes under the
   list, centered. A grid rather than a wrapping row, so it never lands at
   some in-between width on the right of an empty line. */
.scan { display:grid; grid-template-columns:minmax(0, 1fr) 160px; gap:1rem;
        align-items:start; }
/* The card's title runs across both columns; the grid's gap spaces it */
.scan > h2 { grid-column:1 / -1; margin:0; }
@media (max-width: 34rem) {
  .scan { grid-template-columns:minmax(0, 1fr); }
  .scan #indicator { width:200px; justify-self:center; }
}
.ind { position:relative; width:100%; aspect-ratio:1;
       container-type:inline-size; overflow:hidden; border-radius:6px;
       background:var(--bg); outline:4px solid #111; outline-offset:0;
       font-family:Montserrat,system-ui,sans-serif; }
.ind * { --u:calc(100cqw / 480); }
.ind-head { position:absolute; inset:0 0 auto; height:calc(72 * var(--u));
            background:#422939; }
.ind-brand { position:absolute; left:calc(24 * var(--u)); top:50%;
             transform:translateY(-50%); display:flex; align-items:center;
             gap:calc(12 * var(--u)); color:#fff;
             font:700 calc(50 * var(--u))/1 Roboto,system-ui,sans-serif; }
.ind-brand img { height:calc(41 * var(--u)); aspect-ratio:804/615; }
.ind-icon { position:absolute; top:calc(8 * var(--u)); box-sizing:border-box;
            right:calc((12 + (var(--slot) - 1) * 80) * var(--u));
            width:calc(56 * var(--u)); height:calc(56 * var(--u));
            padding:calc(12 * var(--u)); fill:#fff; color:#fff;
            display:flex; align-items:center; justify-content:center;
            font:700 calc(28 * var(--u))/1 Montserrat,system-ui,sans-serif; }
.ind-bar { position:absolute; left:0; top:calc(72 * var(--u));
           height:calc(6 * var(--u)); background:var(--ink);
           animation:ind-drain linear forwards; }
@keyframes ind-drain { from { width:calc(var(--from) * 100%); } to { width:0; } }
.ind-reticle { position:absolute; left:calc(60 * var(--u)); top:calc(159 * var(--u));
               width:calc(360 * var(--u)); height:calc(210 * var(--u)); }
.ind-reticle i { position:absolute; width:calc(64 * var(--u)); height:calc(64 * var(--u));
                 border:0 solid #C9B8C4; }
.ind-reticle i:nth-child(1) { left:0; top:0; border-width:calc(8 * var(--u)) 0 0 calc(8 * var(--u)); }
.ind-reticle i:nth-child(2) { right:0; top:0; border-width:calc(8 * var(--u)) calc(8 * var(--u)) 0 0; }
.ind-reticle i:nth-child(3) { left:0; bottom:0; border-width:0 0 calc(8 * var(--u)) calc(8 * var(--u)); }
.ind-reticle i:nth-child(4) { right:0; bottom:0; border-width:0 calc(8 * var(--u)) calc(8 * var(--u)) 0; }
.ind-status { position:absolute; left:calc(20 * var(--u)); width:calc(440 * var(--u));
              top:calc(264 * var(--u)); transform:translateY(-50%);
              display:flex; flex-direction:column; align-items:center;
              gap:calc(24 * var(--u)); color:var(--ink); text-align:center;
              font-size:calc(28 * var(--u)); line-height:1.2; overflow-wrap:anywhere; }
.ind-title { font-weight:700; }
.ind-qr { background:#fff; padding:calc(12 * var(--u)); border-radius:calc(8 * var(--u)); }
.ind-qr i { display:block; width:calc(180 * var(--u)); height:calc(180 * var(--u));
            background:repeating-conic-gradient(#000 0 25%, #fff 0 50%) 0 0 / calc(30 * var(--u)) calc(30 * var(--u)); }
.ind-badge { height:calc(44 * var(--u)); line-height:calc(44 * var(--u));
             padding:0 calc(20 * var(--u)); border-radius:calc(22 * var(--u));
             background:var(--ink); color:var(--badge-ink);
             font-size:calc(20 * var(--u)); }
.ind-footer, .ind-pill { position:absolute; bottom:calc(16 * var(--u));
                         font-size:calc(20 * var(--u)); }
.ind-footer { left:calc(20 * var(--u)); width:calc(440 * var(--u));
              text-align:center; color:#D3D3D3; }
.ind-pill { left:calc(120 * var(--u)); width:calc(240 * var(--u));
            height:calc(48 * var(--u)); border-radius:calc(24 * var(--u));
            background:#A5D6A7; color:#5D3A50; display:flex;
            align-items:center; justify-content:center; }
.ind-pill span { transform:translateX(calc(-14 * var(--u))); }
.ind-pill svg { position:absolute; right:calc(14 * var(--u));
                width:calc(32 * var(--u)); fill:#5D3A50; }
/* The backlight is off: the screen under a shade, as Bulk's page draws it */
.ind-dark { position:absolute; inset:0; background:#000; opacity:.88; }
.ind-z { position:absolute; inset:0; display:flex; align-items:center;
         justify-content:center; color:#D3D3D3; font-size:calc(36 * var(--u)); }
"""


# Two seconds is a scan's worth of latency and about as often as a person
# glances at a phone; the handler it hits does no git and no journalctl, so
# it costs a JSON render of what is already in memory.
POLL_MS = 2000

# No framework and no build step, to keep the page's dependency list at
# "a browser". The fragments come from the server already rendered, so
# there is one copy of the formatting rather than one here and one in
# Python. A failed poll is ignored on purpose: the Pi rebooting, or this
# very service restarting itself, must leave a stale panel rather than an
# error where the panel was - the next poll puts it right.
POLL_JS = """
(function () {
  // What this page wants RIGHT NOW, re-read every tick rather than once at
  // load: the log panels open and close, and a closed one has to cost
  // nothing. The scanner panel is always live; at most one log is.
  function wanted() {
    var ids = [];
    if (document.getElementById('scanner')) ids.push('scanner');
    if (document.getElementById('indicator')) ids.push('indicator');
    var open = document.querySelector('.panel:not([hidden])');
    // A log inside a folded card is out of sight: don't fetch it
    if (open && !open.closest('details:not([open])')) ids.push(open.id);
    return ids;
  }
  var busy = false;
  async function tick() {
    if (busy || document.hidden) return;
    var ids = wanted();
    if (!ids.length) return;
    busy = true;
    try {
      var r = await fetch('/state?ids=' + ids.join(','), {cache: 'no-store'});
      if (r.ok) {
        var d = await r.json();
        for (var id in d) {
          var el = document.getElementById(id);
          if (el && d[id] !== null) el.innerHTML = d[id];
        }
      }
    } catch (e) { /* see above */ }
    busy = false;
  }
  // A tab opens its own panel and closes the other, so one log is on screen
  // at most, and clicking the open one closes it again - back to the state
  // the page loads in. tick() reads the result rather than being told.
  document.addEventListener('click', function (e) {
    var tab = e.target && e.target.closest && e.target.closest('.tab');
    if (!tab) return;
    var opening = tab.getAttribute('aria-expanded') !== 'true';
    var tabs = document.querySelectorAll('.tab');
    for (var i = 0; i < tabs.length; i++) {
      var mine = (tabs[i] === tab) && opening;
      tabs[i].setAttribute('aria-expanded', mine ? 'true' : 'false');
      var panel = document.getElementById(tabs[i].getAttribute('aria-controls'));
      if (panel) panel.hidden = !mine;
    }
    // Fill it now; waiting for the next beat shows an empty box first.
    if (opening) tick();
  });
  // Folded cards, remembered per browser like Basil Server's
  var FOLDS = 'basil-capture-folds', saved = {};
  try { saved = JSON.parse(localStorage.getItem(FOLDS)) || {}; } catch (e) {}
  document.querySelectorAll('details.fold').forEach(function (d) {
    if (d.dataset.fold in saved) d.open = saved[d.dataset.fold];
    d.addEventListener('toggle', function () {
      saved[d.dataset.fold] = d.open;
      try { localStorage.setItem(FOLDS, JSON.stringify(saved)); } catch (e) {}
      if (d.open) tick();
    });
  });
  setInterval(tick, %d);
  document.addEventListener('visibilitychange', tick);
  // ?tab=mqtt or ?tab=service opens one on load - an explicit request, not
  // a default. /mqtt redirects here with it, so old bookmarks still land on
  // the log they meant.
  var want = new URLSearchParams(location.search).get('tab');
  if (want) {
    var t = document.querySelector('.tab[data-tab="' + want + '"]');
    if (t) { t.closest('details').open = true; t.click(); }
  }
})();
""" % POLL_MS


# The displays' logo, served from the checkout so a pull updates it here too.
# The older paths are still tried: the firmware moved into hmi/ when the two
# displays became one config, and a Pi that has not pulled since still has the
# logo under its old name.
LOGO_CANDIDATES = (os.path.join(REPO, "hmi", "basil_logo.png"),
                   os.path.join(REPO, "reterminal", "basil_logo.png"),
                   os.path.join(REPO, "indicator", "basil_logo.png"))


def logo_path():
    for path in LOGO_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def page(body, refresh=None, live=False):
    # Basil, the leaf, then Capture, as in the README's header. alt is empty
    # on purpose: the words are right beside it, so a checkout without the
    # png loses a picture, not a word. The leaf is the tab's icon too.
    logo = logo_path()
    head = ("<h1 aria-label='Basil Capture'><span>Basil</span>"
            + ("<img src='/logo.png' class=logo alt=''>" if logo else "")
            + "<span class=module>Capture</span></h1>")
    icon = "<link rel=icon href='/logo.png'>" if logo else ""
    meta = (f"<meta http-equiv=refresh content='{refresh}'>"
            if refresh else "")
    script = f"<script>{POLL_JS}</script>" if live else ""
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"{meta}"
            f"<title>Basil Capture</title>{icon}<style>{STYLE}</style></head>"
            f"<body>{SPRITE}<main>{head}{body}</main>"
            f"<footer class=credit>{CREDIT}</footer>{script}</body></html>").encode()


def login_page(message="", server=None, token=False):
    """The sign-in screen. Paired with `server`, it takes a Basil Server
    username and password; otherwise, or with `token` (the server couldn't be
    reached), this Pi's token from config.yaml."""
    note = f"<div class='card err'>{html.escape(message)}</div>" if message else ""
    if server and not token:
        host = html.escape(server.split("://", 1)[-1].rstrip("/"))
        return page(f"{note}"
                    "<form class='card signin' method=post action='/login'>"
                    "<input name=username placeholder='Username' "
                    "autocomplete=username autofocus required aria-label=Username>"
                    "<input type=password name=password placeholder='Password' "
                    "autocomplete=current-password required aria-label=Password>"
                    "<button>Sign in</button>"
                    f"<p class=hint>Your Basil Server account, at {host}. "
                    "Admins only.</p></form>")
    return page(f"{note}"
                "<form class=card method=post action='/login'>"
                "<input type=password name=token placeholder='Token' autofocus "
                "aria-label=Token><button>Unlock</button></form>")


def restarting_page():
    """Shown while the service is away. Ten seconds covers the unit's
    RestartSec plus a slow start; a page that arrives early just reloads."""
    return page("<div class='card msg'>Restarting the web server. This page "
                "comes back on its own in a few seconds.</div>",
                refresh="10; url=/")


def checked_line(st):
    """When GitHub was last asked, and whether it answered."""
    if st.get("check_error"):
        return ("<span class=warn>couldn't reach GitHub</span>"
                + (f" · last checked {html.escape(st['checked'])}"
                   if st.get("checked") else ""))
    return html.escape(st.get("checked") or "not yet")


def dash(value):
    """A value, or an em dash. Nothing here is guaranteed to have arrived."""
    return html.escape(str(value)) if value not in (None, "") else "&mdash;"


def ago(ts):
    """Seconds-since-the-epoch as words, for a timestamp out of a payload."""
    try:
        secs = int(time.time() - float(ts))
    except (TypeError, ValueError):
        return None
    if secs < 0:
        return None
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    return f"{secs // 3600}h ago"


def health(s):
    """One verdict for the whole Capture, as Basil Server's admin page gives:
    ("ok" | "warn" | "bad", its label, the reasons).

    Red is "scans aren't being captured": the capture service is down, the
    broker can't be reached (so nothing gets through, and this page is blind),
    or the Pi isn't paired. Amber is "capturing, but something is off": Basil
    Server can't be reached, so scans wait in the queue; scans are queued at
    all; the Indicator is offline (scanning still works, nothing shows it);
    or the page is still waiting to hear from the broker or the service.
    """
    bad, warn = [], []
    if s["error"]:
        bad.append(f"Can't reach the MQTT broker: {s['error']}.")
    elif not s["connected"]:
        warn.append("Connecting to the MQTT broker.")
    if s["available"] is not None and not s["online"]:
        bad.append("The capture service is offline: scans aren't captured.")
    elif s["available"] is None and s["connected"]:
        warn.append("No word from the capture service yet.")
    if s["status"] == "unpaired":
        bad.append("Not paired with Basil Server.")
    elif s["status"] == "offline":
        warn.append("Can't reach Basil Server. Scans wait in the queue.")
    if s["queue"]:
        warn.append(f"{s['queue']} scan{'s' if s['queue'] != 1 else ''} "
                    "queued, waiting for Basil Server.")
    if s.get("display") and s["display"] != "online":
        warn.append("The Indicator is offline. Scanning still works.")
    level = "bad" if bad else "warn" if warn else "ok"
    label = {"bad": "Needs attention", "warn": "Running, with a warning",
             "ok": "Healthy"}[level]
    return level, label, bad + warn


def health_html(s):
    level, label, reasons = health(s)
    items = "".join(f"<li>{html.escape(r)}</li>" for r in reasons)
    return (f"<div class='health {level}' role=status>{label}</div>"
            + (f"<ul class='notes {level}'>{items}</ul>" if items else ""))


def screen_asleep(s):
    """Whether the Indicator's backlight is off, as far as the broker knows.

    Only on the display's own word ("asleep" on its screen topic): firmware
    older than that topic never says, and its screen is shown as lit. A
    display that is offline is offline, whatever it said before it went;
    and with no broker the retained word is only a memory, so neither is
    called asleep.
    """
    return (s.get("screen_state") == "asleep" and s["connected"]
            and s.get("display") != "offline")


def scanner_inner(tap):
    """What the scanner is doing, from the broker rather than from here.

    The whole card is about a service this one deliberately knows nothing
    about, so every line degrades to a dash: no broker, no retained state,
    or a Pi that has never run are all "we don't know", not errors.

    Inner HTML only: /state hands this back every couple of seconds and the
    page swaps it in, so the card stays current without a reload - and
    without a reload's git fetch and journalctl.
    """
    if tap is None:
        return ("<div class='health warn' role=status>Running, with a warning</div>"
                "<strong>Scanner</strong>"
                "<p class=hint style='margin:.5rem 0 0'>No <code>mqtt</code> "
                "section in config.yaml, so this page can't see what the "
                "scanner is doing.</p>")

    # The broker, the capture service (its MQTT birth and Last Will: the
    # retained value the broker last heard, so a Pi that lost power reads
    # "online" until the broker gives up on its keepalive), the queue and the
    # Indicator are summed up in the health line and its reasons.
    s = tap.snapshot()
    seen = ago(s["at"])
    last = dash(s["last"]) + (f" <span class=hint>· {html.escape(seen)}</span>"
                              if seen else "")
    # The retained mode outlives a pairing; an unpaired Pi scans nothing, so
    # it has none, and the Indicator shows no mode either.
    mode = ("&mdash; <span class=hint>· not paired</span>"
            if s["status"] == "unpaired" else dash(s["mode_name"]))
    screen = "Asleep" if screen_asleep(s) else dash(s["status_name"])
    return (health_html(s) + f"<dl><dt>Mode</dt><dd>{mode}</dd>"
            f"<dt>Screen</dt><dd>{screen}</dd>"
            f"<dt>Last item</dt><dd>{last}</dd></dl>")


# The Indicator's palette and its 480 x 480 layout, from hmi/basil-hmi.yaml
# and hardware-indicator.yaml. Change them together.
IND_BG, IND_BG_DARK, IND_INK_DARK = "#5D3A50", "#422939", "#5D3A50"
IND_COLORS = {"success": "#A5D6A7", "error": "#EF9A9A", "scanning": "#8E6C88",
              "queued": "#FFCC80", "found": IND_BG_DARK}

# Material icons (Apache 2.0), the glyphs the Indicator's header draws.
IND_ICONS = {
    "settings": "M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.49.49 0 0 0-.59-.22l-2.39.96a7 7 0 0 0-1.62-.94l-.36-2.54a.48.48 0 0 0-.48-.41h-3.84a.47.47 0 0 0-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.48.48 0 0 0-.59.22L2.74 8.87a.47.47 0 0 0 .12.61l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32a.48.48 0 0 0-.12-.61zM12 15.6a3.6 3.6 0 1 1 0-7.2 3.6 3.6 0 0 1 0 7.2z",
    "recent": "M13 3a9 9 0 0 0-9 9H1l3.89 3.89.07.14L9 12H6a7 7 0 1 1 2.06 4.94l-1.42 1.42A9 9 0 1 0 13 3zm-1 5v5l4.28 2.54.72-1.21-3.5-2.08V8z",
    "undo": "M12.5 8c-2.65 0-5.05.99-6.9 2.6L2 7v9h9l-3.62-3.62A7.95 7.95 0 0 1 12.5 9.5c3.54 0 6.55 2.31 7.6 5.5l2.37-.78C21.08 11.03 17.15 8 12.5 8z",
    "list": "M11 9h2V6h3V4h-3V1h-2v3H8v2h3zm-4 9a2 2 0 1 0 0 4 2 2 0 0 0 0-4zm10 0a2 2 0 1 0 0 4 2 2 0 0 0 0-4zm-9.83-3.25.03-.12.9-1.63h7.45c.75 0 1.41-.41 1.75-1.03l3.86-7.01L19.42 4l-1.1 2-2.76 5H8.53l-.13-.27L6.16 6l-.95-2-.94-2H1v2h2l3.6 7.59-1.35 2.45A2 2 0 0 0 7 18h12v-2H7.42a.25.25 0 0 1-.25-.25z",
    "print": "M19 8H5a3 3 0 0 0-3 3v6h4v4h12v-4h4v-6a3 3 0 0 0-3-3zm-3 11H8v-5h8zm3-7a1 1 0 1 1 0-2 1 1 0 0 1 0 2zm-1-9H6v4h12z",
    "caret": "M12 8l-6 6 1.41 1.41L12 10.83l4.59 4.58L18 14z",
}


def ind_ink(color):
    """refresh_screen's ink_for(): dark ink on a pale screen, white otherwise."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return IND_INK_DARK if (r * 299 + g * 587 + b * 114) // 1000 > 140 else "#FFFFFF"


def ind_icon(name, slot):
    """A header button. Slots count from the right, as icon_x1..3 do."""
    return (f"<svg class=ind-icon style='--slot:{slot}' viewBox='0 0 24 24' "
            f"aria-label='{name}'><path d='{IND_ICONS[name]}'/></svg>")


def indicator_inner(tap, now=None):
    """The Indicator's main screen, redrawn from what it is sent.

    The same topics, the same decisions as refresh_screen in the firmware,
    so this is what the screen shows - not a picture of it: the Indicator
    can't send one. Its other pages and its spinner are the firmware's
    own, and this can't see them. Its backlight it reports, and a dark
    screen is drawn under a shade.
    """
    s = tap.snapshot()
    screen = s.get("screen") or {}
    status = str(screen.get("status") or "")
    now = time.time() if now is None else now
    title = body = badge = footer = ""
    icons, reticle, pill, left_ms = [], False, False, 0

    if not s["connected"]:
        bg, title, body, footer = IND_BG_DARK, "Basil Capture", "offline", "can't reach server..."
    elif not s["online"]:
        bg, title, body, footer = IND_BG_DARK, "Basil Capture", "offline", "waiting for scanner..."
    elif status in ("", "idle"):
        bg, title, reticle, pill = IND_BG, "Ready to Scan", True, True
        icons = [ind_icon("settings", 1), ind_icon("recent", 2)]
    else:
        bg = IND_COLORS.get(status, IND_BG)
        title = str(screen.get("title") or "")
        body = str(screen.get("body") or "")
        badge = str(screen.get("badge") or "")
        try:
            timeout = int(screen.get("timeout_ms") or 0)
            left_ms = int(float(screen.get("ts") or 0) * 1000 + timeout - now * 1000)
            left_ms = min(left_ms, timeout)
        except (TypeError, ValueError):
            timeout = left_ms = 0
        # The firmware hides these when the countdown runs out.
        if left_ms > 0:
            if status == "success" and screen.get("undo_id"):
                icons.append(ind_icon("undo", 1))
            if status in ("success", "found") and screen.get("list_id"):
                icons.append(ind_icon("list", 2))
            if status == "success" and screen.get("repeat_id"):
                icons.append("<span class=ind-icon style='--slot:3'>+1</span>")
            if status == "found" and screen.get("print_id"):
                icons.append(ind_icon("print", 3))

    ink = ind_ink(bg)
    asleep = screen_asleep(s)
    out = [f"<div class=ind style='--bg:{bg};--ink:{ink};"
           f"--badge-ink:{IND_BG if ink == '#FFFFFF' else '#FFFFFF'}' "
           "role=img aria-label='The Indicator screen"
           f"{', asleep' if asleep else ''}'>"
           "<div class=ind-head><span class=ind-brand>Basil"
           "<img src='/logo.png' alt=''></span>"
           f"{''.join(icons)}</div>"]
    if left_ms > 0:
        out.append(f"<div class=ind-bar style='--from:{left_ms / timeout:.4f};"
                   f"animation-duration:{left_ms}ms'></div>")
    if reticle:
        out.append("<div class=ind-reticle><i></i><i></i><i></i><i></i></div>")
    out.append(f"<div class=ind-status><div class=ind-title>{html.escape(title)}</div>")
    if status == "unpaired" and screen.get("qr") and s["connected"] and s["online"]:
        # A stand-in, not a real code: it points at this very page.
        out.append("<div class=ind-qr title='A QR code to this page'><i></i></div>")
    if body:
        out.append(f"<div class=ind-body>{html.escape(body)}</div>")
    if badge:
        out.append(f"<span class=ind-badge>{html.escape(badge)}</span>")
    out.append("</div>")
    if pill:
        out.append(f"<div class=ind-pill><span>{html.escape(s['mode_name'] or 'Consume')}</span>"
                   f"<svg viewBox='0 0 24 24'><path d='{IND_ICONS['caret']}'/></svg></div>")
    elif footer:
        out.append(f"<div class=ind-footer>{html.escape(footer)}</div>")
    if asleep:
        out.append("<div class=ind-dark></div><div class=ind-z>Asleep</div>")
    out.append("</div>")
    return "".join(out)


def capture_card(tap):
    """The scanner panel, wrapped in the element the poll replaces.

    One id now: the MQTT log used to be a page of its own and this panel
    carried a link to it, which the copy on that page had to be rendered
    without. Both logs are tabs on this page, so there is one of everything.
    """
    if tap is None:
        return (f"<div class=card><h2>{hi('status')}Status</h2>"
                f"<div id=scanner>{scanner_inner(tap)}</div></div>")
    return (f"<div class='card scan'><h2>{hi('status')}Status</h2>"
            f"<div id=scanner>{scanner_inner(tap)}</div>"
            f"<div id=indicator title='The Indicator&#39;s main screen, drawn "
            "from the same messages. Its other pages "
            f"aren&#39;t shown.'>{indicator_inner(tap)}</div></div>")


def svclog_inner(service):
    """The service's last lines. Inner HTML only, like log_inner below.

    Only ever reached while its tab is open. It shells out to journalctl,
    which is the whole reason the panel starts closed: the index used to pay
    for this on every single load, to show forty lines nobody had asked for.
    """
    return f"<pre>{html.escape(service_log(service))}</pre>"


def log_inner(tap):
    """The message tail. Inner HTML only, for the same reason as above."""
    # Each message is a stacked block rather than a table row: a status
    # payload is 250 characters of JSON and a phone is 375 px wide, so
    # anything with columns either overflows sideways or squeezes the
    # payload into a ribbon.
    rows = []
    for e in tap.log():
        when = time.strftime("%H:%M:%S", time.localtime(e["t"]))
        flag = " <b title='retained'>R</b>" if e["retained"] else ""
        rows.append(f"<div class=ev><div class=evhead>{when} "
                    f"{html.escape(e['topic'])}{flag}</div>"
                    f"<div class=evbody>{html.escape(e['payload'])}</div></div>")
    if rows:
        return "".join(rows)
    return ("<p class=hint style='margin:0'>Nothing yet. Retained state "
            "arrives the moment the broker answers; everything else appears "
            "as it happens.</p>")


def main_page(cfg, token, message=None, error=None):
    st = state()
    out = []
    if message:
        out.append(f"<div class='card msg'>{html.escape(message)}</div>")
    if error:
        out.append(f"<div class='card err'>{html.escape(error)}</div>")
    if st["error"]:
        out.append(f"<div class='card err'>{html.escape(st['error'])}</div>")
        return page("".join(out))

    drift = ""
    if st["behind"]:
        drift = f" <span class=warn>· {st['behind']} behind origin</span>"
    elif st["ahead"]:
        drift = f" <span class=warn>· {st['ahead']} ahead of origin</span>"
    dirty = " <span class=warn>· uncommitted changes</span>" if st["dirty"] else ""

    out.append(capture_card(Handler.tap))

    hidden = f"<input type=hidden name=token value='{html.escape(token)}'>"
    out.append(pairing_card(cfg, hidden))
    options = "".join(
        f"<option value='{html.escape(b)}'"
        f"{' selected' if b == st['branch'] else ''}>{html.escape(b)}"
        f"{' · local only' if b in st.get('local_only', ()) else ''}</option>"
        for b in st["branches"])

    # Which commit is checked out, and the two things you can do about it,
    # in one card: the details were a box of their own above the controls
    # that change them, which read as status rather than as the thing you
    # were about to act on.
    behind = (f" · {st['behind']} behind" if st["behind"] else
              f" · {st['ahead']} ahead" if st["ahead"] else "")
    out.append(fold("branch", "Branch Control",
                    html.escape(st["branch"] + behind), "<dl>"
               f"<dt>Branch</dt><dd>{html.escape(st['branch'])}{drift}{dirty}</dd>"
               f"<dt>Commit</dt><dd>{html.escape(st['commit'])}</dd>"
               f"<dt>Updated</dt><dd>{html.escape(st['when'])}</dd>"
               f"<dt>Path</dt><dd>{html.escape(st['repo'])}</dd>"
               f"<dt>Checked</dt><dd>{checked_line(st)}</dd></dl>"
               "<div class=row style='margin-top:1rem'>"
               f"<form class=picker method=post action='/act'>{hidden}"
               "<input type=hidden name=action value=checkout>"
               f"<select name=branch>{options}</select>"
               "<button>Switch branch</button></form>"
               f"<form method=post action='/act'>{hidden}"
               "<input type=hidden name=action value=pull>"
               "<button>Update this branch</button></form>"
               "</div>"
               "<p class=hint style='margin:.75rem 0 0'>This page asks GitHub "
               "what is new each time it loads, so reload it to check again. "
               "Update this branch brings those commits down. Neither "
               "switching nor updating takes effect until the service "
               "restarts.</p>"))

    buttons = "".join(f"<form method=post action='/act'>{hidden}"
                      f"<input type=hidden name=action value={action}>"
                      f"<button class=secondary>{label}</button></form>"
                      for action, label in (("restart", "Restart service"),
                                            ("restart_web", "Restart web server")))
    out.append(fold("service", "Service Control", html.escape(cfg["service"]),
                    f"<div class=row>{buttons}</div>"
                    "<p class=hint style='margin:.75rem 0 0'>Restart service "
                    "is what picks up a branch switch or an update. An update to "
                    "this page itself needs the web server, which takes a few "
                    "seconds and comes back on its own.</p>"))

    # Both logs live behind one tab strip, and both start closed - the page
    # renders neither, so a load costs no journalctl and no message render.
    # Opening a tab starts it following along; clicking it again closes it.
    tabs = ["<button class=tab type=button data-tab=service "
            "aria-controls=svclog aria-expanded=false>Service log</button>"]
    panels = ["<div class=panel id=svclog hidden></div>"]
    if Handler.tap is not None:
        tabs.append("<button class=tab type=button data-tab=mqtt "
                    "aria-controls=log aria-expanded=false>MQTT log</button>")
        panels.append("<div class='panel log' id=log hidden></div>")
    held = Handler.tap.capacity if Handler.tap is not None else 0
    note = ("Both start closed, and a closed one costs nothing: the service "
            "log shells out to journalctl and the MQTT log renders the last "
            f"{held} messages held in memory. Open one and it keeps up on "
            "its own. <b>R</b> marks a retained MQTT message - state the "
            "broker was already holding, not something that just happened."
            if Handler.tap is not None else
            "The log starts closed, and a closed one costs nothing: it "
            "shells out to journalctl only while it is open. Open it and it "
            "keeps up on its own.")
    # The note sits inside the card, under the panels, where the other two
    # cards keep theirs - a hint floating below the box read as a caption on
    # the page rather than on the thing it explains.
    out.append(fold("logs", "Logs",
                    "Service, MQTT" if Handler.tap is not None else "Service",
                    f"<div class=tabs>{''.join(tabs)}</div>{''.join(panels)}"
                    f"<p class=hint style='margin:.75rem 0 0'>{note}</p>"))

    # The branch, the commit and the fetch are answers to questions nobody
    # asks twice a second, so they still only change on a reload.
    # Last, folded, as on Basil Server's admin page. One shared token is the
    # only account this page has for now.
    user = session_user(cfg, token)
    if user:
        who, how = html.escape(user["name"]), "Basil Server"
        if user["name"] != user["username"]:
            who += f" <span class=hint>· {html.escape(user['username'])}</span>"
    else:
        who, how = "this Pi's token", "the token in config.yaml"
    out.append(fold("account", "Account",
                    html.escape(user["name"]) if user else "This Pi's token",
                    f"<dl><dt>Signed in as</dt><dd>{who}</dd>"
                    f"<dt>With</dt><dd>{how}</dd></dl>"
                    "<form method=post action='/logout' class=row "
                    "style='margin-top:.75rem'><button class=secondary>"
                    "Sign out</button></form>"))

    return page("".join(out), live=True)


# ----------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    server_version = "BasilCaptureAdmin/1"
    cfg = {}
    # Set once in main(). None when there is no mqtt section in config.yaml,
    # or when paho isn't installed.
    tap = None
    _lock = threading.Lock()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers

    def _authorized(self, supplied):
        """The token itself, or a Basil Server sign-in's session id."""
        if not supplied:
            return False
        if hmac.compare_digest(supplied, self.cfg["token"]):
            return True
        return session_user(self.cfg, supplied) is not None

    def _login(self, message="", code=401, token=False):
        state = paired_state(self.cfg)
        self._send(login_page(message, server=state and state["server"],
                              token=token), code)

    def _cookie_token(self):
        raw = self.headers.get("Cookie")
        if not raw:
            return ""
        try:
            return SimpleCookie(raw)[COOKIE].value
        except KeyError:
            return ""

    def _redirect(self, location="/", cookie=None, flash=None):
        """303 after a POST, so the browser's address bar ends up on a GET.

        Without this the result page IS the POST response, and a refresh asks
        the browser to send it again - which on this page means switching a
        branch or restarting a service for a second time.
        """
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", self._session_cookie(cookie))
        if flash is not None:
            self.send_header("Set-Cookie", self._flash_cookie(flash))
        self.end_headers()

    @staticmethod
    def _session_cookie(token):
        # Lax, not Strict: a link opened from a phone's camera (the Scan to
        # Pair QR code) counts as another site, and a Strict cookie set there
        # isn't sent on the redirect that follows, so the page never sees the
        # session. Lax still keeps the cookie off other sites' POSTs, and every
        # POST also carries the token in its body.
        return (f"{COOKIE}={token}; HttpOnly; SameSite=Lax; "
                f"Path=/; Max-Age=86400")

    @staticmethod
    def _flash_cookie(payload):
        """The outcome to show after the redirect, or "" to clear it."""
        if not payload:
            return f"{FLASH}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
        value = quote(json.dumps(payload)[:FLASH_MAX])
        return (f"{FLASH}={value}; HttpOnly; SameSite=Strict; "
                f"Path=/; Max-Age=60")

    def _read_flash(self):
        """(message, error) left by the POST that redirected here."""
        raw = self.headers.get("Cookie")
        if not raw:
            return None, None
        try:
            data = json.loads(unquote(SimpleCookie(raw)[FLASH].value))
        except (KeyError, ValueError):
            return None, None
        if not isinstance(data, dict):
            return None, None
        return data.get("m"), data.get("e")

    def _send(self, body, code=200, cookie=None, clear_flash=False):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", self._session_cookie(cookie))
        if clear_flash:
            # Shown once: a refresh should not keep reporting a switch that
            # happened a minute ago.
            self.send_header("Set-Cookie", self._flash_cookie(None))
        self.end_headers()
        self.wfile.write(body)

    def _send_logo(self):
        path = logo_path()
        try:
            with open(path, "rb") as f:
                body = f.read()
        except (OSError, TypeError):
            self._send(page("<div class='card err'>No logo in this "
                            "checkout</div>"), 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        # It changes about never, and this saves 300 KB on every page view.
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def _send_state(self):
        """The fragments the poll swaps in, as JSON.

        The page says which it has; everything is on offer, but the index
        would otherwise be handed 200 rendered messages twice a second to
        throw away.
        """
        tap = self.tap
        query = parse_qs(self.path.partition("?")[2])
        wanted = set(query.get("ids", ["scanner"])[0].split(","))
        builders = {
            "scanner": lambda: scanner_inner(tap) if tap else None,
            "indicator": lambda: indicator_inner(tap) if tap else None,
            "log": lambda: log_inner(tap) if tap else None,
            # Not gated on the tap: journalctl is exactly what you want to
            # read when MQTT is the thing that is broken.
            "svclog": lambda: svclog_inner(self.cfg["service"]),
        }
        body = json.dumps({
            name: build() for name, build in builders.items()
            if name in wanted
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _form(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > 64 * 1024:
            return {}
        return parse_qs(self.rfile.read(length).decode("utf-8", "replace"))

    # -- routes

    def do_GET(self):
        if self.path.split("?")[0] == "/logo.png":
            # No token needed: it is the same logo that is painted on the
            # front of the hardware, and the page it decorates includes the
            # login screen.
            self._send_logo()
            return
        path = self.path.split("?")[0]
        if path not in ("/", "/mqtt", "/state"):
            self._send(page("<div class=card>Not found</div>"), 404)
            return
        query = parse_qs(self.path.partition("?")[2])
        given = query.get("token", [""])[0]
        if path == "/" and given:
            # The token itself in the address signs in, then leaves it
            if hmac.compare_digest(given, self.cfg["token"]):
                self._redirect("/", cookie=given)
            else:
                self._login("Wrong token.")
            return
        setup = query.get("setup", [""])[0]
        if path == "/" and setup:
            # The Scan to Pair QR code's link: good only while this Pi is
            # unpaired. It signs in with the real token, then drops itself
            # from the address bar.
            current = (pairing.setup_token(self.cfg["state_file"])
                       if pairing else "")
            if current and hmac.compare_digest(setup, current):
                self._redirect("/", cookie=self.cfg["token"])
                return
            self._login("That sign-in link no longer works: this Pi has "
                        "paired, or restarted since.")
            return
        if not self._authorized(self._cookie_token()):
            self._login()
            return
        if path == "/state":
            self._send_state()
            return
        if path == "/mqtt":
            # It was a page of its own once. Keep the address working: an
            # old bookmark lands on the index with that tab already open.
            self.send_response(302)
            self.send_header("Location", "/?tab=mqtt")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/?restarting=1":
            # Served by the process that is seconds from exiting; by the time
            # this page reloads, its replacement is answering. The flash goes
            # now, so the page that comes back isn't still announcing it.
            self._send(restarting_page(), clear_flash=True)
            return
        # Under the same lock as the actions: one git operation at a time,
        # so a load during a pull waits for it rather than racing it.
        with self._lock:
            auto_fetch()
        message, error = self._read_flash()
        self._send(main_page(self.cfg, self._cookie_token(),
                             message=message, error=error),
                   clear_flash=bool(message or error))

    def do_POST(self):
        path = self.path.split("?")[0]
        form = self._form()
        token = form.get("token", [""])[0]

        if path == "/login":
            state = paired_state(self.cfg)
            username = form.get("username", [""])[0].strip()
            if state is not None and username:
                try:
                    user = pairing.check_login(
                        state, username, form.get("password", [""])[0])
                except pairing.LoginRefused as e:
                    self._login(str(e))
                    return
                except pairing.PairError as e:
                    # The page has to work when the server doesn't: that is
                    # when it's needed most. The token is the way in then.
                    self._login(f"{e} Use this Pi's token instead.", code=503,
                                token=True)
                    return
                self._redirect("/", cookie=start_session(user))
                return
            if not token or not hmac.compare_digest(token, self.cfg["token"]):
                self._login("Wrong token.", token=True)
                return
            self._redirect("/", cookie=token)
            return

        if path == "/logout":
            # Needs no token: forgetting the cookie can't hurt anyone
            end_session(self._cookie_token())
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", f"{COOKIE}=; HttpOnly; "
                             "SameSite=Lax; Path=/; Max-Age=0")
            self.end_headers()
            return

        if path != "/act":
            self._send(page("<div class=card>Not found</div>"), 404)
            return

        # Both must check out: the cookie proves the session, the body token
        # proves this request came from our own page.
        if not (self._authorized(self._cookie_token())
                and self._authorized(token)):
            self._login("Session expired.")
            return

        name = form.get("action", [""])[0]
        action = ACTIONS.get(name)
        if action is None:
            self._redirect("/", flash={"e": "Unknown action"})
            return

        # One git operation at a time; two overlapping checkouts would be a
        # fine way to leave the Pi somewhere nobody chose.
        with self._lock:
            try:
                message, error = action(self.cfg, form), None
            except CommandError as e:
                message, error = None, str(e)
        # The restart answers from a process that is seconds from exiting,
        # so it lands on a page that waits rather than on one that will be
        # refused mid-restart.
        restarting = name in ("restart_web", "pair", "unpair") and not error
        target = "/?restarting=1" if restarting else "/"
        self._redirect(target, flash={"m": message, "e": error})


def load_config(path):
    with open(path) as f:
        whole = yaml.safe_load(f) or {}
    cfg = whole.get("web_admin") or {}
    token = str(cfg.get("token") or "")
    if len(token) < 8:
        sys.exit("web_admin.token must be set in config.yaml, 8+ characters. "
                 "Refusing to start without one - this page can change the "
                 "code the Pi runs.")
    # The scanner's own broker settings, reused as-is: one place to change
    # the password, and no chance of this page watching a different broker
    # from the one the Pi talks to. Paired, those come from Basil Server.
    # `web_admin.mqtt: false` opts out.
    state_file = os.path.join(os.path.dirname(os.path.abspath(path)),
                              "state", "device.json")
    if pairing is not None:
        whole = pairing.effective_config(whole, pairing.load_state(state_file))
    mqtt_cfg = whole.get("mqtt") or {}
    if not mqtt_cfg.get("host") or cfg.get("mqtt") is False:
        mqtt_cfg = None
    return {
        "token": token,
        "host": cfg.get("host", "0.0.0.0"),
        "port": int(cfg.get("port", 8088)),
        "service": cfg.get("service", DEFAULT_SERVICE),
        "mqtt": mqtt_cfg,
        "state_file": state_file,
    }


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Basil Capture web admin")
    ap.add_argument("-c", "--config", default=os.path.join(PI_DIR, "config.yaml"))
    args = ap.parse_args()

    Handler.cfg = load_config(args.config)
    if Handler.cfg["mqtt"] and MqttTap is not None:
        Handler.tap = MqttTap(Handler.cfg["mqtt"])
        Handler.tap.start()
    elif Handler.cfg["mqtt"]:
        print("paho-mqtt isn't installed, so the scanner panel is off",
              file=sys.stderr)
    server = ThreadingHTTPServer((Handler.cfg["host"], Handler.cfg["port"]),
                                 Handler)
    print(f"Basil Capture admin on http://{Handler.cfg['host']}:"
          f"{Handler.cfg['port']}  (repo: {REPO})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
        if Handler.tap is not None:
            Handler.tap.stop()


if __name__ == "__main__":
    main()
