#!/usr/bin/env python3
"""Fanlights: pick the color of your RGB case fans through OpenRGB."""

import argparse
import glob
import json
import os
import random
import re
import shutil
import subprocess
import sys

CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
CONFIG_DIR = os.path.join(CONFIG_HOME, "fanlights")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
AUTOSTART_FILE = os.path.join(CONFIG_HOME, "autostart", "fanlights.desktop")

DEFAULTS = {
    "color": "FA5B3D",
    "brightness": 100,
    "on": True,
    "device": "Mystic Light",
    "mode": "direct",
    "openrgb": "",
    "favorites": [],
}

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")
DEVICE_LINE_RE = re.compile(r"^(\d+): (.+)$")
TIMEOUT = 60


# ---------------------------------------------------------------- settings --

def parse_color(text):
    """Return a color as RRGGBB, or raise ValueError."""
    m = HEX_RE.match(text.strip())
    if not m:
        raise ValueError(f"not a hex color: {text!r}")
    h = m.group(1).upper()
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return h


def clean(settings):
    """Coerce settings into safe values; unknown keys are dropped."""
    s = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in settings:
            s[key] = settings[key]
    try:
        s["color"] = parse_color(str(s["color"]))
    except ValueError:
        s["color"] = DEFAULTS["color"]
    try:
        s["brightness"] = max(0, min(100, int(s["brightness"])))
    except (TypeError, ValueError):
        s["brightness"] = 100
    s["on"] = bool(s["on"])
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


def output_color(settings):
    if not settings["on"]:
        return "000000"
    c = settings["color"]
    b = settings["brightness"]
    return "".join(f"{int(c[i:i + 2], 16) * b // 100:02X}" for i in (0, 2, 4))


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
    """Send the settings to the fans. Returns None, or an error message."""
    cmd = apply_command(settings)
    if not cmd:
        return "OpenRGB not found"
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return None if r.returncode == 0 else error_text(r.stdout + r.stderr)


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
    from PyQt6.QtCore import QProcess, Qt, QTimer
    from PyQt6.QtGui import QColor, QIcon
    from PyQt6.QtWidgets import (
        QApplication, QCheckBox, QColorDialog, QComboBox, QHBoxLayout, QLabel,
        QPushButton, QSlider, QVBoxLayout, QWidget,
    )

    app = QApplication(sys.argv)
    app.setApplicationName("Fanlights")
    app.setDesktopFileName("fanlights")
    icon = os.path.join(os.path.dirname(os.path.realpath(__file__)), "icon.svg")
    if os.path.isfile(icon):
        app.setWindowIcon(QIcon(icon))

    class Window(QWidget):
        def __init__(self):
            super().__init__()
            self.s = settings
            self.setWindowTitle("Fanlights")
            self.proc = None
            self.pending = False

            self.device = QComboBox()
            self.device.setEditable(True)
            self.device.addItem(self.s["device"])
            self.device.currentTextChanged.connect(self.device_changed)

            self.power = QPushButton()
            self.power.setCheckable(True)
            self.power.setChecked(self.s["on"])
            self.power.toggled.connect(self.power_toggled)

            top = QHBoxLayout()
            top.addWidget(self.device, 1)
            top.addWidget(self.power)

            self.picker = QColorDialog()
            self.picker.setOptions(QColorDialog.ColorDialogOption.NoButtons
                                   | QColorDialog.ColorDialogOption.DontUseNativeDialog)
            self.picker.setWindowFlags(Qt.WindowType.Widget)
            for i in range(QColorDialog.customCount()):
                fav = self.s["favorites"][i] if i < len(self.s["favorites"]) else "FFFFFF"
                QColorDialog.setCustomColor(i, QColor("#" + fav))
            self.picker.setCurrentColor(QColor("#" + self.s["color"]))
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
            lay.addWidget(self.picker)
            lay.addLayout(row)
            lay.addLayout(bottom)
            lay.addWidget(self.status)

            self.timer = QTimer(self, singleShot=True, interval=250)
            self.timer.timeout.connect(self.send)

            self.refresh_labels()
            self.load_devices()

        # -- state changes
        def refresh_labels(self):
            self.power.setText("On" if self.s["on"] else "Off")
            self.bright_value.setText(f"{self.s['brightness']}%")

        def changed(self):
            self.refresh_labels()
            save(self.s)
            self.timer.start()

        def color_changed(self, color):
            if color.isValid():
                self.s["color"] = color.name()[1:].upper()
                if not self.s["on"]:
                    self.power.setChecked(True)  # calls changed()
                    return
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

def main(argv=None):
    p = argparse.ArgumentParser(
        prog="fanlights",
        description="Set the color of RGB case fans through OpenRGB. "
                    "With no arguments, opens the window.")
    p.add_argument("color", nargs="?",
                   help="hex color like FA5B3D, or on, off, random")
    p.add_argument("brightness", nargs="?", type=int, help="0-100")
    p.add_argument("--restore", action="store_true",
                   help="apply the saved settings (used at login)")
    p.add_argument("--device", help="OpenRGB device name, or part of it")
    p.add_argument("--list", action="store_true", help="list OpenRGB devices")
    p.add_argument("--autostart", choices=["on", "off"],
                   help="apply the saved settings at every login")
    args = p.parse_args(argv)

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

    if args.color is None and args.brightness is None and not args.restore:
        if args.autostart or args.device:
            save(s)
            return 0
        return run_gui(s)

    if args.color:
        word = args.color.lower()
        if word in ("on", "off"):
            s["on"] = word == "on"
        elif word == "random":
            import colorsys
            r, g, b = colorsys.hsv_to_rgb(random.random(), 1, 1)
            s["color"] = f"{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}"
            s["on"] = True
        else:
            try:
                s["color"] = parse_color(args.color)
            except ValueError as e:
                p.error(str(e))
            s["on"] = True
    if args.brightness is not None:
        if not 0 <= args.brightness <= 100:
            p.error("brightness must be 0-100")
        s["brightness"] = args.brightness

    save(s)
    err = apply(s)
    if err:
        print(f"fanlights: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
