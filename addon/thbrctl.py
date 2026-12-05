#!/usr/bin/env python3
"""THBR container supervisor: runs the backbone pump, keeps the stick flashed.

Commands (the container's ENTRYPOINT):

  run       default.  Start the TAP pump, relay the stick's UDP log to stdout,
            apply the flash policy once, then supervise the pump forever.
  flash     (re)flash the bundled firmware.  Inside a running container this
            hands the job to the supervisor (which stops the pump first);
            stand-alone it flashes directly.  --force skips the version check.
  version   print bundled and installed firmware versions.
  status    health check: exit 0 when the stick answers through the backbone.

As a Home Assistant add-on the settings come from /data/options.json instead
(the Supervisor writes it); the option names are the environment names without
the THBR_ prefix, lowercased — device, flash, tap, host_addr, stick_addr.

Environment:
  THBR_DEVICE        stick port, use the stable /dev/serial/by-id/... path  (required)
  THBR_TAP           tap interface name                              (tap0)
  THBR_HOST_ADDR     host IPv4/CIDR on the tap                       (192.168.45.1/24)
  THBR_STICK_ADDR    stick IPv4 on the tap                           (192.168.45.2)
  THBR_INFO_PORT     firmware info API port                          (8082)
  THBR_LOG_PORT      UDP port the firmware logs to                   (5514)
  THBR_MTU           backbone MTU                                    (1500)
  THBR_FLASH         auto | upgrade | never                          (auto)
                     auto:    flash a stick that answers nothing at all, and,
                              under the Supervisor, once a C6 whose THBR is
                              older than 0.1.62
                     upgrade: also replace any other / older firmware
                     never:   never touch the flash
  THBR_PROBE_TIMEOUT seconds to wait for the stick after the pump starts (30)
  THBR_MATTER_ADDR   Matter server the stick's BLE proxy dials, host:port,
                     empty to switch the forwarder off        (127.0.0.1:5580)
  THBR_MATTER_PORT   port the forwarder offers on the tap                (5580)
  THBR_STICK_LOG     how much of the stick's own log to repeat  (quiet|all|off)
                     quiet: drop the border router's routine web/diagnostics
                     chatter, which is most of it, and keep everything else
  THBR_WEB_ALLOW     who may reach the web interface: 'ingress' (Home
                     Assistant only), 'any', or a comma-separated list of
                     addresses/CIDRs.  Defaults to 'ingress' under the
                     Supervisor and 'any' without one.  Under the Supervisor
                     a list comes on top of ingress; elsewhere it is all
                     there is, and may name 'ingress' itself.

Flash policy rationale: there is no OTA on the stick and every flash costs the
mesh about a minute of border routing, so a running stick is not reflashed
without being asked (THBR_FLASH=upgrade or `thbrctl flash`).  A stick that
answers nothing is either new, carries an RCP image, or is broken — the case
where flashing is the obvious next step.  The one exception is THBR older
than 0.1.62 on a C6 under the Supervisor: 0.1.62 is the first firmware with
the REST API names that Home Assistant 2026.5 and newer writes datasets
with, and on 0.1.61 a channel change from such a Home Assistant leaves a
pending dataset behind that never takes effect (see repair_stuck_pending).
Such a stick is upgraded once; an attempt that failed is not repeated
unasked.  Left out are the C5, whose build of 0.1.62 has not run on
hardware, and plain Docker, where nothing tells which Home Assistant runs.
"""
import base64
import errno
import hashlib
import http.client
import ipaddress
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


HERE = os.path.dirname(os.path.abspath(__file__))
PUMP = os.path.join(HERE, "tap_pump.py")
sys.path.insert(0, HERE)
import webui  # noqa: E402  (needs HERE on the path first)
FW_DIR = os.environ.get("THBR_FIRMWARE_DIR", os.path.join(HERE, "firmware"))
RUN_DIR = "/run/thbr"
LOG_MIRROR = "/run/thbr/thbr.log"          # what the web page shows
REQ_FILE = os.path.join(RUN_DIR, "flash.request")
BACKUP_REQ = os.path.join(RUN_DIR, "backup.request")
BACKUP_RES = os.path.join(RUN_DIR, "backup.result")
RESTORE_REQ = os.path.join(RUN_DIR, "restore.request")
RESTORE_RES = os.path.join(RUN_DIR, "restore.result")
BACKUP_DIR = "/data/backups"
# What network the stick was on the last time we looked.  See check_identity().
IDENTITY_FILE = "/data/network-identity.json"
# How the automatic upgrade of the stick went, if there was one.  See auto_upgrade().
AUTO_UPGRADE_FILE = "/data/auto-upgrade.json"
RES_FILE = os.path.join(RUN_DIR, "flash.result")
PID_FILE = os.path.join(RUN_DIR, "supervisor.pid")

ENV = {
    "device": os.environ.get("THBR_DEVICE", ""),
    "tap": os.environ.get("THBR_TAP", "tap0"),
    "host_addr": os.environ.get("THBR_HOST_ADDR", "192.168.45.1/24"),
    "stick": os.environ.get("THBR_STICK_ADDR", "192.168.45.2"),
    "info_port": int(os.environ.get("THBR_INFO_PORT", "8082")),
    "log_port": int(os.environ.get("THBR_LOG_PORT", "5514")),
    "mtu": os.environ.get("THBR_MTU", "1500"),
    "policy": os.environ.get("THBR_FLASH", "auto").lower(),
    "probe_timeout": float(os.environ.get("THBR_PROBE_TIMEOUT", "30")),
    "sysctl_dir": os.environ.get("THBR_SYSCTL_DIR", "/hostsys"),
    "web_allow": os.environ.get("THBR_WEB_ALLOW", ""),
    "release": os.environ.get("THBR_VERSION", ""),
    "matter_addr": os.environ.get("THBR_MATTER_ADDR", "127.0.0.1:5580"),
    "matter_port": int(os.environ.get("THBR_MATTER_PORT", "5580")),
    "stick_log": os.environ.get("THBR_STICK_LOG", "quiet").lower(),
}

# Home Assistant add-on: the Supervisor writes the user's settings here.  They
# win over the environment, which in that context nobody has set.
# How long the kernel gets to install the advertised route before we do it by
# hand.  A router advertisement answering our solicitation arrives in well under
# a second; this is generous on purpose.
ROUTE_GRACE_S = 25.0

# How often the forwarder looks for the Matter server it is meant to reach,
# both before it takes a port and when a bind is contested.
FORWARDER_PROBE_S = 15.0

WEB_PORT = int(os.environ.get("THBR_WEB_PORT", "8099"))

OPTIONS_FILE = "/data/options.json"
if os.path.exists(OPTIONS_FILE):
    try:
        with open(OPTIONS_FILE) as _fh:
            _opts = json.load(_fh)
        for _key, _env in (("device", "device"), ("flash", "policy"), ("tap", "tap"),
                           ("host_addr", "host_addr"), ("stick_addr", "stick"),
                           ("web_allow", "web_allow"),
                           ("stick_log", "stick_log"),
                           ("matter_addr", "matter_addr")):
            # An empty matter_addr is a VALUE, not an absent option: it is how
            # a host with its own Bluetooth says it wants neither the forwarder
            # nor the stick's offer.  Everything else keeps the old rule that
            # blank means "not set, use the default".
            if _key == "matter_addr":
                if _key in _opts and _opts[_key] is not None:
                    ENV[_env] = str(_opts[_key])
            elif _opts.get(_key) not in (None, ""):
                ENV[_env] = str(_opts[_key])
        ENV["policy"] = ENV["policy"].lower()
    except (OSError, ValueError) as _e:
        print(f"[thbr] could not read {OPTIONS_FILE}: {_e}", flush=True)


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} [thbr] {msg}"
    # One write, newline included: print() emits the text and the newline
    # separately, and two threads logging at once then run into each other —
    # which they now do, the forwarder having a thread of its own.
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    # Mirrored to a file as well: the add-on log is dominated by the stick's own
    # output, and the web page needs our side of the story.
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(LOG_MIRROR, "a") as fh:
            fh.write(line + "\n")
        if os.path.getsize(LOG_MIRROR) > 200_000:
            with open(LOG_MIRROR) as fh:
                tail = fh.readlines()[-500:]
            with open(LOG_MIRROR, "w") as fh:
                fh.writelines(tail)
    except OSError:
        pass


# --------------------------------------------------------------------------- firmware bundle

def _read_manifest(d):
    with open(os.path.join(d, "manifest.json")) as fh:
        m = json.load(fh)
    for img in m["images"]:
        img["path"] = os.path.join(d, img["file"])
    return m


def bundle_chips():
    """Every firmware in the image, by the chip it is built for.

    One stick is an ESP32-C6, another a C5, and the same add-on serves both —
    so the bundle is a directory per chip.  A flat bundle (one manifest beside
    its images) is still read as it always was; that is what a single-chip
    build produces and what earlier images contain.
    """
    if os.path.exists(os.path.join(FW_DIR, "manifest.json")):
        m = _read_manifest(FW_DIR)
        return {normalise_chip(m["chip"]): m}
    out = {}
    for name in sorted(os.listdir(FW_DIR)):
        d = os.path.join(FW_DIR, name)
        if os.path.exists(os.path.join(d, "manifest.json")):
            m = _read_manifest(d)
            out[normalise_chip(m["chip"])] = m
    return out


def load_manifest(chip=None):
    """The firmware to work with: the one for this chip, or the only one there is."""
    bundles = bundle_chips()
    if not bundles:
        raise SystemExit(f"no firmware bundle in {FW_DIR}")
    if chip and normalise_chip(chip) in bundles:
        return bundles[normalise_chip(chip)]
    if len(bundles) == 1:
        return next(iter(bundles.values()))
    if chip:
        raise SystemExit(f"no bundled firmware for an {chip}; this image carries "
                         + ", ".join(sorted(bundles)))
    # Nothing to go on yet — any of them describes the release equally well.
    return bundles[sorted(bundles)[0]]


def bundle_summary():
    bundles = bundle_chips()
    fw = sorted({m["fw"] for m in bundles.values()})
    return f"{'/'.join(fw)} for {', '.join(sorted(bundles))}"


def verify_bundle(m):
    """Refuse to flash images that do not match their recorded hashes."""
    for img in m["images"]:
        h = hashlib.sha256()
        with open(img["path"], "rb") as fh:
            h.update(fh.read())
        if h.hexdigest() != img["sha256"]:
            raise SystemExit(f"bundled image {img['file']} is corrupt (sha256 mismatch)")


# --------------------------------------------------------------------------- stick probing

