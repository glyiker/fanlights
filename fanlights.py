#!/usr/bin/env python3
"""Fanlights: set the colors of your RGB fans, keyboard and other lights
through OpenRGB, each on its own."""

import argparse
import colorsys
import ctypes
import faulthandler
import fcntl
import glob
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time

CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
CONFIG_DIR = os.path.join(CONFIG_HOME, "fanlights")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
AUTOSTART_FILE = os.path.join(CONFIG_HOME, "autostart", "fanlights.desktop")
SERVICE = "fanlights.service"
SERVICE_FILE = os.path.join(CONFIG_HOME, "systemd", "user", SERVICE)
RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR") or CONFIG_DIR
LOCK_FILE = os.path.join(RUNTIME_DIR, "fanlights.lock")
STATE_FILE = os.path.join(RUNTIME_DIR, "fanlights-state.json")

# Settings for one device. A device is only touched once it has settings.
DEVICE_DEFAULTS = {
    "on": True,
    "effect": "solid",   # "solid", "load" (follow computer load), or "keypress"
    "color": "FA5B3D",   # for solid and keypress
    "brightness": 100,
    "source": "both",    # what "load" follows: "cpu", "gpu", or "both": whichever
                         # of the two is busier at the moment (never their sum)
    "idle": "FFF08A",    # load colors at 0% and 100%
    "busy": "E25822",
}
DEFAULTS = {
    "devices": {},       # OpenRGB device name (or part of it) -> device settings
    "openrgb": "",
    "port": 6743,
    "favorites": [],
    "preview_device": "",  # while picking a load color, show it briefly
    "preview": "",
    "preview_until": 0,
}
EFFECTS = ("solid", "load", "keypress")
SOURCES = ("both", "cpu", "gpu")
MAX_DEVICES = 32

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")
TICK = 0.25            # seconds between updates
RISE, FALL = 1.0, 3.0  # load smoothing: quick to heat up, slow to cool
SETTLE = 0.5           # keypress/off changes wait this long, as the device saves them
PREVIEW_SECONDS = 2


# ------------------------------------------------------------------ colors --

def parse_color(text):
    """Return a color as RRGGBB, or raise ValueError."""
    m = HEX_RE.match(text.strip())
    if not m:
        raise ValueError(f"not a hex color: {text!r}")
    h = m.group(1).upper()
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return h


def to_rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def to_hex(rgb):
    return "".join(f"{max(0, min(255, round(v))):02X}" for v in rgb)


def mix(a, b, t):
    return to_hex(x + (y - x) * t for x, y in zip(to_rgb(a), to_rgb(b)))


def dim(color, brightness):
    return to_hex(v * brightness / 100 for v in to_rgb(color))


# ---------------------------------------------------------------- settings --

def clean_device(d):
    d = d if isinstance(d, dict) else {}
    s = {k: d.get(k, v) for k, v in DEVICE_DEFAULTS.items()}
    for key in ("color", "idle", "busy"):
        try:
            s[key] = parse_color(str(s[key]))
        except ValueError:
            s[key] = DEVICE_DEFAULTS[key]
    try:
        s["brightness"] = max(0, min(100, int(s["brightness"])))
    except (TypeError, ValueError):
        s["brightness"] = 100
    s["on"] = s["on"] is not False
    if s["effect"] not in EFFECTS:
        s["effect"] = "solid"
    if s["source"] not in SOURCES:
        s["source"] = "both"
    return s


def clean_name(name):
    name = str(name).strip()
    if not name or len(name) > 200 or any(ord(c) < 32 for c in name):
        raise ValueError("bad device name")
    return name


