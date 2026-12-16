#!/bin/sh
# Inside the test container, as root: a headless GNOME Shell with the extension.
set -eu
uuid=$1
mkdir -p /run/dbus && dbus-daemon --system --fork
python3 -m dbusmock --system --template logind >/tmp/logind.log 2>&1 &
sleep 2
dest=/home/tester/.local/share/gnome-shell/extensions/$uuid
mkdir -p "$dest"
cp -r /ext/. "$dest/"
cp /kit/in_shell.py /home/tester/  # the mounted folder may be private to root
if [ -d "$dest/schemas" ]; then glib-compile-schemas "$dest/schemas"; fi
rt=/run/user/$(id -u tester)
mkdir -p "$rt"
chown -R tester /home/tester "$rt" && chmod 700 "$rt"
exec runuser -u tester -- env HOME=/home/tester XDG_RUNTIME_DIR="$rt" \
  sh -c 'dbus-run-session -- python3 /home/tester/in_shell.py "$0" 2>/tmp/session.log' "$uuid"