def http_json(url, timeout=3.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except http.client.HTTPException as e:
        # A reply cut short -- the stick restarting mid-answer -- is not an
        # OSError, and every caller treats OSError as "no answer": make it one.
        raise OSError(f"{type(e).__name__}: {e}") from e


def probe():
    """Classify what answers through the backbone.

    Returns ("thbr", info) when the THBR info API answers,
            ("rest", None) when only an ot-br REST API answers on port 80
            (an older THBR build or a foreign OTBR firmware),
            ("none", None) when nothing answers.
    """
    stick = ENV["stick"]
    try:
        info = http_json(f"http://{stick}:{ENV['info_port']}/version")
        if info.get("product") == "THBR":
            return "thbr", info
    except (urllib.error.URLError, OSError, ValueError):
        pass
    try:
        http_json(f"http://{stick}/node/state")
        return "rest", None
    except (urllib.error.URLError, OSError, ValueError):
        pass
    return "none", None


def wait_probe(timeout, pump=None):
    deadline = time.time() + timeout
    while True:
        kind, info = probe()
        if kind != "none":
            return kind, info
        if pump is not None and pump.poll() is not None:
            return "none", None
        if time.time() >= deadline:
            return "none", None
        time.sleep(1.0)


# --------------------------------------------------------------------------- pump

BY_ID = "/dev/serial/by-id"
JTAG_PREFIX = "usb-Espressif_USB_JTAG_serial_debug_unit_"
ADOPTED_MAC = None


def list_candidates():
    """The ports that could be the stick, most recently plugged in first.

    There is no dmesg to consult: /dev/kmsg is not readable from inside a
    container.  But udev creates the by-id symlink when the device appears, so
    the link's own timestamp is when it was last plugged in — which is the
    quickest way to point at the right one of twenty ports: plug the stick in
    last, and it is at the top.

    Returns (path, seconds-since-it-appeared) pairs, Espressif USB-Serial/JTAG
    ports first because that is what THBR runs on.
    """
    try:
        names = [n for n in os.listdir(BY_ID) if n.endswith("-if00")]
    except OSError:
        return []
    now = time.time()
    rows = []
    for n in names:
        path = os.path.join(BY_ID, n)
        try:
            age = now - os.lstat(path).st_mtime
        except OSError:
            age = None
        rows.append((path, age))
    rows.sort(key=lambda r: (r[1] is None, r[1]))
    espressif = [r for r in rows if JTAG_PREFIX in r[0]]
    return espressif or rows


def describe_age(age):
    if age is None:
        return "plugged in at an unknown time"
    if age < 90:
        return f"plugged in {int(age)} s ago"
    if age < 5400:
        return f"plugged in {int(age / 60)} min ago"
    if age < 172800:
        return f"plugged in {age / 3600:.1f} h ago"
    return f"plugged in {age / 86400:.1f} days ago"


def by_id_name(path):
    """The /dev/serial/by-id name of whatever was configured.

    The device picker may hand over a bare /dev/ttyACM3, which says nothing
    about which device it is and changes when the stick re-enumerates. The
    by-id name does say: for the C6's native USB port it carries the chip's own
    MAC as the USB serial number. So resolve back to it wherever possible.
    """
    base = os.path.basename(path)
    if base.startswith("usb-"):
        return base
    try:
        real = os.path.realpath(path)
        for name in sorted(os.listdir(BY_ID)):
            if os.path.realpath(os.path.join(BY_ID, name)) == real:
                return name
    except OSError:
        pass
    return None


def mac_from_port(path):
    """The MAC a USB-Serial/JTAG port announces, or None if it is not one.

    This is the base MAC — the form esptool prints as BASE MAC, not the EUI-64
    with ff:fe in the middle that a C6 reports as its MAC.
    """
    m = re.search(re.escape(JTAG_PREFIX) + r"([0-9A-Fa-f:]{17})", by_id_name(path) or "")
    return m.group(1).lower() if m else None


def port_for_mac(mac):
    """The port that currently carries this chip, whatever its ttyACM number."""
    try:
        for name in sorted(os.listdir(BY_ID)):
            if name.endswith("-if00") and mac_from_port(name) == mac:
                return os.path.join(BY_ID, name)
    except OSError:
        pass
    return None


def normalise_chip(name):
    return name.strip().lower().replace("-", "").replace("_", "")


APP_DESC_MAGIC = 0xABCD5432


def parse_app_desc(blob):
    """(project, version) out of an ESP-IDF application image, else None.

    Every IDF application carries an esp_app_desc_t right behind the image
    header, at offset 0x20, naming the project it was built as.  That name is
    the only thing that tells two boards apart once they are both an ESP32-C6
    on an Espressif USB-Serial/JTAG port — which a CUL32 and a TUL32 are.
    """
    if len(blob) < 0xA0:
        return None
    magic, = struct.unpack_from("<I", blob, 0x20)
    if magic != APP_DESC_MAGIC:
        return None
    def field(off, size):
        return blob[off:off + size].split(b"\0")[0].decode("utf-8", "replace")
    return field(0x50, 32), field(0x30, 32)


def bundled_app(m):
    """(offset, project, version) of the application among the bundled images.

    Read out of the image that is about to be written rather than configured
    anywhere: whatever this add-on ships is by definition what it may replace.
    """
    for img in m["images"]:
        try:
            with open(img["path"], "rb") as fh:
                head = fh.read(0xA0)
        except OSError:
            continue
        desc = parse_app_desc(head)
        if desc:
            return int(img["offset"], 16), desc[0], desc[1]
    return None, None, None


def _esptool_identity(out):
    m = (re.search(r"Detecting chip type\.\.\.\s*(\S+)", out)
         or re.search(r"Connected to (\S+) on", out))
    chip = normalise_chip(m.group(1)) if m else None
    m = re.search(r"BASE MAC:\s*([0-9a-fA-F:]{17})", out)
    return chip, (m.group(1).lower() if m else None)


def _esptool(cmd, timeout=120):
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout)
        return proc.returncode, proc.stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, f"{type(e).__name__}: {e}"


def inspect_target(port, app_offset=None):
    """Ask a port what chip is on it and what application it carries.

    Reads only.  One esptool run answers both questions: every command prints
    the chip it detected and its MAC, and the head of the app slot yields the
    application descriptor.

    Asking costs the device a reset — there is no way to ask a chip anything
    without one — so it is always reset back out of the bootloader afterwards.
    A device we have just decided not to touch must be left as it was found.

    Returns (chip, mac, project, app_version, error).
    """
    if app_offset is not None:
        tmp = "/tmp/thbr-appdesc.bin"
        rc, out = _esptool([sys.executable, "-m", "esptool", "--port", port,
                            "--baud", "460800", "--before", "default-reset",
                            "--after", "hard-reset",
                            "read-flash", hex(app_offset), "0x100", tmp])
        if rc == 0:
            chip, mac = _esptool_identity(out)
            blob = b""
            try:
                with open(tmp, "rb") as fh:
                    blob = fh.read()
                os.unlink(tmp)
            except OSError:
                pass
            desc = parse_app_desc(blob)
            if chip:
                return chip, mac, (desc[0] if desc else None), (desc[1] if desc else None), None
    # Reading the flash failed, or said nothing about the chip.  Fall back to
    # the smallest question there is, so that at least the chip is established.
    rc, out = _esptool([sys.executable, "-m", "esptool", "--port", port,
                        "--baud", "115200", "--before", "default-reset",
                        "--after", "hard-reset", "--no-stub", "read-mac"])
    chip, mac = _esptool_identity(out)
    if rc != 0 or not chip:
        tail = [ln.strip() for ln in out.splitlines() if ln.strip()][-2:]
        return None, None, None, None, "; ".join(tail) or f"esptool exit {rc}"
    return chip, mac, None, None, None


def wait_for_configuration():
    """No device configured: say what is plugged in and wait, rather than
    exiting into a restart loop where the log scrolls past before anyone can
    read it."""
    while True:
        cands = list_candidates()
        if cands:
            log("no device configured.  These look like candidates, most "
                "recently plugged in first:")
            for path, age in cands:
                log(f"    {path}   ({describe_age(age)})")
        else:
            log("no device configured, and nothing under /dev/serial/by-id — "
                "is the stick plugged in, and does this container see it?")
        log("set the 'device' option (add-on) or THBR_DEVICE (docker) and restart.")
        time.sleep(60)


def wait_for_device(path, timeout=60):
    deadline = time.time() + timeout
    warned = False
    while not os.path.exists(path):
        if not warned:
            log(f"waiting for {path} (not present)")
            warned = True
        # A port configured as a bare /dev/ttyACM3 can come back under another
        # number after a flash or a replug.  The chip's MAC does not move, so
        # look that same chip up again rather than waiting for a name that is
        # not going to return.
        if ADOPTED_MAC:
            other = port_for_mac(ADOPTED_MAC)
            if other and os.path.realpath(other) != os.path.realpath(path):
                log(f"{path} is gone; the same chip ({ADOPTED_MAC}) is now at {other}")
                ENV["device"] = other
                return True
        if time.time() >= deadline:
            return False
        time.sleep(1.0)
    return True


def adopt_port():
    """Note which chip the configured port belongs to, and say so in the log.

    Costs nothing and opens nothing: the name under /dev/serial/by-id already
    carries the chip's MAC.  Worth saying out loud, because picking the device
    from a list of serial ports is the one step where a user can silently point
    this add-on at something else entirely.
    """
    global ADOPTED_MAC
    ADOPTED_MAC = mac_from_port(ENV["device"])
    if ADOPTED_MAC:
        log(f"stick port {ENV['device']} — USB-Serial/JTAG of chip {ADOPTED_MAC}")
    else:
        log(f"stick port {ENV['device']} — this is not an Espressif "
            "USB-Serial/JTAG port.  THBR runs on the C6's own USB port; nothing "
            "is written to this one until it has been asked what it is.")


PUMP_STARTED = 0.0
LAST_PREFIXES = None        # the (omr, on-link) pair last seen from the stick
PREFIX_CHANGED_AT = 0.0     # when that pair last changed under a running pump
LAST_LL = None              # the border router's link-local, for the keepalive
NS_WARNED = False           # so a broken keepalive says so once, not every 30 s


def start_pump():
    global PUMP_STARTED
    PUMP_STARTED = time.time()
    cmd = [sys.executable, PUMP,
           "--dev", ENV["device"], "--tap", ENV["tap"], "--addr", ENV["host_addr"],
           "--mtu", ENV["mtu"], "--stats", "3600", "--persist"]
    if os.path.isdir(ENV["sysctl_dir"]):
        cmd += ["--sysctl-dir", ENV["sysctl_dir"]]
    log("starting pump: " + " ".join(cmd[2:]))
    return subprocess.Popen(cmd)


