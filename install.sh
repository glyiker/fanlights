#!/bin/sh
# (Re)install Fanlights for the current user. Safe to run again; settings are
# kept separately in ~/.config/fanlights/.
set -eu
here=$(cd "$(dirname "$0")" && pwd)

# Both paths get written into generated scripts, so refuse anything that would
# need escaping there.
for p in "$here" "$HOME"; do
    case "$p" in
        *[\"\$\`\\\ ]*|*"
"*) echo "Please install from a path without spaces, quotes, \$, \` or \\: $p" >&2
            exit 1 ;;
    esac
done

# uv uses an installed Python 3.12, or downloads one if there is none.
[ -x "$here/.venv/bin/python" ] || uv venv --python 3.12 "$here/.venv"
VIRTUAL_ENV="$here/.venv" uv pip install -r "$here/requirements.txt"

icons="$HOME/.local/share/icons/hicolor"
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications" \
         "$icons/scalable/apps" "$icons/256x256/apps"

cat > "$HOME/.local/bin/fanlights" <<EOS
#!/bin/sh
exec "$here/.venv/bin/python" "$here/fanlights.py" "\$@"
EOS
chmod +x "$HOME/.local/bin/fanlights"
cp "$here/icon.svg" "$icons/scalable/apps/fanlights.svg"
cp "$here/icon.png" "$icons/256x256/apps/fanlights.png"
touch "$icons"  # so running apps notice the new icon

cat > "$HOME/.local/share/applications/fanlights.desktop" <<EOS
[Desktop Entry]
Type=Application
Name=Fanlights
Comment=Set the colors of your RGB fans, keyboard and other lights
Exec=$HOME/.local/bin/fanlights
Icon=fanlights
Terminal=false
Categories=Utility;Settings;
StartupWMClass=fanlights
EOS
if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$HOME/.local/share/applications"
fi

# The load effect's background process runs as a systemd user service when
# systemd is there, so a watchdog can restart it if it ever stops responding.
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
    mkdir -p "$HOME/.config/systemd/user"
    cat > "$HOME/.config/systemd/user/fanlights.service" <<EOS
[Unit]
Description=Fanlights load effect

[Service]
Type=notify
NotifyAccess=main
ExecStart=$HOME/.local/bin/fanlights --daemon
Restart=on-failure
RestartSec=3
WatchdogSec=20
TimeoutAbortSec=10
EOS
    systemctl --user daemon-reload
fi

# Older versions started a different script at login; point it at this one.
if [ -f "$HOME/.config/autostart/fanlights.desktop" ]; then
    "$HOME/.local/bin/fanlights" --autostart on
fi
echo "Installed. Run: fanlights"
