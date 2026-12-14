#!/usr/bin/env python3
"""Fanlights: pick the color of your RGB case fans through OpenRGB."""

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
LOCK_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or CONFIG_DIR, "fanlights.lock")

DEFAULTS = {
    "color": "FA5B3D",
    "brightness": 100,
    "on": True,
    "effect": "solid",   # "solid", or "load" to follow computer load from idle to busy
    "source": "both",    # what "load" follows: "cpu", "gpu", or "both" (the busier one)
    "idle": "FFF08A",
    "busy": "E25822",
    "device": "Mystic Light",
    "mode": "direct",
    "openrgb": "",
    "port": 6743,
    "favorites": [],
    "preview": "",        # shown instead of the load color until preview_until
    "preview_until": 0,
}
EFFECTS = ("solid", "load")
SOURCES = ("both", "cpu", "gpu")

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")
DEVICE_LINE_RE = re.compile(r"^(\d+): (.+)$")
TIMEOUT = 60
TICK = 0.25          # seconds between load samples
RISE, FALL = 1.0, 3.0  # smoothing time constants: quick to heat up, slow to cool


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


PREVIEW_SECONDS = 2


def output_color(settings, load=None):
    """The color to send: effect, preview, on/off and brightness applied."""
    if not settings["on"]:
        return "000000"
    if settings["preview"] and time.time() < settings["preview_until"]:
        c = settings["preview"]
    elif settings["effect"] == "load" and load is not None:
        c = mix(settings["idle"], settings["busy"], load)
    else:
        c = settings["color"]
    b = settings["brightness"]
    return to_hex(v * b / 100 for v in to_rgb(c))


# ---------------------------------------------------------------- settings --

def clean(settings):
    """Coerce settings into safe values; unknown keys are dropped."""
    s = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in settings:
            s[key] = settings[key]
    for key in ("color", "idle", "busy"):
        try:
            s[key] = parse_color(str(s[key]))
        except ValueError:
            s[key] = DEFAULTS[key]
    try:
        s["preview"] = parse_color(str(s["preview"])) if s["preview"] else ""
        s["preview_until"] = float(s["preview_until"])
        if not math.isfinite(s["preview_until"]):
            raise ValueError
    except (TypeError, ValueError):
        s["preview"], s["preview_until"] = "", 0
    try:
        s["brightness"] = max(0, min(100, int(s["brightness"])))
    except (TypeError, ValueError):
        s["brightness"] = 100
    try:
        s["port"] = int(s["port"])
        if not 1024 <= s["port"] <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        s["port"] = DEFAULTS["port"]
    s["on"] = s["on"] is not False
    if s["effect"] not in EFFECTS:
        s["effect"] = "solid"
    if s["source"] not in SOURCES:
        s["source"] = "both"
    for key in ("device", "mode", "openrgb"):
        s[key] = str(s[key]).strip()
    # Never let a value be read as a command-line option by OpenRGB.
    for key in ("device", "mode"):
        if not s[key] or s[key].startswith("-"):
            s[key] = DEFAULTS[key]
    favs = []
    for c in s["favorites"] if isinstance(s["favorites"], list) else []:
        try:
            favs.append(parse_color(str(c)))
        except ValueError:
            pass
    s["favorites"] = favs[:16]
    return s


