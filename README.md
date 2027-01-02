<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/header-dark.svg">
    <img src="docs/header.svg" alt="Basil Capture" height="64">
  </picture>
</h1>

### *Scan the barcode before you toss it, and a screen by the bin shows what happened.*

Part of [Basil](https://github.com/sabourinj/Basil): [Android](https://github.com/sabourinj/basil-android) · [Web](https://github.com/sabourinj/basil-web) · [Server](https://github.com/sabourinj/basil-server) · **Capture** · [Bulk](https://github.com/sabourinj/basil-bulk)

**Anyone in the house keeps the count right, with nothing to learn**: no app, no
sign-in, no menus. The only rule is *scan the barcode before you toss it*. The
scanner sits by the bin, the item comes off the inventory, and the screen says so.

Quick-capture barcode consumption for [Grocy](https://grocy.info/). Scan an item
on a Raspberry Pi with a USB barcode scanner, automatically **consume** it from
Grocy stock, and show the result on a
[SenseCAP Indicator D1](https://www.seeedstudio.com/SenseCAP-Indicator-D1-p-5643.html)
screen — over MQTT, with no physical connection between the Pi and the display.

Basil Capture is a standalone device/service for keeping inventory accurate as
things are consumed or discarded. It works alongside the rest of Basil but runs
entirely on its own: its only dependencies are an MQTT broker and
[Basil Server](https://github.com/sabourinj/basil-server) or Grocy.

## How it works

```
[USB barcode scanner]
        | HID keyboard
        v
[Raspberry Pi Zero 2 W] --- reads scan (evdev)
        |                    consumes item (Grocy REST API)
        | publishes status
        v
[MQTT broker (e.g. HA Mosquitto)]
        | status topic (retained)
        v
[SenseCAP Indicator D1] --- subscribes, shows status on 4" LVGL screen
```

The Pi and the Indicator are fully decoupled: the Pi only *publishes* status,
the Indicator only *subscribes*. Neither needs the other's address. If the Pi
goes offline, an MQTT Last-Will flips the Indicator to an "offline" screen.

Status colors: **green** consumed · **red** error · **blue** looking up ·
**grey** idle.

## Repo layout

```
pi/                     Raspberry Pi capture service (Python)
  basil_capture/
    barcode_reader.py   reads the USB HID scanner via evdev
    ssi_scanner.py      Zebra SSI-over-USB-CDC reader + host beeps
    grocy_client.py     Grocy REST client (verified vs Grocy 4.6.0)
    display.py          publishes status to MQTT
    mqtt_tap.py         read-only MQTT listener for the web admin
  main.py               entrypoint / main loop
  config.example.yaml   copy to config.yaml and fill in
  requirements.txt
  setup.sh              installs deps, venv, input-group membership
  basil-capture.service systemd unit
  web_admin.py          optional web GUI: branch + service control, logs
  basil-capture-web.service  its systemd unit
hmi/                    the display's firmware (SenseCAP Indicator D1)
  basil-hmi.yaml        everything the display does: MQTT, state, every screen
  hardware-indicator.yaml   its board and its sizes
  mode-control-indicator.yaml    the scan-mode pill on the idle screen
  mode-indicator.yaml            paints it, and the page the pill opens
  basil-capture-indicator.yaml   dashboard stub (includes basil-hmi.yaml)
  secrets.example.yaml  wifi + mqtt secrets template
  basil_logo.png        the sprig in every banner
tools/
  test_publish.py       fake status publisher to test the screen alone
  test_beep.py          plays SSI beep tones on the scanner
```

## MQTT topics

| Topic | Payload | Notes |
|-------|---------|-------|
| `basil/capture/status` | `{"status","title","body","badge","timeout_ms","undo_id","list_id","repeat_id","print_id","product","ts"}` (`repeat_id` is always `""`: see below) | retained |
| `basil/capture/availability` | `online` / `offline` | Pi LWT, retained |
| `basil/capture/indicator/availability` | `online` / `offline` | Indicator LWT |
| `basil/capture/history` | `{"items":[{"id","name"},...]}` | retained; rows of the Recent page |
| `basil/capture/queue_depth` | integer | retained; scans waiting for Grocy |
| `basil/capture/repeat` | repeat token | the old +1 button; still handled for one release, never offered any more |
| `basil/capture/print_label` | Grocy product id | print this product's label (Stock results only) |
| `basil/capture/settings/scan_mode` | `consume` / `opened` / `discard` / `inventory` | retained; what the next scan does (`inventory` is the Stock mode) |
| `basil/capture/ready` | `ready` | Pi, NOT retained: scanner is open. Sent at startup and whenever a display connects; ends the Indicator's Starting Up screen |

`status` is one of `idle`, `scanning`, `success`, `error`, `queued`, `found`.

These are the topics of a Pi run from `config.yaml`, and of the first Capture
paired with Basil Server. Every Capture paired after it gets a prefix of its
own, such as `basil/fridge`, in place of `basil/capture`, so several Captures
share a broker without clashing. Its Indicator gets the same prefix (see step 3).

### Tests

The Pi logic has unit tests — no broker, no Grocy, no screen. From `pi/`, with
[uv](https://docs.astral.sh/uv/):

```bash
uv run --no-project --with "paho-mqtt>=1.6,<2.0" --with PyYAML --with requests --with pyserial python -m unittest discover -s tests
```

(Not `--with-requirements`: `evdev` in `requirements.txt` only builds on Linux.)

They cover the parts with real logic in them: the offline queue's ordering and
crash recovery, the scan-mode wording, undo across several transactions,
and the Recent list.

### Recent

Undo used to last only as long as the result screen. **Settings → Recent** now
lists the last five transactions, newest first, each with its own Undo — so the
"wait, that was wrong" that arrives ten seconds late still has somewhere to go.

The rows come from a retained MQTT message, so a display that boots later still
gets them, and the Pi only accepts an id it published itself: a tap on a row it
has already forgotten does nothing. A row whose undo fails stays in the list to
be tried again.

### Home Assistant

With `mqtt.discovery: true` (the default) the Pi announces four entities over
MQTT discovery, retained and grouped as one device: last item, status, queued
scans, and scan mode. They only read topics the Pi already publishes, so this
adds no traffic beyond the four retained config messages. Set it to `false` if
you'd rather define the entities yourself.

### Scan modes

The bottom of the idle screen sets what a scan does, and the Pi reads it fresh
for every scan:

| Mode | What a scan does | Screen |
|------|------------------|--------|
| Consume | takes one off the shelf (`spoiled: false`) | plain header |
| Opened | marks stock opened in Grocy, consuming nothing | lavender |
| Discard | consumes it flagged spoiled: thrown out, not used | red |

The **Screen** column above is the result screen's colour, not the chip's. The
chips take theirs straight from the phone app's `ModeButton`: the mode in force
is filled in the app's `SuccessGreen` (`#A5D6A7`) with its `DeepPurple`
(`#5D3A50`) label, and every other mode is a light-grey word. Every mode gets
the same chip — the app doesn't colour them individually, so neither does the
scanner. A tint per mode read as deliberate but matched nothing on the phone
sitting next to it.

The whole palette now comes from the app's theme, not just the chips:
`DeepPurple #5D3A50` for the body, `DarkerHeaderPurple #422939` for the banner
and the offline screens, `SuccessGreen #A5D6A7`, `ErrorRed #EF9A9A`,
`Color.LightGray #D3D3D3` for secondary text.

**The ink flips with the background**, and it has to. The app only ever tints a
*word* with its green and red, always pairing them with `DeepPurple` content —
it never changes the screen colour at all. This display floods the whole body
instead, because you read it from across a kitchen, so the same pairing matters
more here rather than less: white on `#A5D6A7` is 1.64:1 and effectively
invisible. `ink_for()` in `refresh_screen` picks white or `DeepPurple` from the
background's luma, and `set_ink()` repaints the title, body, countdown bar and
stock pill together. The pill inverts rather than follows — it's a shape, so on
a pale screen it becomes the dark one with a white numeral.

Deriving the ink rather than listing it per status means a colour added later
can't forget to bring its ink. Worst contrast on any screen is 4.46:1 (the
error screen, at a type size WCAG counts as large); the rest are 4.5:1 to
13:1.

Two colours have no app counterpart, because the phone has no offline queue and
never colours a screen while it looks something up. `color_queued` and
`color_scanning` are the display's own — toned to sit with the app's two rather
than against them, since the app's green and red are Material 200s.

**Stock** sits apart from those three because it books
nothing at all: a scan looks the product up and shows what it is and how many
are in stock, and offers two buttons — add to the shopping list, or print its
label. Printing goes through Grocy's own label printer, so Grocy needs
`FEATURE_FLAG_LABELPRINTER` and a `LABEL_PRINTER_WEBHOOK`; without them the
display says *No label printer* rather than failing quietly.

**An empty shelf offers the shopping list.** A consume or open the server
refuses because none is in stock shows the product, *Out of stock* (or
*Nothing to open* when all of it is open already), with the cart button
rather than a bare error: an empty shelf is the usual reason to put something
on the list. It is the same screen as a lookup, so the display firmware needs
no change for it.

**The idle screen shows one wide pill** with the mode now in force, and tapping
it opens a page of the four. All four in a bar would mean 100 px targets under
the reticle with 16 px type. One extra tap to change mode is the right way
round: scanning has to be no-touch, changing mode happens once when you walk up
to the shelf.

The mode is retained on MQTT, so the display and the Pi always agree.

**Opened and Discard are one-shot.** The scan that uses one spends it: as soon
as the item is booked, the Pi puts the mode back to Consume and says so on
MQTT, so the screen follows even if it was asleep for the scan. They are
chosen for a particular item, and leaving one in force is how the shelf ends up
with the next scan marked thrown out by someone who never knew the mode was
set.

Two deliberate exceptions. A Grocy **error** leaves the mode alone, so the
retry happens in the mode you meant rather than silently as a Consume. And
**Stock** is never spent, because it books nothing at all — you can walk
the shelf looking things up without going back to the page between each one. A
scan that only reached the Pi's offline **queue** does spend the mode: the item
left the shelf whether or not Grocy heard, and the queue already carries the
mode it was scanned in.

The mode also resets to Consume when the screen times out and goes dark, which
covers setting one and then walking away without scanning. It is deliberately
*not* kept in the displays' flash either, so a power cycle lands back on plain
Consume.

`queued` means Grocy couldn't be reached, so the scan was written to the
Pi's on-disk queue and will be replayed when Grocy answers again. A scan
Grocy *does* answer and refuse is an `error`, not queued — retrying it
would never change the answer. See `behavior.offline_queue_*` in
`config.example.yaml`.

`badge` is the stock pill under the product name — what's left after a consume
(`"3 remaining"`), or `"Last available"` when that was the last one. The pill
sizes to its content, so both fit the same widget. It is `""` elsewhere, which
hides it — including when the Grocy stock lookup fails, so a count is never
invented.

`timeout_ms` is how long the Pi will leave that screen up, taken straight from
`result_display_sec`. The Indicator drains a countdown bar over exactly that
span, so the duration lives in the Pi's config alone and changing it needs no
reflash. It is `0` on screens that don't time out, which hides the bar.

The result screen is interruptible: scanning during the countdown cuts it short
and processes the new item immediately, rather than queueing behind it.

## Prerequisites

- Raspberry Pi (Zero 2 W or better) with Raspberry Pi OS
- USB barcode scanner in HID-keyboard mode (the default for most), or a
  Zebra/Symbol scanner in SSI over USB CDC mode for error beeps (see step 4)
- [Basil Server](https://github.com/sabourinj/basil-server) 0.2.0 or later to
  pair with, or a running Grocy instance and an API key (Grocy -> Settings ->
  Manage API keys)
- An MQTT broker. These instructions assume the Home Assistant **Mosquitto
  broker** add-on, which authenticates against Home Assistant user accounts.
- To pair by scanning, a scanner that reads QR codes (a 2D imager such as the
  Zebra DS9308). With a 1D-only scanner, type the pairing code on the web admin
  page instead.
- A SenseCAP Indicator D1

## Setup

### 1. Broker / credentials (Home Assistant Mosquitto add-on)

The Mosquitto add-on delegates auth to Home Assistant users (its `logins:` list
is empty by default). Create a dedicated local HA user for this project:

- Settings -> People -> Users -> Add user
- Name e.g. `basil-capture`, enable **Local access only**, set a strong password.

Use the broker's **LAN IP** (e.g. `192.168.1.x`), not a public hostname — MQTT
traffic should stay on the local network, on port `1883`. With Basil Server,
enter them once on its admin page, under **MQTT broker**: paired Pis get them
from there. The Indicator needs them in its own `secrets.yaml` either way
(step 3), and a Pi run from `config.yaml` in its `mqtt` section.

### 2. Raspberry Pi

```bash
git clone https://github.com/<you>/basil-capture.git
cd basil-capture/pi
./setup.sh                 # installs deps, venv, adds you to 'input' group
nano config.yaml           # scanner path and web admin token; see below
```

**With Basil Server**, `config.yaml` needs only the `scanner` section and the
`web_admin` token: delete the `grocy` and `mqtt` sections. Start the service
(below) and it waits to be paired: the Indicator says **Scan to Pair** and shows
a QR code to this Pi's web admin page, for a phone. On Basil Server's admin page open **Capture
devices**, press **Add a Capture**, and scan the QR code it shows with this Pi's
scanner, or type the server's address and the code into the web admin page's
**Basil Server** card (where you can also name it; a scanned code names it
after the Pi's hostname). The Pi gets its own API key, its settings and the MQTT
broker, keeps them in `state/device.json` (so it starts even while the server
is down), and checks in every minute. Its settings (which user it acts as, the
amount per scan, the shopping list, timings, beeps) are changed on the server's
Capture devices card and reach the Pi within a minute; removing it there
unpairs it. A paired Pi ignores pairing codes scanned later: re-pair it from
the web admin page.

**With Grocy**, or without pairing, fill in the `grocy` and `mqtt` sections as
`config.example.yaml` shows. Such a Pi can still be paired later by scanning a
code; once paired, the server's settings are used instead of those two sections,
except `mqtt.client_id`: Home Assistant names the Pi's device after it, so a Pi
that sets one keeps its entities when it pairs.

Find the scanner's stable device path:

```bash
ls -l /dev/input/by-id/
# use the entry ending in -event-kbd
```

Log out and back in (so `input` group membership applies), then test:

```bash
./venv/bin/python main.py
```

Scan something — you should see it consume in Basil (or Grocy) and update the
Indicator.

Install as a service so it runs on boot:

```bash
sudo cp basil-capture.service /etc/systemd/system/
# edit the User= / paths in the unit if you're not using the 'pi' user
sudo systemctl daemon-reload
sudo systemctl enable --now basil-capture
journalctl -u basil-capture -f     # watch logs
```

#### Optional: the web admin

Switching branches on the Pi to try a build means SSH, which is tedious from a
phone. `pi/web_admin.py` is a small page in three parts, in the same app palette as
the displays — so the thing on the shelf and the thing on your phone look like
one product. **Branch Control** holds
the branch, commit and path alongside the two things that change them —
switch and update — because the details read as status rather than as the
thing you were about to act on when they sat in a box of their own.
**Service Control** is the two restarts. Below those sit the logs.

The page also watches the scanner over MQTT, so it can say what the Pi is
actually doing and not only what it is running: the current scan mode, the
screen now showing and the last item. Above them, one colored line sums up
its health: **red** when scans aren't being captured (the capture service is
offline, the broker can't be reached, or the Pi isn't paired), **amber** when
it's capturing but something is off (Basil Server can't be reached, scans are
queued, or the Indicator is offline), and **green** otherwise, with the
reasons listed under it. The capture service is judged as the broker sees it,
through the birth and Last Will messages rather than through systemd, since
this page deliberately doesn't reach into the service it can restart. A Pi
that lost power still reads as up until the broker gives up on its keepalive.

**The two logs are tabs, and both start closed.** Opening one starts it
following along; clicking it again closes it, and at most one is ever on
screen. Closed costs nothing, which is the point: the service log shells out
to `journalctl` and the MQTT log renders a couple of hundred messages, and
the index used to pay for the first of those on every single load to show
forty lines nobody had asked for. The MQTT tab is the running tail of every
message on the `basil/capture/` topics, newest first, with retained ones
marked — usually enough to see why a display is showing the wrong thing
without attaching a broker client of your own.

The scanner panel and whichever log is open update themselves a couple of
times a second without reloading: a few lines of inline JavaScript poll
`/state`, which answers out of memory and is told which fragments the page
wants right now, so a closed tab is never rendered. The git panel is not
live — the branch and the commit are answers to questions nobody asks twice
a second. `/mqtt` was a page of its own once and still works; it redirects to
the index with that tab open. With JavaScript off the page still renders and
the controls still work, but the logs stay closed.

It reuses the `mqtt:` section the scanner already uses, under its own client
id (`-web`), and only ever subscribes: it publishes nothing, announces
nothing and sets no Last Will, so it can never be mistaken for the scanner.
The log is in memory, so restarting the web server clears it. Set
`web_admin.mqtt: false` to leave the broker alone entirely; with no `mqtt:`
section the panel just says so. Nothing else here needs anything beyond the
Python standard library.

It asks GitHub what is new every time the page loads — throttled to once
every 30 seconds, so the reloads that follow an action are free — and says
when it last managed it. Reloading is how you check again; being unable to
reach GitHub costs you a line on the page, not the page.

Every action answers with a redirect, so the browser never sits on a POST and
a refresh can't repeat a branch switch or a restart.

Add a `web_admin:` section to `config.yaml` with a long random `token`, then:

```bash
sudo cp basil-capture-web.service /etc/systemd/system/
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now basil-capture-web
```

It listens on port 8088. For the **Restart service** button (which restarts
the scanner) to work, the user running it needs one narrowly scoped sudo
rule — check the path first with
`which systemctl`, then `sudo visudo -f /etc/sudoers.d/basil-capture`:

```
pi ALL=(root) NOPASSWD: /usr/bin/systemctl restart basil-capture
```

Without that rule everything else still works; the button just reports that it
needs a password. It is a separate unit from `basil-capture.service` on
purpose: a crash here can't stop scans, and restarting the scanner from the
page doesn't restart the thing serving the page.

**Restart web server** is how the web admin updates itself, since a pull only
changes the file on disk and the running process keeps the old code. It needs
no sudo rule: the unit is `Restart=on-failure`, so the page answers the
request, waits two seconds and exits non-zero, and systemd starts it again
after `RestartSec`. The browser lands on a page that reloads itself once the
replacement is up. Run by hand rather than under systemd, the button refuses
instead — nothing would bring it back.

**This page changes the code the Pi runs.** It refuses to start without a
token, only accepts branch names git itself just reported, never builds a
shell command from anything you type, and blocks an update when tracked files
have uncommitted changes. It is still one shared password on your LAN — don't
forward the port.

### 3. The display (ESPHome)

The display is a SenseCAP Indicator D1. Its config is `hmi/basil-hmi.yaml`,
which holds everything it does — the MQTT topics and their handlers, the state,
`refresh_screen` and every screen's layout — and includes the board from
`hardware-indicator.yaml`:

```bash
esphome run hmi/basil-hmi.yaml
```

In the ESPHome **dashboard**, open `hmi/basil-capture-indicator.yaml`, a stub
that includes the real config under the name the dashboard knows the display
by. Nothing else belongs in it.

Before the first build, merge `hmi/secrets.example.yaml` into your ESPHome
`secrets.yaml` with real Wi-Fi and MQTT values (the same broker and credentials
as the Pi).

Every topic the display uses hangs off one substitution, `topic_prefix`
(default `basil/capture`). For a second Capture, set its Pi's prefix (Basil
Server's admin page, Capture devices, **Display**) and a name of its own in
`basil-capture-indicator.yaml`, as the comment there shows.

**First flash over USB-C** (the port on the *bottom* of the unit), then OTA.

(The 8" reTerminal D1001 used to be a second Capture display. It is
[basil-bulk](https://github.com/sabourinj/basil-bulk)'s panel now.)

#### What goes where

`basil-hmi.yaml` is where you change what the display *does* — a new screen, a
different topic, a button that behaves differently.

`hardware-indicator.yaml` holds only facts about the board: the chip, PSRAM,
pins, buses, the display driver, backlight, touch, the fonts at the panel's
sizes — and its **size profile**, which is every width, height, offset, radius
and font slot the layout reads as a `${substitution}`, each tuned by eye on the
real unit and named for what it is (`banner_h`, `hist_label_w`, `font_title`).

`mode-control-indicator.yaml` and `mode-indicator.yaml` are the scan-mode
picker. The first is the pill's markup, pulled into `main_page` as a single
widget; the second is a package holding the script that paints it and the page
the pill opens. Its id is `mode_area` — the thing `refresh_screen` shows on
idle and hides on everything else. Everything else about scan mode is in
`basil-hmi.yaml`: the global, the topic, the handler that follows the broker,
and the reset to Consume when the screen sleeps.

The widget ids are the contract between the files: `basil-hmi.yaml`'s scripts
show, hide and write to widgets by name, so a renamed id breaks the build.

`owns_result_sec` says which display's stored result time wins when the Pi
restarts. With one display it stays `"true"`; a second display on the same Pi
sets it to `"false"` and follows the retained `settings/result_sec` value.

### 4. Optional: error beeps on the scanner (Zebra/Symbol SSI mode)

In its default HID Keyboard mode the scanner only talks *to* the Pi, so the
Pi can't make it beep. Zebra/Symbol scanners (e.g. the DS9308) can be
switched to **SSI over USB CDC**, a two-way serial mode, which lets the Pi
play a distinct tone for each outcome right at the scanner:

| Outcome | Default tone |
|---------|--------------|
| Service started | low→high |
| Consumed | *(silent: the scanner's own decode beep is enough)* |
| Grocy refused it (unknown barcode, out of stock) | 3 short high |
| Grocy unreachable / timed out | fast warble |
| Not a product code (URL QR etc.) | 3 short high |
| Undo succeeded / failed | high→low / 3 short high |
| Added to shopping list / failed | low→high / 3 short high |

1. Scan the **"SSI over USB CDC"** barcode in your scanner's Product
   Reference Guide (USB Interface → USB Device Type). The scanner
   re-enumerates as a serial port.
2. Find it: `ls -l /dev/serial/by-id/` (the Zebra/Symbol entry).
3. In `config.yaml` set `scanner.mode: ssi` and point `device_path` at that
   entry. Tones are tunable under `scanner.beeps`.
4. Try the tones (with the service stopped, since it holds the port):
   ```bash
   ./venv/bin/python ../tools/test_beep.py /dev/serial/by-id/usb-Zebra...
   ```
   Each line should report `ACK`. If none do, the scanner isn't in SSI mode.

Your user needs to be in the `dialout` group (`setup.sh` does this). If
`ModemManager` is installed (it isn't on Raspberry Pi OS Lite), it may probe
the port at boot. Either remove it or blacklist the scanner for it.

To go back, scan the "USB Keyboard (HID)" barcode and set `mode: hid`.

## Testing the screen without a scanner

Verify the display reacts before wiring up the scanner or Grocy:

```bash
pip install paho-mqtt
python tools/test_publish.py --host 192.168.1.x --user basil-capture --password '...'
# cycles idle -> scanning -> success -> error every 2s

# or one shot:
python tools/test_publish.py --host ... --user ... --password ... --once success
```

## Troubleshooting

**Indicator screen is black / no backlight.** Almost always PSRAM config. The
`psram: octal` block and the four `sdkconfig_options` in the YAML are required.
If it's still dark, some board revisions gate the backlight through the PCA9554
I/O expander rather than GPIO45 directly — see the comment near `output:` in the
YAML.

**Scans do nothing / appear in the console.** The service must be able to
`grab()` the input device — confirm you're in the `input` group (`groups`) and
that `device_path` points at the `-event-kbd` entry.

**Grocy returns "Unknown barcode".** The barcode isn't linked to a product yet.
Add it in Grocy (product -> barcodes) first.

**Nothing on the Indicator but Pi logs look fine.** Check both are connected to
the same broker/creds, and that the broker is running. Use an MQTT client (e.g.
MQTT Explorer) to watch `basil/capture/status`.

## Notes

- Grocy REST calls are verified against the **Grocy 4.6.0** OpenAPI spec:
  `POST /stock/products/by-barcode/{barcode}/consume` with body
  `{"amount","transaction_type":"consume","spoiled"}`; a 200 returns a JSON
  array of booking objects.
- The `spoil_on_consume` config option maps to Grocy's `spoiled` flag.

## License

MIT. See [LICENSE](LICENSE).
