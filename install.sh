#!/bin/sh
# Installs the files. Never edits PAM, Cockpit, Authelia or nginx settings.
set -eu
[ "$(id -u)" = 0 ] || { echo "Run this as root." >&2; exit 1; }
cd "$(dirname "$0")"

if ! getent passwd cockpit-authelia >/dev/null; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin cockpit-authelia
fi
# The group that nginx runs as: www-data on Debian and Ubuntu, nginx on Fedora and RHEL.
web_group=${WEB_GROUP:-}
for group in www-data nginx http; do
    if [ -z "$web_group" ] && getent group "$group" >/dev/null; then web_group=$group; fi
done
if [ -z "$web_group" ] || ! getent group "$web_group" >/dev/null; then
    echo "Web server group not found. Install nginx first, or set WEB_GROUP." >&2
    exit 1
fi

install -d -m 0755 /usr/local/libexec/cockpit-authelia
install -m 0755 bin/helper bin/bearer bin/pam-check /usr/local/libexec/cockpit-authelia/
install -d -m 0750 -o root -g cockpit-authelia /etc/cockpit-authelia
if [ ! -e /etc/cockpit-authelia/config.ini ]; then
    install -m 0640 -o root -g cockpit-authelia config/config.ini.example /etc/cockpit-authelia/config.ini
fi
install -m 0644 config/cockpit-authelia.service /etc/systemd/system/
sed "s/@WEB_GROUP@/$web_group/" config/cockpit-authelia.socket > /etc/systemd/system/cockpit-authelia.socket
chmod 0644 /etc/systemd/system/cockpit-authelia.socket
systemctl daemon-reload
echo "Installed. Next: edit /etc/cockpit-authelia/config.ini (README.md, step 3)."
