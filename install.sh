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

mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications" \
         "$HOME/.local/share/icons/hicolor/scalable/apps"

cat > "$HOME/.local/bin/fanlights" <<EOS
#!/bin/sh
exec "$here/.venv/bin/python" "$here/fanlights.py" "\$@"
EOS
chmod +x "$HOME/.local/bin/fanlights"
cp "$here/icon.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/fanlights.svg"

cat > "$HOME/.local/share/applications/fanlights.desktop" <<EOS
[Desktop Entry]
Type=Application
Name=Fanlights
Comment=Set the color of your RGB case fans
Exec=$HOME/.local/bin/fanlights
Icon=fanlights
Terminal=false
Categories=Utility;Settings;
StartupWMClass=fanlights
EOS
if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$HOME/.local/share/applications"
fi

# Older versions started a different script at login; point it at this one.
if [ -f "$HOME/.config/autostart/fanlights.desktop" ]; then
    "$HOME/.local/bin/fanlights" --autostart on
fi
echo "Installed. Run: fanlights"
