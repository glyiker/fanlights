# Fanlights

A small Linux app for setting the colors of your RGB lights — case fans,
keyboard, or anything else [OpenRGB](https://openrgb.org) can drive — each on
its own. It's a color picker with a brightness slider and an on/off button, and
lights change as you drag.

Each device gets one of three effects:

- **Solid**: one color.
- **Load**: follow how hard the computer is working (not offered on devices
  that save every change to their own memory; see *How it works*). Pick an **Idle** and a
  **Busy** color, and the lights shift smoothly between them with CPU load,
  GPU load, or CPU *or* GPU — whichever of the two is busier at the moment
  (the two are never added together).
- **Keypress**: keys light up as you press them (keyboards whose OpenRGB
  driver has a *Reactive* mode).

Your settings are re-applied at every login, since most motherboards forget
their colors when they power off. Devices you haven't set up are left alone.

## Install

You need desktop Linux, [OpenRGB](https://openrgb.org/releases.html) 1.0 or
newer, and [uv](https://docs.astral.sh/uv/getting-started/installation/). It was
built and tested on Ubuntu 24.04 with an MSI B850 motherboard and an Epomaker
RT100 keyboard; other setups are untested.

1. Install OpenRGB, and make sure `openrgb --list-devices` shows your devices.
   Fanlights finds OpenRGB on your `PATH`, or an extracted AppImage at
   `~/Applications/OpenRGB*/AppRun`. To use another copy, set
   `FANLIGHTS_OPENRGB` or the `openrgb` setting (see below) to its path.

2. On Ubuntu / Debian, install the Qt libraries:

       sudo apt install git libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxkbcommon-x11-0

3. Download and install Fanlights:

       git clone https://github.com/glyiker/fanlights.git
       cd fanlights
       ./install.sh

Open **Fanlights** from your app menu, or run `fanlights`. Pick a device at the
top; each one keeps its own effect, colors and brightness.

## From a terminal

    fanlights                              open the window
    fanlights --list                       list devices (* = set up)
    fanlights --device NAME FA5B3D         solid color (NAME can be part of the name)
    fanlights --device NAME FA5B3D 40      ...at 40% brightness
    fanlights --device NAME load FFF08A E25822   follow load from idle to busy color
    fanlights --device NAME --source gpu   load follows cpu, gpu, or either
    fanlights --device NAME keypress FA5B3D      light keys when pressed
    fanlights --device NAME off | on | random | solid
    fanlights --device NAME --forget       stop controlling it, leave it as it is
    fanlights --autostart on               apply the saved settings at every login

Without `--device`, commands go to the first device you set up.

## Settings

Settings live in `~/.config/fanlights/settings.json`. Under `devices`, each
OpenRGB device name (or part of it, case doesn't matter) has:

| Key            | Meaning                                                  |
|----------------|----------------------------------------------------------|
| `effect`       | `solid`, `load` or `keypress`                            |
| `color`        | Hex color for solid and keypress, like `FA5B3D`          |
| `idle`, `busy` | The load colors at 0% and 100%                           |
| `source`       | What `load` follows: `cpu`, `gpu`, or `both` (whichever is busier) |
| `brightness`   | 0–100                                                    |
| `on`           | `false` turns the lights off                             |

At the top level, `openrgb` is the path to the OpenRGB program if it isn't
found on its own, `port` is the local port for Fanlights' OpenRGB server
(6743), and `favorites` holds the custom colors in the picker.

## How it works

A background service owns OpenRGB: it runs an OpenRGB SDK server on
`127.0.0.1` and drives every device you've set up, so changes show at once
instead of OpenRGB re-detecting your hardware each time. It samples load four
times a second and smooths it, so colors heat up within a second or two and
cool off more slowly. While you pick an Idle or Busy color, the lights show
that color for a couple of seconds so you can see it.

Some devices, often keyboards, store every lighting change in their own
memory, which wears with each write. Fanlights spots them from OpenRGB's mode
flags: they don't get the load effect, and any change to them waits half a
second to stop changing before it's sent, so dragging a slider doesn't write
their memory over and over. Keypress and off settle the same way.

Where systemd is available, `install.sh` sets the service up as
`fanlights.service`, with a watchdog: if it ever stops responding for 20
seconds, systemd restarts it and its OpenRGB server, and logs where it was
stuck. See what it's doing with:

    systemctl --user status fanlights
    journalctl --user -u fanlights

CPU load comes from `/proc/stat`. GPU load comes from the NVIDIA driver (NVML,
`libnvidia-ml.so.1`) or, for AMD cards, `gpu_busy_percent` in sysfs; with
several GPUs, the busiest one counts. Intel GPUs aren't supported.

Like any OpenRGB SDK server, it accepts connections from any program on this
computer (not from the network).

## If the lights don't change

**Motherboard headers set to 0 LEDs.** On some boards, including newer MSI
ones, OpenRGB starts every addressable RGB header at 0 LEDs, so nothing
lights. Set each header's size once, either in OpenRGB's window
(*Resize zone*) or from a terminal, then restart the service. This example sets
zones 0–3 of the first device to 30 LEDs:

    openrgb -d 0 -z 0 -sz 30 -d 0 -z 1 -sz 30 -d 0 -z 2 -sz 30 -d 0 -z 3 -sz 30
    systemctl --user restart fanlights

**Device not found.** Check that OpenRGB can open your controller without
root. OpenRGB's udev rules (`openrgb --print-udev-rules`) take care of that.

## License

MIT