def run_ip(args, check=False):
    """Run an `ip` command; return (rc, output)."""
    proc = subprocess.run(["ip"] + args, capture_output=True, text=True)
    if check and proc.returncode != 0:
        log(f"ip {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def eui64_address(prefix, mac):
    """The address SLAAC would derive for `mac` inside `prefix`."""
    b = bytearray(int(x, 16) for x in mac.split(":"))
    iid = bytes([b[0] ^ 0x02, b[1], b[2], 0xFF, 0xFE, b[3], b[4], b[5]])
    net = ipaddress.IPv6Network(prefix, strict=False)
    return ipaddress.IPv6Address(int(net.network_address) | int.from_bytes(iid, "big"))


def _as_address(text):
    """An address object, or None — the firmware writes fe80:0000:..., `ip`
    writes fe80::..., and only the parsed form compares reliably."""
    try:
        return ipaddress.ip_address(str(text).strip())
    except (ValueError, TypeError):
        return None


def _via_address(route_line):
    parts = route_line.split()
    if "via" in parts:
        try:
            return _as_address(parts[parts.index("via") + 1])
        except IndexError:
            return None
    return None


def ensure_backbone_routing():
    """Make sure the host can actually reach the Thread mesh.

    Normally the kernel does this from the border router's advertisements, but
    that needs two per-interface sysctls, and inside a container /proc/sys is
    read-only — where the host tree is not mapped in, the route information is
    silently discarded and everything above IP looks broken for no visible
    reason.  The firmware reports the prefixes it advertises, so rather than
    fail quietly we install what is missing and say that we did.
    """
    global LAST_PREFIXES, PREFIX_CHANGED_AT, LAST_LL
    tap = ENV["tap"]
    try:
        bb = http_json(f"http://{ENV['stick']}:{ENV['info_port']}/backbone")
    except (urllib.error.URLError, OSError, ValueError):
        return
    omr, onlink, ll = bb.get("omr_prefix"), bb.get("onlink_prefix"), bb.get("ll")
    if not omr or not ll:
        return          # border router has not published its prefixes yet

    # A new Thread network can change both prefixes under a container that keeps
    # running.  Solicit a router advertisement so the kernel installs address
    # and route itself, with the lifetimes the border router intends — measured
    # on the bench: proto kernel_ra and proto ra afterwards, where it used to be
    # a hand-stacked proto static, and then step back for as long as a pump
    # start steps back.
    #
    # This is host hygiene only.  It does NOT fix the border router falling
    # silent on its own OMR address after a network change: that was the
    # hypothesis behind this code and the bench refuted it (13 minutes silent
    # with the advertisement in place).
    seen = (omr, onlink)
    if LAST_PREFIXES is not None and seen != LAST_PREFIXES:
        PREFIX_CHANGED_AT = time.time()
        log(f"the border router now advertises {omr} (on-link {onlink}), was "
            f"{LAST_PREFIXES[0]} (on-link {LAST_PREFIXES[1]}) — soliciting a router "
            f"advertisement and leaving the next {ROUTE_GRACE_S:.0f}s to the kernel")
        send_rs()
    LAST_PREFIXES = seen
    LAST_LL = ll

    # Give the kernel first refusal.  Where the sysctls could be set it learns
    # all of this from the router advertisement, with the lifetimes the border
    # router intends — better than anything we can staple on.  Only once that
    # has demonstrably not happened do we step in.
    now = time.time()
    if now - PUMP_STARTED < ROUTE_GRACE_S or now - PREFIX_CHANGED_AT < ROUTE_GRACE_S:
        return

    # 1. an address inside the on-link prefix, so replies from the mesh find
    #    their way back (this is what SLAAC would have given us)
    if onlink:
        _, have = run_ip(["-6", "addr", "show", "dev", tap])
        net = ipaddress.IPv6Network(onlink, strict=False)
        mine = []
        for ln in have.splitlines():
            if "inet6" not in ln or "scope global" not in ln:
                continue
            cidr = ln.split()[1]
            try:
                addr = ipaddress.IPv6Address(cidr.split("/")[0])
            except ValueError:
                continue
            if addr in net:
                mine.append(ln)
                continue
            # An address left over from a prefix the border router no longer
            # advertises.  It has to go: the kernel may still pick it as the
            # source for traffic into the mesh, and the replies would have no
            # way back — the mesh then looks unreachable while every other
            # check says the link is fine.  Only addresses we set ourselves are
            # removed; anything the kernel autoconfigured expires on its own.
            if "dynamic" in ln or "mngtmpaddr" in ln:
                continue
            rc, _ = run_ip(["-6", "addr", "del", cidr, "dev", tap])
            if rc == 0:
                log(f"removed stale address {cidr} on {tap} — the border router now "
                    f"advertises {onlink}")
        if not mine:
            try:
                with open(f"/sys/class/net/{tap}/address") as fh:
                    mac = fh.read().strip()
                addr = eui64_address(onlink, mac)
                rc, _ = run_ip(["-6", "addr", "replace", f"{addr}/{net.prefixlen}",
                                "dev", tap], check=True)
                if rc == 0:
                    log(f"added {addr}/{net.prefixlen} on {tap} — the kernel did not "
                        f"autoconfigure one from the router advertisement")
            except (OSError, ValueError) as e:
                log(f"could not add an on-link address on {tap}: {e}")

    # 2. the route into the mesh.  A prefix change would otherwise leave the old
    #    route behind as a black hole, so anything we installed earlier and that
    #    is not the current prefix goes first.
    _, existing = run_ip(["-6", "route", "show", "dev", tap, "proto", "static"])
    for line in existing.splitlines():
        dst = line.split()[0] if line.split() else ""
        if dst and dst != omr:
            run_ip(["-6", "route", "del", dst, "dev", tap])
            log(f"removed stale route {dst} on {tap} (border router now advertises {omr})")

    _, route = run_ip(["-6", "route", "show", omr, "dev", tap])
    if "proto ra" in route:
        # The kernel took the advertisement after all; drop our stand-in so the
        # route follows the border router's lifetimes again.
        if "proto static" in route:
            run_ip(["-6", "route", "del", omr, "dev", tap, "proto", "static"])
            log(f"removed the hand-installed {omr} — the kernel now has it from "
                f"the router advertisement")
        return
    if route.strip():
        # The prefix is unchanged — but the border router behind it may not be.
        # Replace a stick and the network keeps its prefix while the next hop
        # becomes the new stick's link-local; a route still pointing at the old
        # one is a black hole that looks perfectly healthy in `ip -6 route`.
        # Measured: after a swap the mesh answered nothing until this was
        # repointed by hand.
        if "proto static" in route:
            have, want = _via_address(route), _as_address(ll)
            if want and have != want:
                rc, _ = run_ip(["-6", "route", "replace", omr, "via", ll,
                                "dev", tap, "proto", "static",
                                "metric", "1024"], check=True)
                if rc == 0:
                    log(f"{omr} pointed at {have}, which no longer answers — "
                        f"repointed to {ll}, the border router now on this port")
        return
    rc, _ = run_ip(["-6", "route", "replace", omr, "via", ll, "dev", tap,
                    "proto", "static", "metric", "1024"], check=True)
    if rc == 0:
        log(f"installed {omr} via {ll} on {tap} by hand — the kernel did not take "
            f"the route from the router advertisement (accept_ra_rt_info_max_plen)")


# The mesh address the reachability check pings, remembered between checks.
# Finding it costs a /diagnostics walk of the whole mesh; the address itself
# changes only when the router re-forms its OMR prefix, so the walk is
# repeated only when the remembered address stops answering or the prefix it
# came from is gone.
MESH_TARGET = {"addr": None, "prefix": None}

# The firmware caps a diagnostic collection at 30 s (DIAG_MAX_TIMEOUT_MS).  A
# client that gives up sooner leaves the stick finishing the collection for a
# reader that is gone -- and on a 13-router mesh the collection regularly
# takes longer than the 15 s this used to wait.  Waiting past the firmware's
# own limit costs the supervisor nothing it was not already prepared to lose.
DIAG_WAIT_S = 45.0


def _find_mesh_target(net):
    nodes = http_json(f"http://{ENV['stick']}/diagnostics", timeout=DIAG_WAIT_S)
    for node in nodes if isinstance(nodes, list) else []:
        for a in node.get("IP6AddressList", []):
            try:
                if ipaddress.IPv6Address(a) in net:
                    return a
            except ValueError:
                continue
    return None


def verify_mesh_reachable():
    """Ping something inside the mesh, so the log says whether the route works
    rather than only that it exists.  The border router's own address in the
    advertised prefix is the closest target that proves the whole path:
    tap -> SLIP -> stick -> Thread.
    """
    try:
        bb = http_json(f"http://{ENV['stick']}:{ENV['info_port']}/backbone")
        omr = bb.get("omr_prefix")
        if not omr:
            return
        net = ipaddress.IPv6Network(omr, strict=False)
        target = MESH_TARGET["addr"] if MESH_TARGET["prefix"] == omr else None
        if not target:
            target = _find_mesh_target(net)
            MESH_TARGET.update(addr=target, prefix=omr)
    except (urllib.error.URLError, OSError, ValueError):
        return
    if not target:
        return
    proc = subprocess.run(["ping", "-6", "-c", "2", "-W", "3", target],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        # Forget the address so the next check walks the mesh again: the
        # router may simply have a new one.
        MESH_TARGET["addr"] = None
    if proc.returncode == 0:
        rtt = ""
        for line in proc.stdout.splitlines():
            if "min/avg/max" in line:
                rtt = " (" + line.split("=")[-1].strip() + ")"
        log(f"mesh reachable: {target} answers{rtt}")
        webui.CTX["mesh_text"] = f"{target}{rtt}"
        webui.CTX["mesh_ok"] = True
        return True
    log(f"MESH NOT REACHABLE: {target} does not answer, although the route is "
        f"in place — check that nothing filters traffic on {ENV['tap']}")
    webui.CTX["mesh_text"] = f"{target} does not answer"
    webui.CTX["mesh_ok"] = False
    return False


def reboot_stick():
    """Last resort: the border router answers on the backbone and still routes
    nothing into the mesh.  Nothing short of a restart has been observed to
    clear that, and there is no other way in — so ask the firmware to restart."""
    try:
        req = urllib.request.Request(
            f"http://{ENV['stick']}:{ENV['info_port']}/reboot", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        log("asked the stick to restart (mesh unreachable for three checks)")
        return True
    except (urllib.error.URLError, OSError) as e:
        log(f"could not ask the stick to restart: {e}")
        return False


def send_rs():
    """Ask the border router for a router advertisement now.  The kernel
    solicits only when the tap comes up; a persistent tap that survived a pump
    restart would otherwise wait for the router's periodic advertisement."""
    tap = ENV["tap"]
    try:
        idx = socket.if_nametoindex(tap)
        s = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, idx.to_bytes(4, sys.byteorder))
        s.sendto(bytes([133, 0, 0, 0, 0, 0, 0, 0]), ("ff02::2", 0, 0, idx))   # ICMPv6 RS
        s.close()
    except OSError as e:
        log(f"could not send router solicitation on {tap}: {e}")


def solicited_node(addr):
    """The solicited-node multicast address a neighbour solicitation for `addr`
    is sent to: ff02::1:ff plus the low 24 bits of the target."""
    low = int(ipaddress.IPv6Address(addr)) & 0xFFFFFF
    return ipaddress.IPv6Address(int(ipaddress.IPv6Address("ff02::1:ff00:0")) | low)


def send_ns_keepalive():
    """Keep the border router's neighbour entry for this host alive.

    Measured on the bench: after a network change the border router advertises a
    new on-link prefix but gives itself no address in it and never resolves the
    host address there -- it never sends a single neighbour solicitation for it.
    It answers only while it holds an entry it picked up passively, and that
    entry ages out again within seconds.  Everything above IP then looks broken
    in one direction only: packets reach the border router, its replies have
    nowhere to go.

    A neighbour solicitation is the packet that fixes this, and it has to be
    one: only a neighbour discovery message carries the source link-layer
    address option a neighbour may be learned from (RFC 4861, 4.3).  An echo
    request does not, which is why pinging the mesh never healed it and a pump
    restart did -- the restart makes the kernel send exactly this.

    Sent from the address the kernel would choose for the mesh, so the entry
    kept alive is the one the traffic actually needs.
    """
    global NS_WARNED
    tap, ll, prefixes = ENV["tap"], LAST_LL, LAST_PREFIXES
    if not ll or not prefixes or not prefixes[0]:
        return
    try:
        target = ipaddress.IPv6Address(str(ll).strip())
        # Ask for the route INTO THE MESH, not for the border router's own
        # link-local: the source has to be the address mesh traffic will carry,
        # and asking about a link-local destination only ever answers with our
        # link-local, which teaches the border router nothing it needs.
        probe = ipaddress.IPv6Network(prefixes[0], strict=False).network_address
        rc, out = run_ip(["-6", "route", "get", str(probe)])
        toks = out.split()
        src = toks[toks.index("src") + 1] if "src" in toks else None
        if rc != 0 or not src or ipaddress.IPv6Address(src).is_link_local:
            return
        with open(f"/sys/class/net/{tap}/address") as fh:
            mac = bytes(int(x, 16) for x in fh.read().strip().split(":"))
        idx = socket.if_nametoindex(tap)
        pkt = (struct.pack("!BBHI", 135, 0, 0, 0)      # NS, checksum by kernel
               + target.packed
               + struct.pack("!BB", 1, 1) + mac)       # source link-layer addr
        s = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF,
                     struct.pack("I", idx))
        s.bind((src, 0))
        s.sendto(pkt, (str(solicited_node(target)), 0, 0, idx))
        s.close()
        NS_WARNED = False
    except (OSError, ValueError, IndexError) as e:
        if not NS_WARNED:
            NS_WARNED = True
            log(f"could not send the neighbour keepalive on {tap}: {e}")


def after_pump_start():
    time.sleep(2.0)
    check_sysctls()
    send_rs()
    # The routing check needs the border router to be up, so it is repeated in
    # the supervisor loop rather than only here.
    ensure_backbone_routing()


def check_sysctls():
    """Whether the kernel can take the route into the mesh from the router
    advertisement depends on two per-interface sysctls the pump sets; /proc/sys
    is read-only in a container unless the host's conf tree is mapped in.
    Reading works regardless, so verify and say what is missing."""
    tap = ENV["tap"]
    want = {"accept_ra": "2", "accept_ra_rt_info_max_plen": "64"}
    bad = []
    for key, val in want.items():
        try:
            with open(f"/proc/sys/net/ipv6/conf/{tap}/{key}") as fh:
                have = fh.read().strip()
        except OSError:
            continue
        if have != val:
            bad.append(f"{key}={have} (want {val})")
    # Either way the mesh stays reachable: ensure_backbone_routing() installs
    # the route by hand once the kernel has not taken it from the router
    # advertisement.  The warning used to say the host would not learn the
    # route at all, and on Home Assistant OS it asked for a volume an add-on
    # cannot have -- a user listed it among the possible causes of a hang (#2).
    if bad and os.environ.get("SUPERVISOR_TOKEN"):
        log(f"{tap} sysctls {', '.join(bad)} cannot be changed from an add-on — the "
            f"add-on installs the route into the Thread mesh itself")
    elif bad:
        log(f"WARNING {tap} sysctls not set: {', '.join(bad)} — the kernel will not take the "
            f"route into the Thread mesh from the router advertisement, so the container "
            f"installs it by hand.  To leave it to the kernel, map the host's conf tree into "
            f"the container: -v /proc/sys/net/ipv6/conf:{ENV['sysctl_dir']}  (see compose.yaml)")
    return not bad


def stop_pump(p):
    if p is None or p.poll() is not None:
        return
    p.terminate()
    try:
        p.wait(5)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


# --------------------------------------------------------------------------- firmware log relay

def matter_greeting(host, port, timeout=4.0):
    """What answers on this address, in its own words.

    A Matter server greets every new websocket client before being asked
    anything, and that greeting says which implementation it is and whether it
    accepts a proxy radio.  Both matter here: a server without the proxy looks
    exactly like a working one until the first commissioning fails.  Returns
    the greeting, or None when nothing Matter-shaped answers.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as c:
            c.settimeout(timeout)
            key = base64.b64encode(os.urandom(16)).decode()
            c.sendall((f"GET /ws HTTP/1.1\r\nHost: {host}:{port}\r\n"
                       "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key}\r\n"
                       "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = c.recv(4096)
                if not chunk:
                    return None
                buf += chunk
            if b" 101 " not in buf.split(b"\r\n", 1)[0]:
                return None
            buf = buf.partition(b"\r\n\r\n")[2]
            # One unmasked text frame from the server: enough for the greeting.
            while len(buf) < 2:
                buf += c.recv(4096)
            ln, off = buf[1] & 0x7F, 2
            if ln == 126:
                while len(buf) < 4:
                    buf += c.recv(4096)
                ln, off = struct.unpack(">H", buf[2:4])[0], 4
            elif ln == 127:
                while len(buf) < 10:
                    buf += c.recv(4096)
                ln, off = struct.unpack(">Q", buf[2:10])[0], 10
            while len(buf) < off + ln:
                buf += c.recv(65536)
            return json.loads(buf[off:off + ln].decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None


def matter_relay():
    """Let the stick reach the Matter server on the host's loopback interface.

    The BLE proxy in the firmware is a websocket client: it dials a Matter
    server and offers it a radio.  Under Home Assistant that server is another
    add-on, and its port is published on loopback only — an address the stick
    cannot reach, sitting a hop away on the tap.  Both ends are on this
    machine, so the process that owns the tap listens on its host side and
    carries the bytes across.  Nothing here understands websockets or Matter;
    it is a pipe.

    Off when THBR_MATTER_ADDR is empty.  Nothing is dialled until the stick
    connects, so a missing or restarted Matter server costs one refused
    connection and nothing else.
    """
    target = ENV["matter_addr"].strip()
    if not target:
        return
    host, _, port = target.rpartition(":")
    if not host or not port.isdigit():
        log(f"THBR_MATTER_ADDR={target} is not host:port — forwarder off")
        return
    dest = (host, int(port))
    host_ip = ENV["host_addr"].split("/")[0]

    port = ENV["matter_port"]
    if dest == (host_ip, port):
        log(f"THBR_MATTER_ADDR points at this forwarder's own address "
            f"{host_ip}:{port} — that would be a loop; forwarder off")
        return

    # The tap address and a Matter server's wildcard bind are the same port, so
    # whichever of the two starts first locks the other out — SO_REUSEADDR does
    # not share a listening port.  So do not take the port on spec: wait until
    # the server this would forward TO actually answers.  Then either it is on
    # loopback only and the tap address is free for us, or it holds every
    # interface — in which case the bind below fails, and it should, because
    # the stick can reach that server without any help from here.  Taking the
    # port first and sorting it out afterwards is what breaks a Matter server
    # that restarts later: its wildcard bind then fails for good (errno 98).
    said_waiting = False
    greeting = matter_greeting(dest[0], dest[1])
    while greeting is None:
        if not said_waiting:
            said_waiting = True
            log(f"waiting for a Matter server on {dest[0]}:{dest[1]} before "
                f"offering the stick a way to it — nothing to forward until then")
        time.sleep(FORWARDER_PROBE_S)
        greeting = matter_greeting(dest[0], dest[1])

    srv = None
    waited = 0.0
    while srv is None:
        try:
            t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            t.bind((host_ip, port))
            t.listen(4)
            srv = t
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                time.sleep(2.0)          # tap not up yet; it appears within seconds
                continue
            # Somebody is already on the address the stick dials.  That is not
            # necessarily wrong: a Matter server run as an ordinary container
            # usually listens on every interface, which covers this one, and
            # then the stick reaches it without help.  Which of the two it is
            # decides whether anything is broken, so look rather than guess.
            greeting = matter_greeting(host_ip, port)
            if greeting is not None:
                if greeting.get("ble_proxy_enabled"):
                    log(f"a Matter server answers on {host_ip}:{port} "
                        f"({greeting.get('sdk_version', 'unknown build')}) and "
                        f"takes a proxy radio — the stick reaches it directly, "
                        f"no forwarding needed")
                else:
                    log(f"a Matter server answers on {host_ip}:{port} "
                        f"({greeting.get('sdk_version', 'unknown build')}), but "
                        f"it reports no BLE proxy.")
                    log("    The stick will offer its radio and be turned away. "
                        "Commissioning over Bluetooth needs a server that "
                        "accepts a proxy radio, with that option switched on.")
                # Stand down, and stay down.  Retrying this bind would take the
                # port the moment that server restarts, and its wildcard bind
                # would then fail for good with errno 98 — a border router
                # holding a Matter server down, which is the wrong way round.
                log(f"    Leaving {host_ip}:{port} to it and not retrying, so it "
                    "still has the port after a restart.")
                return
            # Not a Matter server.  Most likely a process on its way out, so
            # wait a little rather than claim the port from under it — but not
            # forever, and never by surprise.
            if waited >= 50.0:
                log(f"NOT forwarding: something already listens on "
                    f"{host_ip}:{port} and it does not answer as a Matter "
                    f"server.")
                log("    That is the address the stick dials, so it reaches "
                    "that instead and reports no Matter server. Move the "
                    "other service, or set THBR_MATTER_PORT.")
                return
            time.sleep(10.0)
            waited += 10.0
    log(f"BLE proxy forwarder: {host_ip}:{port} -> {dest[0]}:{dest[1]}")
    # Say it here too, not only in the contested-bind branch.  Forwarding to a
    # server that does not take a proxy radio works perfectly at the socket
    # level and fails at the first commissioning, which is a long way from the
    # cause -- and this is the ordinary case, a server published on loopback.
    if not greeting.get("ble_proxy_enabled"):
        log(f"    but that server ({greeting.get('sdk_version', 'unknown build')}) "
            f"reports no BLE proxy: it will turn the stick's radio away. "
            f"Commissioning over Bluetooth needs one that accepts a proxy radio, "
            f"with that option switched on.")

    def pump(src, dst, who, state):
        err = None
        try:
            while True:
                chunk = src.recv(8192)
                if not chunk:
                    break
                dst.sendall(chunk)
        except OSError as e:
            err = e
        finally:
            # Whoever gets here first is the side that hung up.  A link that
            # dies young is worth a line: it is the difference between "no
            # Matter server" and "something keeps closing this".
            if state["ended"] is None:
                state["ended"] = (who, err, time.time() - state["start"])
                w, e, secs = state["ended"]
                if secs < 60:
                    log(f"BLE proxy link closed by the {w} after {secs:.1f}s"
                        + (f" ({e})" if e else ""))
            for sk in (src, dst):
                try: sk.shutdown(socket.SHUT_RDWR)
                except OSError: pass

    complained = [0.0]
    while True:
        try:
            client, _ = srv.accept()
        except OSError:
            time.sleep(1.0)
            continue
        try:
            upstream = socket.create_connection(dest, timeout=5)
            # The dial timeout must not outlive the dial.  Left in place it
            # applies to every recv as well, and this link is idle for minutes
            # at a time — the connection died five seconds after the handshake,
            # every time, and looked like the far end hanging up.
            upstream.settimeout(None)
            client.settimeout(None)
        except OSError as e:
            client.close()
            now = time.time()
            if now - complained[0] > 60:      # once a minute is plenty
                complained[0] = now
                log(f"the stick asked for the Matter server at {dest[0]}:{dest[1]} "
                    f"and it did not answer ({e}) — is the Matter server add-on "
                    f"running with its BLE proxy enabled?")
            continue
        state = {"start": time.time(), "ended": None}
        for a, b, who in ((client, upstream, "stick"),
                          (upstream, client, "Matter server")):
            threading.Thread(target=pump, args=(a, b, who, state),
                             daemon=True).start()


# Tags the border router's own web server logs under while it serves its GUI
# and collects mesh diagnostics.  Measured on a live installation: about fifty
# lines a minute, steady, all of it routine -- enough to push this add-on's own
# lines out of a rotated `docker logs` within minutes.  Warnings and errors
# from these tags are still kept; only the running commentary goes.  The
# routing and SRP lines OPENTHREAD logs are deliberately NOT in here: those say
# which devices registered, which is worth having.
STICK_QUIET_TAGS = ("web_base", "obtr_web", "web_api")
STICK_LINE = re.compile(r"^([VDIWE]) \(\d+\) ([A-Za-z0-9_.\-]+):")


# A stick can send us its own credentials.  Firmware up to 0.1.42 dumps the
# active dataset as TLV hex at every boot, and that hex carries the Thread
# network key -- the whole point of it being that a joiner can use it.  The
# line arrives here like any other and would go straight into `docker logs`,
# which is exactly what both READMEs tell a user with a problem to attach to
# an issue.  The web UI already refuses to show the key; this is the same
# refusal one layer down.
#
# The firmware stopped dumping it after 0.1.42, but the sticks already in the
# field have not, so the redaction stays: it costs one regex per line and it
# is the only protection an installation gets without a reflash.
SECRET_LINE = re.compile(r"(active dataset tlvs:\s*)([0-9a-fA-F]{16,})")

# The same hex, arriving without its label.  The sink sends fixed-size chunks
# out of a ring that is full at boot, and this line is longer than one chunk.
# Normally the reassembly below puts it back together -- but if the datagram
# carrying the start is dropped, or more than the flush timeout passes between
# two chunks, the remainder shows up as a line of its own with nothing to match
# on.  A bare run of hex is never a legitimate log line: every line the stick
# writes carries its `L (ts) tag:` prefix, so anything that looks like this IS
# a fragment.  The threshold is eight bytes rather than something safer-looking
# because the tail after a lost datagram is whatever length it is, and a short
# one can still hold most of a sixteen-byte key.  Nothing of value is lost by
# dropping a bare eight-byte fragment.
SECRET_FRAGMENT = re.compile(r"^[0-9a-fA-F]{16,}$")


def redact_secrets(line):
    """Blank out credential material a stick may have put in its log."""
    def hide(m):
        return (f"{m.group(1)}<redacted: {len(m.group(2)) // 2} bytes carrying "
                f"the network key — GET /node/dataset/active if you need it>")
    line = SECRET_LINE.sub(hide, line)
    if SECRET_FRAGMENT.match(line.strip()):
        return ("<redacted: looks like a fragment of the stick's dataset "
                "dump, which carries the network key>")
    return line


def stick_line_wanted(line, mode):
    """Whether a line from the stick is worth repeating on our stdout."""
    if mode == "off":
        return False
    if mode != "quiet":
        return True
    m = STICK_LINE.match(line.strip())
    return not (m and m.group(1) in "VDI" and m.group(2) in STICK_QUIET_TAGS)


def log_relay():
    """Print the stick's UDP log lines on our stdout, so `docker logs` has them.

    Filtered by THBR_STICK_LOG.  The full stream is always on the stick's own
    console; what this decides is only how much of it lands in the container
    log, where it competes with the lines this add-on writes about itself.
    """
    mode = ENV["stick_log"]
    if mode not in ("quiet", "all", "off"):
        log(f"THBR_STICK_LOG={mode} is not quiet, all or off — using quiet")
        mode = "quiet"
    host_ip = ENV["host_addr"].split("/")[0]
    sock = None
    while sock is None:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host_ip, ENV["log_port"]))
            sock = s
        except OSError:
            time.sleep(2.0)      # tap not up yet
    # The firmware's sink sends fixed-size chunks, not lines: reassemble at
    # newlines and flush a dangling tail after a short silence.
    sock.settimeout(0.5)
    tail = ""
    while True:
        try:
            data, _ = sock.recvfrom(2048)
        except socket.timeout:
            if tail.strip() and stick_line_wanted(tail, mode):
                print("[stick]", redact_secrets(tail.rstrip()), flush=True)
            tail = ""
            continue
        text = tail + data.decode("utf-8", "replace")
        lines = text.split("\n")
        tail = lines.pop()
        for line in lines:
            if line.strip() and stick_line_wanted(line, mode):
                print("[stick]", redact_secrets(line.rstrip()), flush=True)


# --------------------------------------------------------------------------- flashing

def check_target(m, force=False):
    """Refuse to write to anything that is not this stick.

    The device is picked by hand from a list of serial ports, and writing to
    the wrong one is the single mistake this add-on could make that a user
    cannot undo.  Three questions, in the order that makes the answer cheapest:

      the port    is it named after a chip at all, and after this one?
      the chip    is it the chip the bundled firmware is built for?
      the app     is what runs there something this add-on may replace?

    The third is the one that matters on a bench: a CUL32 and a TUL32 are
    ESP32-C6 boards on an Espressif USB-Serial/JTAG port, exactly like this
    stick, and neither the port name nor the chip type tells them apart.  What
    does is the name their application was built under.
    """
    port = ENV["device"]
    app_offset, our_project, our_version = bundled_app(m)
    chip, mac, project, version, err = inspect_target(port, app_offset)

    if chip is None:
        log(f"NOT flashing: nothing on {port} answers as an Espressif chip — {err}")
        log("    Check the 'device' setting.  It must be the stick's own USB "
            "port; another serial device on this machine is left untouched.")
        return None

    if chip != normalise_chip(m["chip"]):
        alt = bundle_chips().get(chip)
        if alt is None:
            log(f"NOT flashing: {port} holds an {chip}, and this image carries "
                f"firmware for {', '.join(sorted(bundle_chips())) or m['chip']}.")
            log("    Either the wrong device is configured, or this board is not "
                "one this firmware fits.")
            return None
        m = alt
        app_offset, our_project, our_version = bundled_app(m)
        log(f"{port} holds an {chip}; taking the firmware bundled for it")

    named = mac_from_port(port)
    if named and mac and named != mac:
        log(f"NOT flashing: {port} is named after {named} but the chip answers "
            f"{mac} — the path points somewhere else than it claims.")
        return None

    if project and our_project and project != our_project:
        if not force:
            carries = f"'{project}'" + (f" {version}" if version else "")
            log(f"NOT flashing: {port} carries the application {carries}, not "
                f"'{our_project}'.")
            log("    That is a different board with the same chip — another "
                "busware stick, an ESPHome node.  Nothing is written over an "
                "application this add-on did not build.")
            log("    If this really is the stick to convert, ask for it: "
                "`thbrctl flash --force`, or the update button on the add-on's "
                "page.")
            return None
        log(f"forced: replacing the application '{project}' on {port}")

    known = f"target confirmed: {chip}"
    if mac:
        known += f", MAC {mac}"
    if project:
        known += f", carrying '{project}'" + (f" {version}" if version else "")
    log(known)
    return m


def flash(m, force=False):
    """Write all bundled images.  The port must be free (pump stopped)."""
    verify_bundle(m)
    m = check_target(m, force)
    if m is None:
        return False
    cmd = [sys.executable, "-m", "esptool",
           "--chip", m["chip"], "--port", ENV["device"], "--baud", "921600",
           "--before", "default-reset", "--after", "hard-reset",
           "write-flash"] + m["flash_args"].split()
    for img in m["images"]:
        cmd += [img["offset"], img["path"]]
    log(f"flashing {m['fw']} ({len(m['images'])} images) to {ENV['device']}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    verified = 0
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            print("[esptool]", line, flush=True)
        if "Hash of data verified" in line:
            verified += 1
    rc = proc.wait()
    ok = rc == 0 and verified >= len(m["images"])
    log(f"flash {'OK' if ok else 'FAILED'}: exit={rc} verified_images={verified}/{len(m['images'])}")
    return ok


def backup_nvs():
    """Copy the stick's NVS partition to a file.

    NVS is what makes the stick *this* border router: the Thread dataset it
    rejoins with and the prefix it advertises.  Everything else on the flash is
    the firmware, which this add-on already carries.  Reading it needs the
    serial port, so the pump has to stand aside for the moment it takes — a
    24 KB partition reads in well under a second.  (A whole-flash read does not
    work over USB-Serial/JTAG: measured, 4 MB aborts with "Packet content
    transfer stopped", while this one is instant.)
    """
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(BACKUP_DIR, f"nvs-{stamp}.bin")
    # No --chip: this reads a raw flash region, which needs the chip detected,
    # not asserted.  Naming one turns a settings file into something that can
    # only be read back by the same kind of chip it came from — and esptool
    # refuses outright when the two differ, which is what a replacement stick
    # of another family runs into.
    cmd = [sys.executable, "-m", "esptool",
           "--port", ENV["device"], "--before", "default-reset",
           "--after", "hard-reset", "read-flash", "0x9000", "0x6000", path]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode == 0 and os.path.exists(path) and os.path.getsize(path) == 0x6000:
        log(f"saved the stick's network settings to {os.path.basename(path)}")
        return os.path.basename(path)
    log(f"could not read the network settings: {(proc.stderr or proc.stdout)[:150]}")
    try:
        os.unlink(path)
    except OSError:
        pass
    return ""


def restore_nvs(name):
    """Write a saved NVS image back onto the stick.

    This is what the saving is for: a stick that died is replaced, its network
    settings are written onto the new one, and the Thread network carries on
    with the same credentials — the devices in it never notice.
    """
    path = os.path.join(BACKUP_DIR, os.path.basename(name))
    if not os.path.exists(path) or os.path.getsize(path) != 0x6000:
        log(f"cannot restore {name}: not a 24 KB settings file")
        return "no such backup"
    # No --chip, for the reason given in backup_nvs: the settings are the same
    # bytes whatever carries them, and asserting a chip here is what stops a
    # network from moving to a replacement stick of a different family.
    cmd = [sys.executable, "-m", "esptool",
           "--port", ENV["device"], "--before", "default-reset",
           "--after", "hard-reset", "write-flash", "0x9000", path]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    ok = proc.returncode == 0 and "Hash of data verified" in proc.stdout
    log(f"restored the network settings from {os.path.basename(path)}: "
        f"{'OK' if ok else 'FAILED'}")
    if not ok:
        log("    " + ((proc.stderr or proc.stdout).strip().splitlines() or ["no output"])[-1][:160])
    return "OK" if ok else "FAILED"


# --------------------------------------------------------------------------- the one automatic upgrade

# 0.1.62 is the first firmware with REST API 2.0.0, whose names Home Assistant
# 2026.5 and newer (python-otbr-api 2.10) writes datasets with.  On 0.1.61 a
# channel change from such a Home Assistant does not take effect and leaves a
# pending dataset behind that never does -- measured, see repair_stuck_pending().
AUTO_UPGRADE_BELOW = (0, 1, 62)
# The C5 is left out: its build of 0.1.62 has not run on hardware.
AUTO_UPGRADE_CHIPS = ("esp32c6",)
AUTO_UPGRADE_TAG = "automatic upgrade"


def fw_tuple(text):
    """(major, minor, build) of a version such as '0.1.61', or None."""
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:3]) if len(nums) >= 3 else None


def auto_upgrade(info, m):
    """The one case in which `auto` replaces a THBR that is running.

    Returns the reason to flash, or None.  Only under the Supervisor, which
    installs this release on Home Assistant 2026.5 or newer and on nothing
    older: under plain Docker nothing tells which Home Assistant this is.
    Once only: an attempt that failed is remembered for this stick and not
    repeated unasked -- a stick that cannot be flashed must not cost the mesh
    a minute at every start.
    """
    have, want = fw_tuple(info.get("fw")), fw_tuple(m.get("fw"))
    if have is None or want is None or have >= AUTO_UPGRADE_BELOW or want < AUTO_UPGRADE_BELOW:
        return None
    why = (f"THBR {info.get('fw')} is older than 0.1.62, the first firmware with the "
           f"REST API names that Home Assistant 2026.5 and newer writes datasets with")
    chip = normalise_chip(info.get("chip") or "")
    if chip not in AUTO_UPGRADE_CHIPS:
        log(f"{why}.  On an {chip or 'unknown chip'} the add-on does not replace it by "
            f"itself; the update button on the add-on's page does, when you choose to.")
        return None
    if not os.environ.get("SUPERVISOR_TOKEN"):
        log(f"{why}.  Without a Home Assistant Supervisor nothing tells which Home "
            f"Assistant runs here, and this release needs 2026.5 or newer, so the stick "
            f"is not replaced by itself: use the update button on the web page, or set "
            f"THBR_FLASH=upgrade.")
        return None
    try:
        with open(AUTO_UPGRADE_FILE) as fh:
            last = json.load(fh)
    except (OSError, ValueError):
        last = {}
    if not isinstance(last, dict):
        last = {}
    if last.get("mac") == info.get("mac") and last.get("to") == m["fw"] and last.get("ok") is False:
        log(f"the automatic upgrade to {m['fw']} failed at {last.get('at')} and is not "
            f"tried again by itself.  Use the update button on the add-on's page.")
        return None
    return f"{AUTO_UPGRADE_TAG}: {why}"


def note_auto_upgrade(info, m, ok):
    """Remember how the automatic upgrade of this stick went."""
    rec = {"mac": info.get("mac"), "from": info.get("fw"), "to": m["fw"], "ok": bool(ok),
           "at": time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime())}
    try:
        os.makedirs(os.path.dirname(AUTO_UPGRADE_FILE), exist_ok=True)
        with open(AUTO_UPGRADE_FILE + ".tmp", "w") as fh:
            json.dump(rec, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(AUTO_UPGRADE_FILE + ".tmp", AUTO_UPGRADE_FILE)
    except OSError as e:
        log(f"could not remember the automatic upgrade ({e})")


def decide(kind, info, m):
    """Return a reason string when the policy says flash, else None."""
    pol = ENV["policy"]
    if pol == "never":
        return None
    if kind == "thbr":
        if info.get("chip") and info["chip"] != m["chip"]:
            log(f"installed firmware is for {info['chip']}, bundle is for {m['chip']} — not flashing")
            return None
        if pol == "upgrade" and info.get("fw") != m["fw"]:
            return f"installed {info.get('fw')} != bundled {m['fw']}"
        return auto_upgrade(info, m)
    if kind == "rest":
        if pol == "upgrade":
            return "border-router REST without THBR info API (older THBR or foreign OTBR)"
        log("a border-router REST API answers on port 80 but no THBR info API: "
            "older THBR build or foreign OTBR firmware.  Left alone; "
            "set THBR_FLASH=upgrade or run `thbrctl flash` to replace it.")
        return None
    # nothing answers
    return "stick answers nothing through the backbone"


def flash_cycle(pump, m, reason, force=False):
    log("flash: " + reason)
    stop_pump(pump)
    time.sleep(1.0)
    ok = flash(m, force)
    time.sleep(2.0)                      # re-enumeration after hard-reset
    wait_for_device(ENV["device"], 30)
    pump = start_pump()
    kind, info = wait_probe(ENV["probe_timeout"] + 30, pump)
    if kind == "thbr":
        send_rs()
    if kind == "thbr":
        log(f"stick answers: THBR {info.get('fw')} ({info.get('build')})")
    else:
        log(f"after flashing the stick still answers '{kind}' — check the device and docker logs")
    return pump, ok and kind == "thbr"


# --------------------------------------------------------------------------- commands

_ble_absent_logged = False


def sync_ble_proxy():
    """Tell the stick where to offer its radio, or that nobody here wants it.

    The stick can lend its Bluetooth to a Matter server, and until firmware
    0.1.45 where it dialled was compiled in: a host with its own adapter could
    not turn the offer off, so the firmware called a port nobody served, once a
    minute, forever.  Now it is a setting on the stick, and THBR_MATTER_ADDR
    decides it -- one option for both ends, because a forwarder that is off and
    a stick that keeps dialling is a combination nobody wants on purpose.

    Written only when it differs, and never applied by restarting the stick:
    the border router decides when it restarts, not a setting.

    Returns True once there is nothing left to do, so the caller can stop.
    """
    host_ip = ENV["host_addr"].split("/")[0]
    # The forwarder refuses a target that is not host:port and switches itself
    # off.  This has to agree with it: a typo used to leave the forwarder off
    # AND the stick dialling, which is the exact symptom the setting exists to
    # remove.
    target = ENV["matter_addr"].strip()
    host, _, port = target.rpartition(":")
    usable = bool(target) and bool(host) and port.isdigit()
    if target and not usable:
        log(f"THBR_MATTER_ADDR={target} is not host:port — telling the stick "
            f"not to offer its radio either")
    want = f"ws://{host_ip}:{ENV['matter_port']}/ble" if usable else ""
    url = f"http://{ENV['stick']}:{ENV['info_port']}/ble_proxy"
    try:
        cur = http_json(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            # Firmware older than 0.1.46 has no such endpoint.  Say so once and
            # keep asking: the firmware under this container is not a constant,
            # and the moment it stops being one is a flash — which is this
            # container's job.  Giving up here for good is how the first
            # upgrade to 0.1.46 left a stick still dialling: the check ran
            # twenty-five seconds before the flash, found no endpoint, and was
            # never asked again.
            global _ble_absent_logged
            if not _ble_absent_logged:
                log("this firmware has no BLE proxy setting — will ask again "
                    "after it changes")
                _ble_absent_logged = True
            return False
        return False
    except (urllib.error.URLError, OSError, ValueError):
        return False

    if cur.get("uri") == want:
        return True

    body = json.dumps({"uri": want}).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
    except (urllib.error.URLError, OSError) as e:
        log(f"could not set the stick's BLE proxy endpoint ({e})")
        return False

    had = cur.get("uri") or "nothing"
    if want:
        log(f"stick will offer its Bluetooth radio at {want} (was: {had})")
    else:
        log(f"stick told to keep its Bluetooth radio to itself (was: {had})")
    log("    takes effect when the stick restarts — the web interface has a "
        "button for it, or POST /reboot on the info API")
    return True


# --------------------------------------------------------------------------- a pending dataset that never takes effect

# MeshCoP TLV types, by number.
TLV_NETWORK_NAME = 3
TLV_NETWORK_KEY = 5
TLV_ACTIVE_TIMESTAMP = 14
TLV_PENDING_TIMESTAMP = 51
TLV_DELAY_TIMER = 52
TLV_NAMES = {0: "channel", 1: "PAN ID", 2: "extended PAN ID", 3: "network name",
             4: "PSKc", 5: "network key", 7: "mesh-local prefix",
             12: "security policy", 53: "channel mask", 74: "wake-up channel"}
PENDING_REPAIR_DELAY_MS = 30000
# When to try next; the network a replacement that was sent should leave
# behind (a hash per TLV, no values), and the active timestamp it carries.
_PENDING = {"next": 0.0, "expect": None, "ts": 0}


def forget_pending_repair():
    """The stick's network was changed on purpose (restore, flash): judge it afresh."""
    _PENDING.update(next=0.0, expect=None, ts=0)


def _stick_text(method, path, body=None, timeout=10.0):
    """(status, body) of a REST call to the stick in plain text; (0, '') without an answer."""
    headers = {"Accept": "text/plain"}
    if body is not None:
        headers["Content-Type"] = "text/plain"
    req = urllib.request.Request(f"http://{ENV['stick']}{path}", data=body, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode(errors="replace").strip()
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return 0, ""


def parse_tlvs(text):
    """A dataset in hex as a list of (type, value), or None when it is not one."""
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        return None
    out, i = [], 0
    while i < len(raw):
        if i + 2 > len(raw):
            return None
        t, n = raw[i], raw[i + 1]
        i += 2
        if n == 0xFF:                       # extended length
            if i + 2 > len(raw):
                return None
            n = int.from_bytes(raw[i:i + 2], "big")
            i += 2
        if i + n > len(raw):
            return None
        out.append((t, raw[i:i + n]))
        i += n
    return out


def encode_tlvs(tlvs):
    out = bytearray()
    for t, value in tlvs:
        if len(value) < 0xFF:
            out += bytes([t, len(value)])
        else:
            out += bytes([t, 0xFF]) + len(value).to_bytes(2, "big")
        out += value
    return out.hex()


def network_fields(tlvs):
    """What makes a dataset this network: a hash per TLV, timestamps and delay left out."""
    skip = (TLV_ACTIVE_TIMESTAMP, TLV_PENDING_TIMESTAMP, TLV_DELAY_TIMER)
    return {t: hashlib.sha256(value).hexdigest() for t, value in tlvs if t not in skip}


def _seconds(value):
    """The seconds of a MeshCoP timestamp."""
    return int.from_bytes(value[:6], "big")


def repair_stuck_pending():
    """Replace a pending dataset that never takes effect with the network in use.

    0.1.62 is the first firmware with REST API 2.0.0, and Home Assistant 2026.5
    and newer (python-otbr-api 2.10) writes datasets with its names.  Firmware
    0.1.61, asked by such a Home Assistant to change the channel, keeps the
    channel and stores a freshly invented network as the pending dataset --
    another network key, another PAN, no pending timestamp, no delay timer --
    and answers the first such request with 201, so Home Assistant reports
    success.  Measured with python-otbr-api 2.10 and 3.1.  Without a delay
    timer OpenThread never applies it, but it stays, also through the upgrade
    to 0.1.62, and while it is there Home Assistant 2026.10 and newer
    (python-otbr-api 3.0) refuses every further channel change.  Nor is it
    safe to keep: once a delay timer runs out, OpenThread puts a pending
    dataset with another network key in place of the active one even when
    its active timestamp is older, so a later write that gave it a delay
    without replacing the key would move the stick onto that invented
    network.  That last part is read from OpenThread's code
    (dataset_manager.cpp), not seen happen.

    The missing delay timer is the mark: such a dataset can never take effect,
    so replacing it takes nothing away.  The replacement is the active dataset,
    all of it, with the active timestamp one higher, a pending timestamp and a
    delay of 30 s, sent as hex TLVs.  Both firmware versions lay it over the
    pending dataset they hold -- 0.1.61 stores the result itself, 0.1.62 sends
    it to the leader -- so every field the active dataset carries is replaced,
    and one it lacks keeps the stuck dataset's value.  Measured on both: about
    30 s later the active dataset was the one before in everything but its
    timestamp, and no pending dataset was left.  The next look checks the same,
    and names any field that differs.
    """
    st, text = _stick_text("GET", "/node/dataset/pending")
    if st == 204 and _PENDING["expect"] is not None:
        sa, ta = _stick_text("GET", "/node/dataset/active")
        active = parse_tlvs(ta) if sa == 200 and ta else None
        if not active:
            return                          # look again next time
        now, expect = network_fields(active), _PENDING["expect"]
        stamp = dict(active).get(TLV_ACTIVE_TIMESTAMP)
        took = stamp is not None and _seconds(stamp) >= _PENDING["ts"]
        _PENDING["expect"] = None
        differ = sorted(t for t in set(now) | set(expect) if now.get(t) != expect.get(t))
        head = ("the replacement has taken effect: no pending dataset is left" if took else
                "no pending dataset is left, but the active timestamp did not advance")
        if not differ:
            log(f"{head}, and the network is the one it was")
        else:
            log(f"{head}, and the network now differs from the one before in: "
                + ", ".join(TLV_NAMES.get(t, f"TLV {t}") for t in differ))
        return
    if st != 200 or not text:
        return
    pending = parse_tlvs(text)
    if not pending or any(t == TLV_DELAY_TIMER for t, _ in pending):
        return                              # unreadable, or one on its way
    if time.time() < _PENDING["next"]:
        return
    # Only on a THBR: a border router the add-on would not flash, it does not
    # write datasets to either.
    try:
        info = http_json(f"http://{ENV['stick']}:{ENV['info_port']}/version")
        role = str(http_json(f"http://{ENV['stick']}/node/state", timeout=5.0)).lower()
    except (urllib.error.URLError, OSError, ValueError):
        return
    if not isinstance(info, dict) or info.get("product") != "THBR":
        return
    if role not in ("child", "router", "leader"):
        return                              # not attached yet: look again later
    st, atext = _stick_text("GET", "/node/dataset/active")
    active = parse_tlvs(atext) if st == 200 and atext else None
    if not active or not any(t == TLV_ACTIVE_TIMESTAMP for t, _ in active):
        return
    stuck, current = dict(pending), dict(active)
    name = "".join(c if c.isprintable() else "?" for c in
                   stuck.get(TLV_NETWORK_NAME, b"").decode(errors="replace"))[:32]
    other_key = stuck.get(TLV_NETWORK_KEY) != current.get(TLV_NETWORK_KEY)
    tlvs, new_ts = [], 0
    for t, value in active:
        if t in (TLV_PENDING_TIMESTAMP, TLV_DELAY_TIMER):
            continue
        if t == TLV_ACTIVE_TIMESTAMP:
            new_ts = _seconds(value) + 1
            value = new_ts.to_bytes(6, "big") + value[6:]
        tlvs.append((t, value))
    # The leader takes a pending dataset only with a newer pending timestamp
    # than the one it holds, if it holds one at all.
    stuck_ts = _seconds(stuck[TLV_PENDING_TIMESTAMP]) if TLV_PENDING_TIMESTAMP in stuck else 0
    pending_ts = max(int(time.time()), stuck_ts + 1)
    tlvs.append((TLV_PENDING_TIMESTAMP, pending_ts.to_bytes(6, "big") + b"\x00\x00"))
    tlvs.append((TLV_DELAY_TIMER, PENDING_REPAIR_DELAY_MS.to_bytes(4, "big")))
    # Home Assistant may have put a pending dataset of its own in place while
    # this looked, and the write would lay the network in use over it -- undoing
    # the change it carries.  Look once more, as close to the write as it gets.
    st, again = _stick_text("GET", "/node/dataset/pending")
    if st != 200 or again.lower() != text.lower():
        return
    _PENDING["next"] = time.time() + 3600    # one attempt an hour, whatever comes of it
    log(f"the stick holds a pending dataset that never takes effect: network "
        f"'{name}'{', another network key' if other_key else ''}, no delay timer")
    log("    A channel change from Home Assistant 2026.5 or newer leaves one behind on "
        "firmware 0.1.61, and Home Assistant 2026.10 and newer refuses every further "
        "channel change while it is there.")
    # Up to 40 s when the leader does not answer: 0.1.62 waits 30 s for it.  The
    # loop stands still meanwhile, as it does for a mesh check.
    st, _ = _stick_text("PUT", "/node/dataset/pending", encode_tlvs(tlvs).encode(), timeout=40.0)
    if st not in (200, 201):
        log(f"    could not replace it (HTTP {st or 'no answer'}); next try in an hour")
        return
    _PENDING["expect"], _PENDING["ts"] = network_fields(tlvs), new_ts
    log(f"    replaced it with the network in use; that takes effect in about "
        f"{PENDING_REPAIR_DELAY_MS // 1000} s, and the next look checks it.")
    fw = info.get("fw")
    if fw_tuple(fw) is not None and fw_tuple(fw) < AUTO_UPGRADE_BELOW:
        log(f"    The channel has not changed, and on firmware {fw} a change from Home "
            f"Assistant 2026.5 or newer does not take effect: update the stick first "
            f"(the update button on the add-on's page).")
    else:
        log("    The channel has not changed: change it again if that was meant.")


def check_identity():
    """Notice when the stick comes up on a different Thread network than before.

    Since firmware 0.1.44 a stick with no network in storage generates a random
    one.  That is the right behaviour once, and a disaster repeated: OpenThread
    reports success on storing the dataset even when the write did not stick --
    the function that writes it, DatasetManager::SaveLocal(), has no way to
    report failure -- so a stick whose settings storage is full or failing runs
    perfectly until it reboots, and then comes up on a NEW random network with
    every paired device left behind.  The firmware cannot see this; a note on
    disk from the previous run can.

    The same check catches the other quiet way to lose a network: an
    `esptool erase-flash` that somebody meant as a firmware refresh.

    Returns True once it has an answer to remember, so the caller can stop
    asking every minute.
    """
    try:
        node = http_json(f"http://{ENV['stick']}/node", timeout=5.0)
    except (urllib.error.URLError, OSError, ValueError):
        return False                    # border router not up yet
    # Firmware 0.1.62 on answers in ot-br-posix's lower camel case (REST API
    # 2.0.0), older firmware with capitalised names -- and the add-on meets
    # both: before it has flashed, and with flash: never.  Reading only one
    # spelling would not fail, it would fall silent: no extpanid, no check.
    now = {"extpanid": node.get("extPanId") or node.get("ExtPanId"),
           "name": node.get("networkName") or node.get("NetworkName")}
    if not now["extpanid"]:
        return False

    seen = None
    try:
        with open(IDENTITY_FILE) as fh:
            seen = json.load(fh)
    except (OSError, ValueError):
        pass

    if seen and seen.get("extpanid") == now["extpanid"]:
        return True

    if seen:
        log(f"this stick is on a DIFFERENT Thread network than last time: "
            f"{seen.get('name')} ({seen.get('extpanid')}) is now "
            f"{now['name']} ({now['extpanid']})")
        log("    Adopted another network, or erased the stick on purpose?  Then "
            "this is expected, and devices paired on the old network are gone.")
        log("    Did neither?  Then its settings storage is not keeping the "
            "network across reboots and this will repeat on the next one.  "
            "Restore the saved network data onto a different stick.")
        now["previous"] = seen.get("extpanid")
    else:
        log(f"remembering this stick's network: {now['name']} ({now['extpanid']})")

    try:
        os.makedirs(os.path.dirname(IDENTITY_FILE), exist_ok=True)
        with open(IDENTITY_FILE + ".tmp", "w") as fh:
            json.dump(now, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(IDENTITY_FILE + ".tmp", IDENTITY_FILE)
    except OSError as e:
        log(f"could not remember the network ({e}) — the check is off until this works")
    return True


# --------------------------------------------------------------------------- Home Assistant's adapters

HA_NOTICE_ID = "thbr_network_adapter"
HA_NOTICE_TITLE = "THBR: restart Home Assistant"
# A request to restart that could not be posted yet, and how many rounds in a
# row Home Assistant's API has not answered.  See sync_ha_adapters().
_HA = {"pending": None, "failures": 0}


class CoreRefused(Exception):
    """The Supervisor would not let this add-on through to Home Assistant."""


class CoreSocket:
    """Home Assistant's WebSocket API, reached through the Supervisor.

    Standard library only, like the rest of this file: the handshake, masked
    text frames out, text frames in, pings answered.  Enough for the handful of
    request/answer calls made here, and nothing more is attempted.

    The Supervisor lets an add-on through only with homeassistant_api in its
    manifest, and towards Core it speaks as its own user, an administrator —
    which is what network/configure requires.  Measured on Home Assistant OS
    with an add-on that had that one permission and no access to the
    Supervisor's own API.

    The timeout is short on purpose: this runs in the loop that also keeps the
    stick's neighbour entry alive, and Home Assistant answers these calls in
    milliseconds when it answers at all.
    """

    def __init__(self, token, host="supervisor", port=80,
                 path="/core/websocket", timeout=5.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.buf = b""
        self.queue = []
        self.next_id = 1
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
                               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                               f"Sec-WebSocket-Key: {key}\r\n"
                               "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            while b"\r\n\r\n" not in self.buf:
                self._more()
            head, _, self.buf = self.buf.partition(b"\r\n\r\n")
            status = head.split(b"\r\n", 1)[0].decode("latin-1")
            # 502 while Home Assistant is not running: the caller tries later.
            if " 101 " not in status:
                raise OSError(f"no websocket from the Supervisor: {status}")
            self.recv()                                     # auth_required
            self.send({"type": "auth", "access_token": token})
            answer = self.recv()
            if answer.get("type") != "auth_ok":
                raise CoreRefused(answer.get("message") or answer.get("type"))
        except BaseException:
            self.sock.close()
            raise

    def _more(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise OSError("the Supervisor closed the connection")
        self.buf += chunk

    def _take(self, n):
        while len(self.buf) < n:
            self._more()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        """The next message, always a dict.

        Core sends several messages as one JSON array when a connection asked
        it to.  The Supervisor's connection does not ask today, and its proxy
        passes Core's text through unchanged — so a change on that side would
        arrive here as a list.  Those are handed out one at a time.
        """
        if self.queue:
            return self.queue.pop(0)
        parts = []
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            mask = self._take(4) if b1 & 0x80 else None
            data = self._take(n)
            if mask:
                data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
            op = b0 & 0x0F
            if op == 0x8:
                raise OSError("Home Assistant closed the connection")
            if op == 0x9:
                self._send(0xA, data)
            elif op in (0x0, 0x1):
                parts.append(data)
                if not b0 & 0x80:
                    continue
                msg = json.loads(b"".join(parts).decode())
                parts = []
                if isinstance(msg, dict):
                    return msg
                if isinstance(msg, list):
                    self.queue.extend(m for m in msg if isinstance(m, dict))
                    if self.queue:
                        return self.queue.pop(0)

    def _send(self, op, data):
        mask, n = os.urandom(4), len(data)
        if n < 126:
            head = struct.pack(">BB", 0x80 | op, 0x80 | n)
        elif n < 0x10000:
            head = struct.pack(">BBH", 0x80 | op, 0x80 | 126, n)
        else:
            head = struct.pack(">BBQ", 0x80 | op, 0x80 | 127, n)
        self.sock.sendall(head + mask
                          + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def send(self, msg):
        self._send(0x1, json.dumps(msg).encode())

    def call(self, msg):
        """One command, its result; RuntimeError when Core refuses it."""
        i, self.next_id = self.next_id, self.next_id + 1
        self.send(dict(msg, id=i))
        while True:
            answer = self.recv()
            if answer.get("id") == i and answer.get("type") == "result":
                if answer.get("success"):
                    return answer.get("result")
                err = answer.get("error") or {}
                raise RuntimeError(f"{msg['type']}: "
                                   f"{err.get('message') or err.get('code')}")

    def close(self):
        try:
            self._send(0x8, b"")
        except OSError:
            pass
        self.sock.close()


def plan_ha_adapters(net, tap):
    """What Home Assistant's adapter setting needs, from its `network` answer.

    Returns one of
      ("listening", None)  the tap is among the adapters Home Assistant uses,
                           on its list or picked by itself
      ("restart", None)    on the list, but Home Assistant came up before the
                           tap existed: it enumerates adapters once, at start
      ("set", names)       the list to write
      ("unsure", None)     the list needs the tap, but there is no adapter in
                           use that could be kept beside it

    Never removes a name.  An empty list means "automatic", and a list switches
    that off — so a list written here has to carry what the automatic choice
    uses, or the LAN loses discovery the moment the tap gains it.
    """
    configured = list(net.get("configured_adapters") or [])
    adapters = net.get("adapters") or []
    present = {a.get("name") for a in adapters}
    others = [n for n in configured if n != tap]
    if any(n in present for n in others):
        if tap not in configured:
            return "set", others + [tap]
        return ("listening", None) if tap in present else ("restart", None)
    # No adapter on the list exists besides the tap: the list is empty, names
    # only interfaces that are gone (renamed or removed), or names the tap
    # alone.  In the first two cases Home Assistant picks adapters itself, and
    # without a default route it picks every one with an outside address —
    # the tap among them, which it then listens on already.
    if not any(n in present for n in configured) and any(
            a.get("name") == tap and a.get("auto") for a in adapters):
        return "listening", None
    # Otherwise what to write is the automatic choice plus the tap: with the
    # tap alone on the list, Home Assistant uses the tap and nothing else.
    auto = [a["name"] for a in adapters if a.get("auto") and a.get("name") != tap]
    if not auto:
        return "unsure", None
    return "set", others + auto + [tap]


def _ha_ask_restart(ws, message):
    """Post the request to restart.  A refusal is logged, a lost connection raised."""
    try:
        ws.call({"type": "call_service", "domain": "persistent_notification",
                 "service": "create",
                 "service_data": {"notification_id": HA_NOTICE_ID,
                                  "title": HA_NOTICE_TITLE, "message": message}})
    except RuntimeError as e:
        log(f"could not post the notification ({e})")
    _HA["pending"] = None


def _ha_round(ws, tap):
    """One look at Home Assistant's adapters, and whatever it calls for."""
    if _HA["pending"]:
        # The list went in last time, the request to restart did not get out —
        # and a fresh look would find the list right and ask for nothing.
        _ha_ask_restart(ws, _HA["pending"])
        return True
    net = ws.call({"type": "network"})
    verdict, names = plan_ha_adapters(net, tap)
    if verdict == "listening":
        # The list being right is not the same as Home Assistant listening: it
        # takes adapters up only when it starts, and nothing here sees when
        # that was — except our own request to restart.  Notifications live in
        # memory, so while it is still up Home Assistant has not restarted.
        try:
            notes = ws.call({"type": "persistent_notification/get"}) or []
        except RuntimeError:
            notes = []
        if any(isinstance(n, dict) and n.get("notification_id") == HA_NOTICE_ID
               for n in notes):
            log(f"{tap} is among Home Assistant's network adapters, but Home "
                "Assistant has not restarted since that was set")
            log("    restart Home Assistant once — until then it does not "
                "discover the border router")
        else:
            log(f"{tap} is among Home Assistant's network adapters")
        return True
    if verdict == "unsure":
        log(f"{tap} is not among Home Assistant's network adapters, and it uses "
            "none this add-on could keep beside it — changing nothing.  Put "
            f"{tap} on the list together with your LAN adapter, with the "
            "WebSocket command network/configure; the settings page does not "
            "offer it on Home Assistant OS.")
        return True
    if verdict == "set":
        was = ", ".join(net.get("configured_adapters") or []) or "automatic"
        ws.call({"type": "network/configure",
                 "config": {"configured_adapters": names}})
        log(f"Home Assistant's network adapters set to {', '.join(names)} "
            f"(was: {was})")
        message = (
            f"The THBR add-on has set Home Assistant's network adapters to "
            f"{', '.join(f'`{n}`' for n in names)} (before: {was}), so that "
            f"it can discover the Thread border router on `{tap}`. Home "
            "Assistant takes up network adapters only when it starts: "
            "restart it once to finish.\n\n"
            f"On Home Assistant OS the Network settings page does not list "
            f"`{tap}`; the add-on set it through Home Assistant's API.")
    else:
        log(f"{tap} is among Home Assistant's network adapters, but Home "
            "Assistant started before it existed and does not listen on it")
        message = (
            f"Home Assistant started before the THBR add-on had created "
            f"`{tap}`, so it does not listen there and does not discover the "
            "Thread border router. Restart Home Assistant once to finish.")
    log("    restart Home Assistant once — until then it does not discover "
        "the border router")
    _HA["pending"] = message
    _ha_ask_restart(ws, message)
    return True


def sync_ha_adapters():
    """See that Home Assistant listens on the tap, and ask for a restart if not.

    Home Assistant answers mDNS only on the network adapters its settings name,
    and binds them once, when it starts.  Without the tap among them it never
    hears the border router announce itself: the Thread panel stays empty and
    nothing anywhere looks like an error.  On Home Assistant OS the settings
    page cannot help — it offers only the interfaces NetworkManager manages,
    and a tap is not one of them (issue #2).  So under the Supervisor this sets
    the list through Core's API, and asks for the one restart that makes it
    count.  Restarting Home Assistant is the user's decision, not an add-on's.

    Without a Supervisor there is no token, and nothing to do here: Home
    Assistant in a container of its own offers the tap on its settings page.

    Returns True once there is nothing left to do, so the caller can stop.
    """
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return True
    tap = ENV["tap"]
    ws = None
    try:
        ws = CoreSocket(token)
        done = _ha_round(ws, tap)
        _HA["failures"] = 0
        return done
    except CoreRefused as e:
        log(f"Home Assistant's API refused this add-on ({e}) — {tap} has to go "
            "on its network adapter list another way, with the WebSocket "
            "command network/configure; the settings page does not offer it on "
            "Home Assistant OS")
        return True
    except RuntimeError as e:
        log(f"could not read or set Home Assistant's network adapters ({e})")
        return True
    except (OSError, ValueError) as e:
        # Home Assistant not up yet — at boot the add-on starts first — or the
        # connection dropped.  Ask again in a minute, and say so once should
        # that go on; otherwise the log would simply have no line about it.
        _HA["failures"] += 1
        if _HA["failures"] == 10:
            log(f"Home Assistant's API has not answered for ten minutes ({e}) — "
                "still asking once a minute")
        return False
    except Exception as e:
        # This shares a loop with the care of the stick; whatever goes wrong
        # here must not take that down with it.
        log(f"checking Home Assistant's network adapters failed ({e!r}) — not "
            "trying again until the add-on restarts")
        return True
    finally:
        if ws is not None:
            ws.close()


def cmd_run():
    if not ENV["device"]:
        wait_for_configuration()
    if ENV["policy"] not in ("auto", "upgrade", "never"):
        raise SystemExit(f"THBR_FLASH={ENV['policy']} is not one of auto|upgrade|never")
    m = load_manifest()
    log(f"THBR {ENV['release'] or 'dev'}; bundled firmware {bundle_summary()}; "
        f"policy {ENV['policy']}")
    adopt_port()
    os.makedirs(RUN_DIR, exist_ok=True)
    for f in (REQ_FILE, RES_FILE):
        if os.path.exists(f):
            os.unlink(f)
    with open(PID_FILE, "w") as fh:
        fh.write(str(os.getpid()))

    threading.Thread(target=log_relay, daemon=True).start()
    threading.Thread(target=matter_relay, daemon=True).start()

    # The web face, served through Home Assistant's ingress.
    try:
        webui.CTX.update(backup_req=BACKUP_REQ, backup_res=BACKUP_RES,
                         backup_dir=BACKUP_DIR, restore_req=RESTORE_REQ,
                         restore_res=RESTORE_RES)
        # Under the Supervisor the page is reached through ingress, which
        # authenticates; the raw port is on every host interface only because
        # the pump needs the host's network namespace, and nothing but ingress
        # has business there.  A web_allow list widens that.  Without a
        # Supervisor there is no ingress and the port is the only way in, so it
        # stays open — and says so.
        allow = webui.effective_allow(ENV["web_allow"],
                                      bool(os.environ.get("SUPERVISOR_TOKEN")))
        webui.start(ENV, REQ_FILE, RES_FILE, LOG_MIRROR, m["fw"], WEB_PORT, allow,
                    ENV["release"])
        who = webui.describe_allow(webui.CTX.get("allow"))
        if who is None:
            log(f"web interface on port {WEB_PORT}, reachable from anywhere this "
                "host is.  It can flash the stick and hand out the Thread "
                "credentials, so put it behind something or set THBR_WEB_ALLOW "
                "to a network you trust.")
        elif who == "Home Assistant ingress":
            log(f"web interface on port {WEB_PORT} (Home Assistant ingress; "
                f"other sources refused)")
        else:
            # A list: under plain Docker there is no ingress, so do not claim
            # one; under the Supervisor the list comes on top of it.
            log(f"web interface on port {WEB_PORT}, reachable only from {who}")
    except OSError as e:
        log(f"could not start the web interface on port {WEB_PORT}: {e}")

    if not wait_for_device(ENV["device"], 60):
        log(f"{ENV['device']} did not appear — is the stick plugged in and /dev mapped?")
    pump = start_pump()
    after_pump_start()
    kind, info = wait_probe(ENV["probe_timeout"], pump)
    if kind == "thbr":
        log(f"stick answers: THBR {info.get('fw')} ({info.get('build')})")
        # Now that the chip is known, work from its bundle.  Until here any of
        # them would do; from here the wrong one would refuse the stick as the
        # wrong chip and quietly decline to flash it.
        if info.get("chip"):
            alt = bundle_chips().get(normalise_chip(info["chip"]))
            if alt is not None:
                m = alt
    elif kind == "rest":
        log("stick answers on port 80 only (no THBR info API)")
    else:
        log(f"no answer from {ENV['stick']} within {ENV['probe_timeout']:.0f}s")

    reason = None
    if pump.poll() is None:
        reason = decide(kind, info, m)
    elif kind == "none":
        log("pump exited — not flashing on a dead link (wrong THBR_DEVICE?)")
    if reason:
        pump, ok = flash_cycle(pump, m, reason)
        if reason.startswith(AUTO_UPGRADE_TAG):
            note_auto_upgrade(info, m, ok)

    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    last_status = time.time()
    last_check = time.time()
    last_probe = time.time()
    last_identity = time.time() - 55        # first look shortly after start
    identity_seen = False
    last_ble = time.time() - 55
    ble_synced = False
    last_ha = time.time() - 55
    ha_synced = False
    silent = 0
    # First reachability report soon after start, then every five minutes.
    last_check_reach = time.time() - 240
    unreachable = 0
    last_keepalive = 0.0
    last_pending = time.time() - 240      # first look a minute after start
    while not stopping:
        time.sleep(1.0)
        if pump.poll() is not None:
            log(f"pump exited (rc={pump.returncode}) — restarting in 3s")
            time.sleep(3.0)
            wait_for_device(ENV["device"], 60)
            pump = start_pump()
            after_pump_start()
        if os.path.exists(RESTORE_REQ):
            with open(RESTORE_REQ) as fh:
                wanted = fh.read().strip()
            os.unlink(RESTORE_REQ)
            stop_pump(pump)
            time.sleep(1.0)
            result = restore_nvs(wanted)
            time.sleep(2.0)
            wait_for_device(ENV["device"], 60)
            pump = start_pump()
            after_pump_start()
            # A restore writes the whole partition: the network is deliberately
            # a different one now, and the BLE setting came with it.  Both
            # checks have to look again, and check_identity() should report the
            # change while the restore is still the obvious reason for it.
            identity_seen = False
            ble_synced = False
            forget_pending_repair()
            with open(RESTORE_RES + ".tmp", "w") as fh:
                fh.write(result)
            os.replace(RESTORE_RES + ".tmp", RESTORE_RES)
        if os.path.exists(BACKUP_REQ):
            os.unlink(BACKUP_REQ)
            stop_pump(pump)
            time.sleep(1.0)
            name = backup_nvs()
            time.sleep(1.0)
            wait_for_device(ENV["device"], 30)
            pump = start_pump()
            after_pump_start()
            with open(BACKUP_RES + ".tmp", "w") as fh:
                fh.write(name)
            os.replace(BACKUP_RES + ".tmp", BACKUP_RES)
        if os.path.exists(REQ_FILE):
            with open(REQ_FILE) as fh:
                force = fh.read().strip() == "force"
            os.unlink(REQ_FILE)
            kind, info = probe()
            if not force and kind == "thbr" and info.get("fw") == m["fw"]:
                result = f"installed firmware is already {m['fw']} — use --force to reflash"
            else:
                pump, ok = flash_cycle(pump, m, "requested" + (" (forced)" if force else ""), force)
                result = "OK" if ok else "FAILED"
                # The firmware just changed underneath both checks: ask again.
                identity_seen = False
                ble_synced = False
                forget_pending_repair()
            with open(RES_FILE + ".tmp", "w") as fh:
                fh.write(result)
            os.replace(RES_FILE + ".tmp", RES_FILE)
        # Second line of defence: the pump can be alive and still be talking to
        # a descriptor that died with the port.  If the stick stays silent while
        # the pump reports no trouble, restart the link rather than sit in a
        # state that looks healthy from the outside.
        if time.time() - last_probe >= 60:
            last_probe = time.time()
            kind, _ = probe()
            if kind == "none":
                silent += 1
                if silent == 3:
                    log("stick silent for 3 minutes — restarting the pump")
                    stop_pump(pump)
                    wait_for_device(ENV["device"], 60)
                    pump = start_pump()
                    after_pump_start()
                    silent = 0
            else:
                silent = 0
        if time.time() - last_check >= 15:
            last_check = time.time()
            ensure_backbone_routing()
        # Often enough that the entry cannot age out between two of them: the
        # shortest life measured on the bench was about ten seconds.
        if time.time() - last_keepalive >= 10:
            last_keepalive = time.time()
            send_ns_keepalive()
        if time.time() - last_check_reach >= 300:
            last_check_reach = time.time()
            reachable = verify_mesh_reachable()
            if reachable is False:
                unreachable += 1
                # A Thread network change can leave the border router silent on
                # its own OMR address while it still reports br=running, and
                # rebuilding the backbone link clears that: measured 8-14 s,
                # with the chip never restarting and the mesh never going down.
                # A restart costs every child on the network some 20 s, so spend
                # the cheap remedy first and keep the restart for the case it
                # does not answer to.
                if unreachable == 2:
                    log("mesh unreachable twice — rebuilding the backbone link "
                        "before asking the stick to restart")
                    stop_pump(pump)
                    wait_for_device(ENV["device"], 60)
                    pump = start_pump()
                    after_pump_start()
                    # The link is back before the mesh is: 8 s in the fastest
                    # measurement, 14 s in the slowest.  Ask more than once —
                    # judged on a single early try, a slow recovery reads as a
                    # failed one, and the next missed check would then go
                    # straight to restarting the chip although this worked.
                    for attempt in range(3):
                        if attempt:
                            time.sleep(8)
                        if verify_mesh_reachable():
                            unreachable = 0
                            break
                    last_check_reach = time.time()
                elif unreachable >= 3:
                    unreachable = 0
                    if reboot_stick():
                        time.sleep(20)
                        wait_for_device(ENV["device"], 60)
                        stop_pump(pump)
                        pump = start_pump()
                        after_pump_start()
            elif reachable:
                unreachable = 0
            # reachable is None: nothing could be measured — the stick did not
            # answer, or it named no address to aim at.  That is not evidence
            # of health, so leave the counter where it is rather than let an
            # unanswered check undo a real one.
        if not identity_seen and time.time() - last_identity >= 60:
            last_identity = time.time()
            identity_seen = check_identity()
        if not ble_synced and time.time() - last_ble >= 60:
            last_ble = time.time()
            ble_synced = sync_ble_proxy()
        # Until Home Assistant answers: at boot the add-on starts first.
        if not ha_synced and time.time() - last_ha >= 60:
            last_ha = time.time()
            ha_synced = sync_ha_adapters()
        if time.time() - last_pending >= 300:
            last_pending = time.time()
            try:
                repair_stuck_pending()
            except Exception as e:   # a slip here must not take the link down
                log(f"looking at the pending dataset failed: {type(e).__name__}: {e}")
        if time.time() - last_status >= 600:
            last_status = time.time()
            try:
                st = http_json(f"http://{ENV['stick']}:{ENV['info_port']}/status")
                log("status: " + " ".join(f"{k}={v}" for k, v in st.items()))
            except (urllib.error.URLError, OSError, ValueError):
                log("status: stick not answering")
            check_identity()
    log("stopping")
    stop_pump(pump)


def supervisor_alive():
    try:
        with open(PID_FILE) as fh:
            pid = int(fh.read().strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def cmd_flash(args):
    force = "--force" in args
    m = load_manifest()
    if supervisor_alive():
        if os.path.exists(RES_FILE):
            os.unlink(RES_FILE)
        with open(REQ_FILE + ".tmp", "w") as fh:
            fh.write("force" if force else "")
        os.replace(REQ_FILE + ".tmp", REQ_FILE)
        log("flash request handed to the supervisor, waiting ...")
        deadline = time.time() + 300
        while time.time() < deadline:
            if os.path.exists(RES_FILE):
                with open(RES_FILE) as fh:
                    result = fh.read().strip()
                log("result: " + result)
                return 0 if result == "OK" else 1
            time.sleep(1.0)
        log("no result within 300s")
        return 1
    if not ENV["device"]:
        raise SystemExit("THBR_DEVICE is not set")
    if not wait_for_device(ENV["device"], 10):
        raise SystemExit(f"{ENV['device']} not present")
    return 0 if flash(m) else 1


def cmd_version():
    print(f"bundled:   THBR {bundle_summary()}")
    kind, info = probe()
    if kind == "thbr":
        print(f"installed: THBR {info.get('fw')} ({info.get('build')}, {info.get('chip')}, mac {info.get('mac')})")
    elif kind == "rest":
        print("installed: a border-router REST API answers, but no THBR info API")
    else:
        print("installed: no answer from the stick")
    return 0


def cmd_status():
    tap = ENV["tap"]
    if not os.path.exists(f"/sys/class/net/{tap}"):
        print(f"{tap} missing")
        return 1
    kind, info = probe()
    if kind == "none":
        print("stick not answering")
        return 1
    print(f"ok ({kind}{' ' + info.get('fw', '') if info else ''})")
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "run":
        cmd_run()
        return 0
    if cmd == "flash":
        return cmd_flash(argv[2:])
    if cmd == "version":
        return cmd_version()
    if cmd == "status":
        return cmd_status()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