def clean(settings):
    """Coerce settings into safe values; unknown keys are dropped."""
    s = {k: settings.get(k, v) for k, v in DEFAULTS.items()}
    devices = {}
    if isinstance(s["devices"], dict):
        for name, d in list(s["devices"].items())[:MAX_DEVICES]:
            try:
                devices[clean_name(name)] = clean_device(d)
            except ValueError:
                pass
    s["devices"] = devices
    s["openrgb"] = str(s["openrgb"]).strip()
    try:
        s["port"] = int(s["port"])
        if not 1024 <= s["port"] <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        s["port"] = DEFAULTS["port"]
    favs = []
    for c in s["favorites"] if isinstance(s["favorites"], list) else []:
        try:
            favs.append(parse_color(str(c)))
        except ValueError:
            pass
    s["favorites"] = favs[:16]
    try:
        s["preview_device"] = clean_name(s["preview_device"]) if s["preview_device"] else ""
        s["preview"] = parse_color(str(s["preview"])) if s["preview"] else ""
        s["preview_until"] = float(s["preview_until"])
        if not math.isfinite(s["preview_until"]):
            raise ValueError
    except (TypeError, ValueError):
        s["preview_device"], s["preview"], s["preview_until"] = "", "", 0
    return s


def migrate(data):
    """Earlier versions controlled one device with settings at the top level."""
    if "devices" in data or not any(k in data for k in DEVICE_DEFAULTS):
        return data
    name = data.get("device") or "Mystic Light"
    data["devices"] = {name: {k: data[k] for k in DEVICE_DEFAULTS if k in data}}
    return data


def load():
    # The first version kept "RRGGBB [brightness]" in a plain file at this path.
    if os.path.isfile(CONFIG_DIR):
        with open(CONFIG_DIR) as f:
            parts = f.read().split()
        os.remove(CONFIG_DIR)
        old = {"device": "Mystic Light"}
        if parts:
            if parts[0] == "off":
                old["on"] = False
            else:
                old["color"] = parts[0]
        if len(parts) > 1:
            old["brightness"] = parts[1]
        save(clean(migrate(old)))
    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    return clean(migrate(data))


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def save(settings):
    write_json(SETTINGS_FILE, clean(settings))


def mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def match(names, wanted):
    """The first of names that wanted refers to: exactly, or as part of it."""
    w = wanted.lower()
    return (next((n for n in names if n == wanted), None)
            or next((n for n in names if n.lower() == w), None)
            or next((n for n in names if w in n.lower()), None))


def key_for(settings, device_name):
    """The settings key that controls a device, if any."""
    keys = settings["devices"]
    return next((k for k in keys if k == device_name or k.lower() in device_name.lower()), None)


def read_state():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


# ----------------------------------------------------------------- openrgb --

def find_openrgb(settings):
    candidates = [settings.get("openrgb"), os.environ.get("FANLIGHTS_OPENRGB")]
    candidates += sorted(glob.glob(os.path.expanduser("~/Applications/OpenRGB*/AppRun")),
                         reverse=True)
    candidates.append(shutil.which("openrgb"))
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


# -------------------------------------------------------------- the service --
# One background process ("--daemon") owns OpenRGB: it keeps an SDK server
# open on 127.0.0.1 and drives every device that has settings, so changes show
# at once without OpenRGB re-detecting hardware. It follows the settings file,
# and reports the devices it found to a state file for the window.

class CpuLoad:
    """Overall CPU busy fraction from /proc/stat."""

    def __init__(self):
        self.prev = self.read()

    @staticmethod
    def read():
        with open("/proc/stat") as f:
            v = [int(x) for x in f.readline().split()[1:9]]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        return idle, sum(v)

    def sample(self):
        idle, total = self.read()
        d_idle, d_total = idle - self.prev[0], total - self.prev[1]
        self.prev = (idle, total)
        return 0.0 if d_total <= 0 else max(0.0, min(1.0, 1 - d_idle / d_total))


class NvmlUtilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class GpuLoad:
    """The busiest GPU's utilization: NVIDIA through NVML, AMD through sysfs."""

    def __init__(self):
        self.nvml = None
        self.handles = []
        self.amd = sorted(glob.glob("/sys/class/drm/card*/device/gpu_busy_percent"))
        try:
            nvml = ctypes.CDLL("libnvidia-ml.so.1")
        except OSError:
            return
        nvml.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
        nvml.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p,
                                                       ctypes.POINTER(NvmlUtilization)]
        if nvml.nvmlInit_v2() != 0:
            return
        self.nvml = nvml
        count = ctypes.c_uint()
        if nvml.nvmlDeviceGetCount_v2(ctypes.byref(count)) == 0:
            for i in range(count.value):
                h = ctypes.c_void_p()
                if nvml.nvmlDeviceGetHandleByIndex_v2(i, ctypes.byref(h)) == 0:
                    self.handles.append(h)

    def sample(self):
        values = []
        u = NvmlUtilization()
        for h in self.handles:
            if self.nvml.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u)) == 0:
                values.append(u.gpu / 100)
        for path in self.amd:
            try:
                with open(path) as f:
                    values.append(int(f.read()) / 100)
            except (OSError, ValueError):
                pass
        return max(0.0, min(1.0, max(values, default=0.0)))

    def close(self):
        if self.nvml is not None:
            self.nvml.nvmlShutdown()
            self.nvml = None


class Smoothed:
    def __init__(self, value=0.0):
        self.value = value

    def update(self, now):
        tau = RISE if now > self.value else FALL
        self.value += (now - self.value) * (1 - math.exp(-TICK / tau))
        return self.value


def lock(path=LOCK_FILE):
    """Hold the single-instance lock. Returns the open fd, or None if held."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def daemon_running():
    fd = lock()
    if fd is None:
        return True
    os.close(fd)
    return False


def start_daemon():
    if daemon_running():
        return
    systemctl = shutil.which("systemctl")
    if systemctl and os.path.isfile(SERVICE_FILE):
        try:
            r = subprocess.run([systemctl, "--user", "start", "--no-block", SERVICE],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
            if r.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    subprocess.Popen(launcher() + ["--daemon"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def die_with_parent():
    """In a child process: get SIGTERM if the daemon dies, even by SIGKILL."""
    try:
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass


class Notifier:
    """systemd notifications (READY, WATCHDOG) when run as a service."""

    def __init__(self):
        addr = os.environ.get("NOTIFY_SOCKET", "")
        self.sock = None
        if addr.startswith(("/", "@")):
            self.addr = "\0" + addr[1:] if addr[0] == "@" else addr
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

    def __call__(self, msg):
        if self.sock is not None:
            try:
                self.sock.sendto(msg.encode(), self.addr)
            except OSError:
                pass


def log(msg):
    print(f"fanlights: {msg}", file=sys.stderr, flush=True)


def quit_on_signal(*_):
    # Raise instead of touching locks: a handler that takes a lock can deadlock
    # with the code it interrupted. "finally" blocks still clean up.
    raise SystemExit(0)


MODE_FLAG_AUTOMATIC_SAVE = 1 << 9


def saves_itself(dev):
    """Devices that store lighting changes in their own memory (often
    keyboards). Their memory wears with every write, so they get no load
    effect, and changes to them settle before they're sent."""
    return any(int(m.flags or 0) & MODE_FLAG_AUTOMATIC_SAVE for m in dev.modes)


def device_effects(dev):
    modes = {m.name.lower() for m in dev.modes}
    effects = []
    if modes & {"direct", "static"}:
        effects.append("solid")
        if not saves_itself(dev):
            effects.append("load")
    if "reactive" in modes:
        effects.append("keypress")
    return effects


def plan(cfg, levels, preview):
    """What a device should show: ("off",), ("color", RRGGBB) or ("keypress", RRGGBB, %)."""
    if not cfg["on"]:
        return ("off",)
    if preview and cfg["effect"] == "load":
        return ("color", dim(preview, cfg["brightness"]))
    if cfg["effect"] == "keypress":
        return ("keypress", cfg["color"], cfg["brightness"])
    if cfg["effect"] == "load":
        t = levels.get(cfg["source"], 0.0)
        return ("color", dim(mix(cfg["idle"], cfg["busy"], t), cfg["brightness"]))
    return ("color", dim(cfg["color"], cfg["brightness"]))


