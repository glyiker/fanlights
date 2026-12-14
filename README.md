# Fanlights

A small Linux app for setting the color of your RGB case fans. It's a color
picker with a brightness slider and an on/off button, and fans change as you
drag. It uses [OpenRGB](https://openrgb.org) to talk to the hardware.

Fans can also follow how hard the computer is working: pick an **Idle** and a
**Busy** color, and they shift smoothly between the two with CPU load, GPU
load, or whichever of the two is busier.

Your color can be re-applied at every login, since most motherboards forget it
when they power off.

## Install

You need desktop Linux, [OpenRGB](https://openrgb.org/releases.html) 1.0 or
newer, and [uv](https://docs.astral.sh/uv/getting-started/installation/). It was
built and tested on Ubuntu 24.04 with an MSI B850 motherboard; other setups are
untested.

1. Install OpenRGB, and make sure `openrgb --list-devices` shows your fans'
   controller. Fanlights finds OpenRGB on your `PATH`, or an extracted AppImage
   at `~/Applications/OpenRGB*/AppRun`. To use another copy, set
   `FANLIGHTS_OPENRGB` or the `openrgb` setting (see below) to its path.

2. On Ubuntu / Debian, install the Qt libraries:

       sudo apt install git libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxkbcommon-x11-0

3. Download and install Fanlights:

       git clone https://github.com/glyiker/fanlights.git
       cd fanlights
       ./install.sh

Open **Fanlights** from your app menu, or run `fanlights`.

## From a terminal

    fanlights                    open the window
    fanlights FA5B3D             set a color (and remember it)
    fanlights FA5B3D 40          ...at 40% brightness
    fanlights off | on | random
    fanlights load               follow load between the idle and busy colors
    fanlights load FFF08A E25822 ...and set those two colors
    fanlights --source gpu       follow cpu, gpu, or both (the busier one)
    fanlights solid              back to one color
    fanlights --restore          apply the saved settings
    fanlights --list             list OpenRGB devices
    fanlights --device "Mystic"  choose which device to control
    fanlights --autostart on     apply the saved settings at every login

## Settings

Settings live in `~/.config/fanlights/settings.json`:

| Key          | Meaning                                                    |
|--------------|------------------------------------------------------------|
| `color`      | Hex color, like `FA5B3D`                                   |
| `brightness` | 0–100                                                      |
| `on`         | `false` turns the lights off                               |
| `effect`     | `solid`, or `load` to follow computer load                 |
| `source`     | What `load` follows: `cpu`, `gpu`, or `both` (the busier)  |
| `idle`, `busy` | The colors at 0% and 100% load                           |
| `port`       | Local port for the load effect's OpenRGB server (6743)     |
| `device`     | OpenRGB device name, or part of it (case doesn't matter)   |
| `mode`       | OpenRGB mode to use; `direct` by default, `static` on some devices |
| `openrgb`    | Path to the OpenRGB program, if it isn't found on its own  |
| `favorites`  | The custom colors in the picker                            |

## How the load effect works

While the load effect is on, a small background process (`fanlights
--daemon`) samples load four times a second and smooths it, so the color heats up within a second or two and cools off more slowly. It
runs its own OpenRGB SDK server on `127.0.0.1` so colors can change without
OpenRGB re-detecting your hardware each time. Switching back to a solid color
stops both. While you pick the Idle or Busy color, the fans show that color for
a couple of seconds so you can see it.

Where systemd is available, `install.sh` sets this up as a user service,
`fanlights.service`, with a watchdog: if the process ever stops responding for
20 seconds, systemd restarts it and its OpenRGB server, and logs where it was
stuck. See what it's doing with:

    systemctl --user status fanlights
    journalctl --user -u fanlights

CPU load comes from `/proc/stat`. GPU load comes from the NVIDIA driver (NVML,
`libnvidia-ml.so.1`) or, for AMD cards, `gpu_busy_percent` in sysfs; with
several GPUs, the busiest one counts. Intel GPUs aren't supported.

Like any OpenRGB SDK server, it accepts connections from any program on this
computer (not from the network).

## If the fans don't change

**Motherboard headers set to 0 LEDs.** On some boards, including newer MSI
ones, OpenRGB starts every addressable RGB header at 0 LEDs, so nothing
lights. Set each header's size once, either in OpenRGB's window
(*Resize zone*) or from a terminal. This example sets zones 0–3 of the first
device to 30 LEDs:

    openrgb -d 0 -z 0 -sz 30 -d 0 -z 1 -sz 30 -d 0 -z 2 -sz 30 -d 0 -z 3 -sz 30

**Device not found.** Check that OpenRGB can open your controller without
root. OpenRGB's udev rules (`openrgb --print-udev-rules`) take care of that.

## License

MIT