def load():
    # Earlier versions kept "RRGGBB [brightness]" in a plain file at this path.
    if os.path.isfile(CONFIG_DIR):
        with open(CONFIG_DIR) as f:
            parts = f.read().split()
        os.remove(CONFIG_DIR)
        old = {}
        if parts:
            if parts[0] == "off":
                old["on"] = False
            else:
                old["color"] = parts[0]
        if len(parts) > 1:
            old["brightness"] = parts[1]
        save(clean(old))
    try:
        with open(SETTINGS_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    return clean(data)


def save(settings):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(clean(settings), f, indent=2)
    os.replace(tmp, SETTINGS_FILE)


def settings_mtime():
    try:
        return os.stat(SETTINGS_FILE).st_mtime_ns
    except OSError:
        return 0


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


def apply_command(settings):
    exe = find_openrgb(settings)
    if not exe:
        return None
    return [exe, "--noautoconnect", "-d", settings["device"],
            "-m", settings["mode"], "-c", output_color(settings)]


def list_command(settings):
    exe = find_openrgb(settings)
    return [exe, "--noautoconnect", "-l"] if exe else None


def error_text(output):
    """The useful line of a failed OpenRGB run."""
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("Error"):
            return line
    lines = [l for l in output.splitlines() if l.strip() and not l.lstrip().startswith(("<", "["))]
    return lines[-1].strip() if lines else "OpenRGB failed"


def parse_devices(output):
    return [m.group(2).strip() for m in map(DEVICE_LINE_RE.match, output.splitlines()) if m]


def apply(settings):
    """Send a solid color to the fans. Returns None, or an error message."""
    cmd = apply_command(settings)
    if not cmd:
        return "OpenRGB not found"
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return None if r.returncode == 0 else error_text(r.stdout + r.stderr)


# ------------------------------------------------------------ load effect --
# The load effect runs as a small background process ("--daemon") that keeps
# an OpenRGB SDK server open on 127.0.0.1, so colors change without OpenRGB
# re-detecting every device for each update. It follows the settings file and
# exits by itself when the effect is switched back to solid.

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
        import ctypes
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


def run_daemon():
    notify = Notifier()
    notify("READY=1")
    fd = lock()
    if fd is None:
        return 0  # one is already running
    from openrgb import OpenRGBClient
    from openrgb.utils import RGBColor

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
    seen = settings_mtime()
    server = None
    client = dev = None
    sent = None

    def start_server():
        nonlocal server
        if server is not None and server.poll() is None:
            return True
        exe = find_openrgb(s)
        if not exe:
            log("OpenRGB not found")
            return False
        server = subprocess.Popen(
            [exe, "--server", "--server-host", "127.0.0.1",
             "--server-port", str(s["port"]), "--noautoconnect"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
            preexec_fn=die_with_parent)
        return True

    def connect():
        """Connect to the server (starting it if needed) and find the device."""
        nonlocal client, dev, sent
        client = dev = sent = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                c = OpenRGBClient("127.0.0.1", s["port"], "Fanlights")
            except OSError:
                if not start_server():
                    return False
                nap(0.5)
                continue
            while time.monotonic() < deadline:
                want = s["device"].lower()
                found = next((d for d in c.devices if want in d.name.lower()), None)
                if found:
                    modes = [m.name.lower() for m in found.modes]
                    if s["mode"].lower() in modes:
                        found.set_mode(found.modes[modes.index(s["mode"].lower())])
                    client, dev = c, found
                    return True
                nap(0.5)
                c.update()
            log(f'no OpenRGB device matching "{s["device"]}"')
            c.disconnect()
            return False
        return False

    def send(color):
        nonlocal sent
        if color != sent:
            dev.set_color(RGBColor(*to_rgb(color)), fast=True)
            sent = color

    cpu = CpuLoad()
    gpu = GpuLoad()
    if not (gpu.handles or gpu.amd):
        log("no GPU load source found (NVIDIA NVML or AMD sysfs)")

    def sample():
        c = cpu.sample()  # every tick, so each reading covers one tick
        if s["source"] == "cpu":
            return c
        g = gpu.sample()
        return g if s["source"] == "gpu" else max(c, g)

    level = sample()
    try:
        while True:
            if dev is None and not connect():
                nap(10)
                continue
            m = settings_mtime()
            if m != seen:
                seen, old = m, s
                s = load()
                if (s["device"], s["port"], s["mode"]) != (old["device"], old["port"], old["mode"]):
                    if s["port"] != old["port"] and server is not None:
                        if server.poll() is None:
                            os.killpg(server.pid, signal.SIGTERM)
                            server.wait(10)
                        server = None
                    client.disconnect()
                    dev = None
                    continue
            try:
                if s["effect"] != "load":
                    send(output_color(s))
                    break
                now = sample()
                tau = RISE if now > level else FALL
                level += (now - level) * (1 - math.exp(-TICK / tau))
                send(output_color(s, level))
            except Exception as e:  # connection to the server lost
                log(f"lost OpenRGB connection: {e}")
                dev = None
                nap(2)
                continue
            nap(TICK)
    finally:
        gpu.close()
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        if server is not None and server.poll() is None:
            os.killpg(server.pid, signal.SIGTERM)
            try:
                server.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(server.pid, signal.SIGKILL)
        os.close(fd)
    return 0


def push(settings):
    """Make the fans follow saved settings. Returns None, or an error message."""
    if settings["effect"] == "load":
        start_daemon()
        return None
    return apply(settings)  # a running daemon sees "solid" and exits by itself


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
    from PyQt6.QtCore import QEvent, QObject, QProcess, Qt, QTimer
    from PyQt6.QtGui import QColor, QIcon
    from PyQt6.QtWidgets import (
        QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox,
        QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget,
    )

    app = QApplication(sys.argv)
    app.setApplicationName("Fanlights")
    app.setDesktopFileName("fanlights")
    icon = os.path.join(os.path.dirname(os.path.realpath(__file__)), "icon.svg")
    if os.path.isfile(icon):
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
            self.proc = None
            self.pending = False

            self.device = guarded(QComboBox())
            self.device.addItem(self.s["device"])
            self.device.currentTextChanged.connect(self.device_changed)

            self.power = QPushButton()
            self.power.setCheckable(True)
            self.power.setChecked(self.s["on"])
            self.power.toggled.connect(self.power_toggled)

            top = QHBoxLayout()
            top.addWidget(self.device, 1)
            top.addWidget(self.power)

            # Solid color, or follow CPU load between two colors.
            self.solid = QPushButton("Solid")
            self.loadfx = QPushButton("Load")
            effects = QButtonGroup(self)
            for b in (self.solid, self.loadfx):
                b.setCheckable(True)
                effects.addButton(b)
            (self.loadfx if self.s["effect"] == "load" else self.solid).setChecked(True)
            self.loadfx.toggled.connect(self.effect_toggled)

            self.source = guarded(QComboBox())
            for key, label in (("both", "CPU + GPU"), ("cpu", "CPU"), ("gpu", "GPU")):
                self.source.addItem(label, key)
            self.source.setCurrentIndex(SOURCES.index(self.s["source"]))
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
            fx.addWidget(self.solid)
            fx.addWidget(self.loadfx)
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
            self.bright.setValue(self.s["brightness"])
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

            self.timer = QTimer(self, singleShot=True, interval=250)
            self.timer.timeout.connect(self.send)

            self.refresh()
            self.show_target()
            self.load_devices()
            if self.s["effect"] == "load":
                start_daemon()

        # -- which color the picker is editing
        def target(self):
            if self.s["effect"] == "solid":
                return "color"
            return "idle" if self.idle.isChecked() else "busy"

        def show_target(self):
            self.picker.blockSignals(True)
            self.picker.setCurrentColor(QColor("#" + self.s[self.target()]))
            self.picker.blockSignals(False)

        def end_toggled(self, _checked):
            self.show_target()
            if self.s["effect"] == "load":
                self.s["preview"] = self.s[self.target()]
                self.s["preview_until"] = time.time() + PREVIEW_SECONDS
                self.changed()

        def refresh(self):
            self.power.setText("On" if self.s["on"] else "Off")
            self.bright_value.setText(f"{self.s['brightness']}%")
            load_on = self.s["effect"] == "load"
            self.source.setVisible(load_on)
            self.idle.setVisible(load_on)
            self.busy.setVisible(load_on)
            self.idle.setStyleSheet(chip_style(self.s["idle"]))
            self.busy.setStyleSheet(chip_style(self.s["busy"]))

        # -- state changes
        def changed(self):
            self.refresh()
            save(self.s)
            if self.s["effect"] == "load":
                start_daemon()  # picks up the saved settings by itself
                self.show_error(None)
            else:
                self.timer.start()

        def color_changed(self, color):
            if color.isValid():
                self.s[self.target()] = color.name()[1:].upper()
                if self.s["effect"] == "load":
                    self.s["preview"] = self.s[self.target()]
                    self.s["preview_until"] = time.time() + PREVIEW_SECONDS
                if not self.s["on"]:
                    self.power.setChecked(True)  # calls changed()
                    return
                self.changed()

        def effect_toggled(self, load_on):
            self.s["effect"] = "load" if load_on else "solid"
            self.show_target()
            self.changed()

        def source_changed(self, _index):
            self.s["source"] = self.source.currentData()
            self.changed()

        def brightness_changed(self, value):
            self.s["brightness"] = value
            self.changed()

        def power_toggled(self, on):
            self.s["on"] = on
            self.changed()

        def device_changed(self, text):
            text = text.strip()
            if text and not text.startswith("-"):
                self.s["device"] = text
                self.changed()

        # -- talking to OpenRGB
        def start(self, cmd, done):
            proc = QProcess(self)
            proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)

            def finished(code, _status):
                out = bytes(proc.readAll()).decode(errors="replace")
                proc.deleteLater()
                done(code, out)

            proc.finished.connect(finished)
            proc.errorOccurred.connect(
                lambda e: e == QProcess.ProcessError.FailedToStart and done(-1, proc.errorString()))
            proc.start(cmd[0], cmd[1:])
            return proc

        def send(self):
            if self.s["effect"] == "load":
                return
            if self.proc is not None:
                self.pending = True
                return
            cmd = apply_command(self.s)
            if not cmd:
                self.show_error("OpenRGB not found")
                return
            self.pending = False
            self.proc = self.start(cmd, self.sent)

        def sent(self, code, out):
            self.proc = None
            self.show_error(None if code == 0 else error_text(out))
            if self.pending:
                self.send()

        def load_devices(self):
            cmd = list_command(self.s)
            if cmd:
                self.start(cmd, self.got_devices)

        def got_devices(self, code, out):
            names = parse_devices(out) if code == 0 else []
            current = self.s["device"]
            self.device.blockSignals(True)
            self.device.clear()
            self.device.addItems(names)
            match = next((n for n in names if current.lower() in n.lower()), None)
            if match is None:
                self.device.addItem(current)
                match = current
            self.device.setCurrentText(match)
            self.device.blockSignals(False)
            if match != current:
                self.s["device"] = match
                save(self.s)

        def show_error(self, text):
            self.status.setText(text or "")
            self.status.setVisible(bool(text))

        def closeEvent(self, event):
            self.s["favorites"] = [QColorDialog.customColor(i).name()[1:].upper()
                                   for i in range(QColorDialog.customCount())]
            save(self.s)
            if self.timer.isActive():
                self.timer.stop()
                self.send()
            if self.proc is not None:
                self.proc.waitForFinished(TIMEOUT * 1000)
            super().closeEvent(event)

    w = Window()
    w.show()
    return app.exec()


# --------------------------------------------------------------------- cli --

USAGE = """\
fanlights                         open the window
fanlights COLOR [BRIGHTNESS]      solid hex color, like FA5B3D, at 0-100%%
fanlights on | off | random | solid
fanlights load [IDLE BUSY]        follow CPU/GPU load from IDLE to BUSY color
"""


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="fanlights", usage=USAGE,
        description="Set the color of RGB case fans through OpenRGB.")
    p.add_argument("words", nargs="*", help=argparse.SUPPRESS)
    p.add_argument("--brightness", type=int, metavar="0-100")
    p.add_argument("--source", choices=["cpu", "gpu", "both"],
                   help="what the load effect follows (both: the busier one)")
    p.add_argument("--restore", action="store_true",
                   help="apply the saved settings (used at login)")
    p.add_argument("--device", help="OpenRGB device name, or part of it")
    p.add_argument("--list", action="store_true", help="list OpenRGB devices")
    p.add_argument("--autostart", choices=["on", "off"],
                   help="apply the saved settings at every login")
    p.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    if args.daemon:
        return run_daemon()

    s = load()
    if args.device:
        if args.device.startswith("-"):
            p.error("device name can't start with '-'")
        s["device"] = args.device

    if args.autostart:
        set_autostart(args.autostart == "on")
    if args.list:
        cmd = list_command(s)
        if not cmd:
            p.exit(1, "fanlights: OpenRGB not found\n")
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            p.exit(1, f"fanlights: {e}\n")
        print("\n".join(parse_devices(r.stdout)))
        return 0

    words = args.words
    if args.restore:
        if words:
            p.error("--restore takes no colors")
    elif not words and args.brightness is None and args.source is None:
        if args.autostart or args.device:
            save(s)
            return 0
        return run_gui(s)

    try:
        if words:
            w0 = words[0].lower()
            if w0 in ("on", "off") and len(words) == 1:
                s["on"] = w0 == "on"
            elif w0 == "solid" and len(words) == 1:
                s["effect"] = "solid"
            elif w0 == "random" and len(words) == 1:
                r, g, b = colorsys.hsv_to_rgb(random.random(), 1, 1)
                s.update(color=to_hex((r * 255, g * 255, b * 255)), effect="solid", on=True)
            elif w0 == "load" and len(words) in (1, 3):
                if len(words) == 3:
                    s["idle"], s["busy"] = parse_color(words[1]), parse_color(words[2])
                s.update(effect="load", on=True)
            elif len(words) <= 2:
                s.update(color=parse_color(words[0]), effect="solid", on=True)
                if len(words) == 2:
                    args.brightness = int(words[1])
            else:
                raise ValueError("too many arguments")
    except ValueError as e:
        p.error(str(e))
    if args.source:
        s["source"] = args.source
    if args.brightness is not None:
        if not 0 <= args.brightness <= 100:
            p.error("brightness must be 0-100")
        s["brightness"] = args.brightness

    save(s)
    err = push(s)
    if err:
        print(f"fanlights: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