class Target:
    """One OpenRGB device the service drives."""

    def __init__(self, dev):
        self.dev = dev
        self.modes = {m.name.lower(): m for m in dev.modes}
        self.saves = saves_itself(dev)
        self.mode = None      # mode we last set
        self.shown = None     # plan we last applied
        self.wanted = None    # plan waiting to settle
        self.since = 0.0

    def use_mode(self, name, brightness=None):
        from openrgb.utils import ModeColors, ModeFlags
        m = self.modes[name]
        if m.flags is not None and ModeFlags.HAS_PER_LED_COLOR in m.flags:
            m.color_mode = ModeColors.PER_LED
        if m.brightness_max is not None:
            lo, hi = m.brightness_min or 0, m.brightness_max
            m.brightness = hi if brightness is None else round(lo + (hi - lo) * brightness / 100)
        self.dev.set_mode(m)
        self.mode = name

    def show(self, p, now):
        from openrgb.utils import RGBColor
        if p == self.shown:
            self.wanted = None
            return
        # Changes a device saves in its own memory settle first, so dragging a
        # slider or the color picker doesn't write that memory over and over.
        saved_on_device = (self.saves or p[0] == "keypress"
                           or (p[0] == "off" and "off" in self.modes))
        if saved_on_device:
            if p != self.wanted:
                self.wanted, self.since = p, now
                return
            if now - self.since < SETTLE:
                return
        if p[0] == "keypress":
            self.use_mode("reactive", p[2])
            self.dev.set_color(RGBColor(*to_rgb(p[1])))
        elif p[0] == "off" and "off" in self.modes:
            if self.mode != "off":
                self.use_mode("off")
        else:
            color = "000000" if p[0] == "off" else p[1]
            name = "direct" if "direct" in self.modes else "static"
            if self.mode != name:
                self.use_mode(name)
            self.dev.set_color(RGBColor(*to_rgb(color)), fast=True)
        self.shown, self.wanted = p, None


def run_daemon():
    notify = Notifier()
    notify("READY=1")
    fd = lock()
    if fd is None:
        return 0  # one is already running
    from openrgb import OpenRGBClient

    # If the loop ever stalls, systemd's watchdog sends SIGABRT, and this
    # writes every thread's stack to the log first. SIGUSR1 does it on demand.
    faulthandler.enable()
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, quit_on_signal)

    def nap(seconds):
        notify("WATCHDOG=1")
        time.sleep(seconds)

    s = load()
    seen = mtime(SETTINGS_FILE)
    server = None
    client = None
    targets = {}          # device index -> Target
    state = None

    def publish(devices, errors):
        nonlocal state
        new = {"devices": devices, "errors": errors}
        if new != state:
            write_json(STATE_FILE, new)
            state = new

    def stop_server():
        nonlocal server
        if server is not None and server.poll() is None:
            os.killpg(server.pid, signal.SIGTERM)
            try:
                server.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(server.pid, signal.SIGKILL)
        server = None

    def start_server():
        nonlocal server
        if server is not None and server.poll() is None:
            return True
        exe = find_openrgb(s)
        if not exe:
            return False
        server = subprocess.Popen(
            [exe, "--server", "--server-host", "127.0.0.1",
             "--server-port", str(s["port"]), "--noautoconnect"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
            preexec_fn=die_with_parent)
        return True

    def connect():
        """Connect to the server, starting it if needed, once it has found devices."""
        nonlocal client
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                c = OpenRGBClient("127.0.0.1", s["port"], "Fanlights")
            except OSError:
                if not start_server():
                    publish([], ["OpenRGB not found"])
                    return False
                nap(0.5)
                continue
            # Detection takes a moment; wait until the device list settles.
            count = -1
            while time.monotonic() < deadline and (not c.devices or len(c.devices) != count):
                count = len(c.devices)
                nap(0.5)
                c.update()
            client = c
            targets.clear()
            return True
        publish([], ["Couldn't connect to OpenRGB"])
        return False

    cpu = CpuLoad()
    gpu = None
    levels = {k: Smoothed() for k in SOURCES}
    try:
        while True:
            m = mtime(SETTINGS_FILE)
            if m != seen:
                seen, old = m, s
                s = load()
                if s["port"] != old["port"]:
                    if client is not None:
                        client.disconnect()
                    client = None
                    stop_server()
            if client is None and not connect():
                nap(10)
                continue

            now = time.time()
            active = [c for c in s["devices"].values() if c["on"] and c["effect"] == "load"]
            c_now = cpu.sample()  # every tick, so each reading covers one tick
            if any(c["source"] != "cpu" for c in active):
                if gpu is None:
                    gpu = GpuLoad()
                g_now = gpu.sample()
            else:
                g_now = 0.0
            levels["cpu"].update(c_now)
            levels["gpu"].update(g_now)
            levels["both"].update(max(c_now, g_now))
            values = {k: v.value for k, v in levels.items()}

            errors = []
            names = [d.name for d in client.devices]
            try:
                for key, cfg in s["devices"].items():
                    name = match(names, key)
                    if name is None:
                        errors.append(f'No device matching "{key}"')
                        continue
                    dev = client.devices[names.index(name)]
                    effects = device_effects(dev)
                    if cfg["effect"] not in effects:
                        errors.append(f"{name} can't do {cfg['effect']}")
                        continue
                    t = targets.get(dev.id)
                    if t is None:
                        t = targets[dev.id] = Target(dev)
                    preview = (s["preview"] if s["preview_device"] == key
                               and now < s["preview_until"] else None)
                    t.show(plan(cfg, values, preview), now)
            except Exception as e:  # connection to the server lost
                log(f"lost OpenRGB connection: {e}")
                client = None
                nap(2)
                continue
            publish([{"name": d.name, "effects": device_effects(d)} for d in client.devices],
                    errors)
            nap(TICK)
    finally:
        if gpu is not None:
            gpu.close()
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        stop_server()
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass
        os.close(fd)
    return 0


# --------------------------------------------------------------- autostart --

def desktop_quote(arg):
    if any(c in arg for c in "\n\r\0"):
        raise ValueError("path contains a line break")
    for ch in '\\"`$':
        arg = arg.replace(ch, "\\" + ch)
    return f'"{arg}"'


def launcher():
    exe = shutil.which("fanlights")
    if exe:
        return [exe]
    return [sys.executable, os.path.realpath(__file__)]


def autostart_enabled():
    return os.path.isfile(AUTOSTART_FILE)


def set_autostart(enabled):
    if not enabled:
        if os.path.isfile(AUTOSTART_FILE):
            os.remove(AUTOSTART_FILE)
        return
    os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
    exec_line = " ".join(desktop_quote(a) for a in launcher() + ["--restore"])
    with open(AUTOSTART_FILE, "w") as f:
        f.write("[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Fanlights\n"
                f"Exec={exec_line}\n"
                "X-GNOME-Autostart-Delay=5\n"
                "NoDisplay=true\n")


# --------------------------------------------------------------------- gui --

def run_gui(settings):
    from PyQt6.QtCore import QEvent, QObject, Qt, QTimer
    from PyQt6.QtGui import QColor, QIcon
    from PyQt6.QtWidgets import (
        QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox,
        QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget,
    )

    app = QApplication(sys.argv)
    app.setApplicationName("Fanlights")
    app.setDesktopFileName("fanlights")
    here = os.path.dirname(os.path.realpath(__file__))
    icon = next((p for p in (os.path.join(here, "icon.png"), os.path.join(here, "icon.svg"))
                 if os.path.isfile(p)), None)
    if icon:
        app.setWindowIcon(QIcon(icon))

    class WheelGuard(QObject):
        """Scrolling past a dropdown mustn't change it, so pick by clicking."""

        def eventFilter(self, obj, event):
            return event.type() == QEvent.Type.Wheel

    wheel_guard = WheelGuard(app)

    def guarded(combo):
        combo.installEventFilter(wheel_guard)
        return combo

    def chip_style(hexcolor):
        r, g, b = to_rgb(hexcolor)
        ink = "#000" if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else "#fff"
        return (f"QPushButton {{ background: #{hexcolor}; color: {ink}; border: 2px solid transparent;"
                f" border-radius: 6px; padding: 6px 14px; }}"
                f" QPushButton:checked {{ border-color: palette(highlight); font-weight: bold; }}")

    class Window(QWidget):
        def __init__(self):
            super().__init__()
            self.s = settings
            self.setWindowTitle("Fanlights")
            self.effects_of = {}   # device name -> effects it supports
            self.name = None       # device being edited
            self.cfg = None        # its settings (not saved until changed)

            self.device = guarded(QComboBox())
            self.device.currentTextChanged.connect(self.device_selected)

            self.power = QPushButton()
            self.power.setCheckable(True)
            self.power.toggled.connect(self.power_toggled)

            top = QHBoxLayout()
            top.addWidget(self.device, 1)
            top.addWidget(self.power)

            self.effect_buttons = {}
            effects = QButtonGroup(self)
            for key, label in (("solid", "Solid"), ("load", "Load"), ("keypress", "Keypress")):
                b = QPushButton(label)
                b.setCheckable(True)
                effects.addButton(b)
                b.clicked.connect(lambda _, k=key: self.effect_chosen(k))
                self.effect_buttons[key] = b

            self.source = guarded(QComboBox())
            for key, label in (("both", "CPU or GPU"), ("cpu", "CPU"), ("gpu", "GPU")):
                self.source.addItem(label, key)
            self.source.currentIndexChanged.connect(self.source_changed)

            self.idle = QPushButton("Idle")
            self.busy = QPushButton("Busy")
            ends = QButtonGroup(self)
            for b in (self.idle, self.busy):
                b.setCheckable(True)
                ends.addButton(b)
            self.idle.setChecked(True)
            self.idle.toggled.connect(self.end_toggled)

            fx = QHBoxLayout()
            for b in self.effect_buttons.values():
                fx.addWidget(b)
            fx.addWidget(self.source)
            fx.addStretch(1)
            fx.addWidget(self.idle)
            fx.addWidget(self.busy)

            self.picker = QColorDialog()
            self.picker.setOptions(QColorDialog.ColorDialogOption.NoButtons
                                   | QColorDialog.ColorDialogOption.DontUseNativeDialog)
            self.picker.setWindowFlags(Qt.WindowType.Widget)
            for i in range(QColorDialog.customCount()):
                fav = self.s["favorites"][i] if i < len(self.s["favorites"]) else "FFFFFF"
                QColorDialog.setCustomColor(i, QColor("#" + fav))
            self.picker.currentColorChanged.connect(self.color_changed)

            self.bright = QSlider(Qt.Orientation.Horizontal)
            self.bright.setRange(0, 100)
            self.bright.valueChanged.connect(self.brightness_changed)
            self.bright_value = QLabel()
            self.bright_value.setMinimumWidth(40)
            row = QHBoxLayout()
            row.addWidget(QLabel("Brightness"))
            row.addWidget(self.bright, 1)
            row.addWidget(self.bright_value)

            self.login = QCheckBox("Apply at login")
            self.login.setChecked(autostart_enabled())
            self.login.toggled.connect(set_autostart)

            self.status = QLabel()
            self.status.setStyleSheet("color: #e5484d")
            self.status.setWordWrap(True)
            self.status.hide()

            bottom = QHBoxLayout()
            bottom.addWidget(self.login)
            bottom.addStretch(1)

            lay = QVBoxLayout(self)
            lay.addLayout(top)
            lay.addLayout(fx)
            lay.addWidget(self.picker)
            lay.addLayout(row)
            lay.addLayout(bottom)
            lay.addWidget(self.status)

            self.poll = QTimer(self, interval=1000)
            self.poll.timeout.connect(self.read_state)
            self.poll.start()

            start_daemon()
            self.set_devices(list(self.s["devices"]))
            self.read_state()

        # -- devices
        def set_devices(self, names):
            current = self.name
            self.device.blockSignals(True)
            self.device.clear()
            self.device.addItems(names)
            self.device.blockSignals(False)
            if current in names:
                self.device.setCurrentText(current)
            elif names:
                self.device_selected(names[0])

        def read_state(self):
            state = read_state()
            devices = [d for d in state.get("devices", []) if isinstance(d, dict) and d.get("name")]
            if devices:
                effects = {str(d["name"]): [e for e in d.get("effects", []) if e in EFFECTS]
                           for d in devices}
                if effects != self.effects_of:
                    self.effects_of = effects
                    self.set_devices(list(effects))
                    self.refresh()
            errors = [str(e) for e in state.get("errors", [])]
            self.status.setText("\n".join(errors))
            self.status.setVisible(bool(errors))

        def device_selected(self, name):
            if not name:
                return
            self.name = name
            key = key_for(self.s, name)
            self.cfg = dict(self.s["devices"][key]) if key else dict(DEVICE_DEFAULTS)
            self.idle.setChecked(True)
            self.refresh()

        # -- which color the picker edits
        def target(self):
            if self.cfg["effect"] != "load":
                return "color"
            return "idle" if self.idle.isChecked() else "busy"

        def refresh(self):
            if self.cfg is None:
                return
            for w in (self.power, self.bright, self.source, self.picker):
                w.blockSignals(True)
            self.power.setChecked(self.cfg["on"])
            self.power.setText("On" if self.cfg["on"] else "Off")
            self.bright.setValue(self.cfg["brightness"])
            self.bright_value.setText(f"{self.cfg['brightness']}%")
            self.source.setCurrentIndex(SOURCES.index(self.cfg["source"]))
            self.picker.setCurrentColor(QColor("#" + self.cfg[self.target()]))
            for w in (self.power, self.bright, self.source, self.picker):
                w.blockSignals(False)
            supported = self.effects_of.get(self.name, list(EFFECTS))
            for key, b in self.effect_buttons.items():
                b.setVisible(key in supported)
                b.setChecked(key == self.cfg["effect"])
            load_on = self.cfg["effect"] == "load"
            for w in (self.source, self.idle, self.busy):
                w.setVisible(load_on)
            self.idle.setStyleSheet(chip_style(self.cfg["idle"]))
            self.busy.setStyleSheet(chip_style(self.cfg["busy"]))

        # -- state changes
        def changed(self, preview=False):
            key = key_for(self.s, self.name) or self.name
            self.s["devices"][key] = dict(self.cfg)
            if preview:
                self.s["preview_device"] = key
                self.s["preview"] = self.cfg[self.target()]
                self.s["preview_until"] = time.time() + PREVIEW_SECONDS
            save(self.s)
            start_daemon()
            self.refresh()

        def color_changed(self, color):
            if color.isValid() and self.cfg is not None:
                self.cfg[self.target()] = color.name()[1:].upper()
                self.cfg["on"] = True
                self.changed(preview=self.cfg["effect"] == "load")

        def effect_chosen(self, effect):
            self.cfg["effect"] = effect
            self.cfg["on"] = True
            self.changed()

        def end_toggled(self, _checked):
            if self.cfg is not None:
                self.refresh()
                if self.cfg["effect"] == "load" and key_for(self.s, self.name):
                    self.changed(preview=True)

        def source_changed(self, _index):
            self.cfg["source"] = self.source.currentData()
            self.changed()

        def brightness_changed(self, value):
            self.cfg["brightness"] = value
            self.changed()

        def power_toggled(self, on):
            self.cfg["on"] = on
            self.changed()

        def closeEvent(self, event):
            self.s["favorites"] = [QColorDialog.customColor(i).name()[1:].upper()
                                   for i in range(QColorDialog.customCount())]
            save(self.s)
            super().closeEvent(event)

    w = Window()
    w.show()
    return app.exec()


# --------------------------------------------------------------------- cli --

USAGE = """\
fanlights                                  open the window
fanlights [--device NAME] COLOR [BRIGHTNESS]   solid hex color, like FA5B3D, at 0-100%%
fanlights [--device NAME] on | off | random | solid
fanlights [--device NAME] load [IDLE BUSY]     follow CPU/GPU load from IDLE to BUSY
fanlights [--device NAME] keypress [COLOR]     light keys as they're pressed
fanlights --list                           list devices
"""


def wait_for_state(seconds=30):
    start_daemon()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = read_state()
        if state.get("devices") or state.get("errors"):
            return state
        time.sleep(0.25)
    return read_state()


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="fanlights", usage=USAGE,
        description="Set the colors of RGB fans, keyboards and other lights "
                    "through OpenRGB, each on its own.")
    p.add_argument("words", nargs="*", help=argparse.SUPPRESS)
    p.add_argument("--device", help="which device (its name, or part of it); "
                                    "default: the first one set up")
    p.add_argument("--brightness", type=int, metavar="0-100")
    p.add_argument("--source", choices=["cpu", "gpu", "either", "both"],
                   help="what the load effect follows; either (or both): "
                        "whichever of CPU and GPU is busier")
    p.add_argument("--forget", action="store_true",
                   help="stop controlling the device and leave it as it is")
    p.add_argument("--restore", action="store_true",
                   help="start applying the saved settings (used at login)")
    p.add_argument("--list", action="store_true", help="list devices")
    p.add_argument("--autostart", choices=["on", "off"],
                   help="apply the saved settings at every login")
    p.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    if args.daemon:
        return run_daemon()

    s = load()
    if args.autostart:
        set_autostart(args.autostart == "on")
    if args.list:
        state = wait_for_state()
        for d in state.get("devices", []):
            mark = "*" if key_for(s, d["name"]) else " "
            print(f"{mark} {d['name']}  ({', '.join(d.get('effects', [])) or 'no effects'})")
        for e in state.get("errors", []):
            print(f"fanlights: {e}", file=sys.stderr)
        return 0 if state.get("devices") else 1

    words = args.words
    if args.restore:
        if words:
            p.error("--restore takes no colors")
        start_daemon()
        return 0
    if not (words or args.brightness is not None or args.source or args.forget):
        if args.autostart:
            return 0
        if args.device:
            p.error("say what to set, like: fanlights --device NAME FA5B3D")
        return run_gui(s)

    if args.device:
        try:
            wanted = clean_name(args.device)
        except ValueError:
            p.error("bad device name")
        key = match(list(s["devices"]), wanted) or wanted
    elif s["devices"]:
        key = next(iter(s["devices"]))
    else:
        p.error("no device set up yet; pick one with --device (see --list)")

    if args.forget:
        if key not in s["devices"]:
            p.error(f'no settings for "{key}"')
        del s["devices"][key]
        save(s)
        return 0

    cfg = s["devices"].get(key) or dict(DEVICE_DEFAULTS)
    try:
        if words:
            w0 = words[0].lower()
            if w0 in ("on", "off") and len(words) == 1:
                cfg["on"] = w0 == "on"
            elif w0 == "solid" and len(words) == 1:
                cfg.update(effect="solid", on=True)
            elif w0 == "random" and len(words) == 1:
                r, g, b = colorsys.hsv_to_rgb(random.random(), 1, 1)
                cfg.update(color=to_hex((r * 255, g * 255, b * 255)), effect="solid", on=True)
            elif w0 == "load" and len(words) in (1, 3):
                if len(words) == 3:
                    cfg["idle"], cfg["busy"] = parse_color(words[1]), parse_color(words[2])
                cfg.update(effect="load", on=True)
            elif w0 == "keypress" and len(words) in (1, 2):
                if len(words) == 2:
                    cfg["color"] = parse_color(words[1])
                cfg.update(effect="keypress", on=True)
            elif len(words) <= 2:
                cfg.update(color=parse_color(words[0]), effect="solid", on=True)
                if len(words) == 2:
                    args.brightness = int(words[1])
            else:
                raise ValueError("too many arguments")
    except ValueError as e:
        p.error(str(e))
    if args.source:
        cfg["source"] = "both" if args.source == "either" else args.source
    if args.brightness is not None:
        if not 0 <= args.brightness <= 100:
            p.error("brightness must be 0-100")
        cfg["brightness"] = args.brightness

    state = read_state()
    names = [d.get("name", "") for d in state.get("devices", []) if isinstance(d, dict)]
    name = match(names, key)
    if name is not None:
        effects = next(d.get("effects", []) for d in state["devices"] if d.get("name") == name)
        if cfg["effect"] not in effects:
            p.error(f"{name} can't do {cfg['effect']} (it can do: {', '.join(effects)})")

    s["devices"][key] = cfg
    save(s)
    start_daemon()
    return 0


if __name__ == "__main__":
    sys.exit(main())
