#!/usr/bin/env bash
# Puts the helper scripts and the systemd unit in place from /opt/usb-buddy-src (install.sh and every update run it).
set -euo pipefail
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
install -d -m 755 /usr/local/lib/usb-buddy /var/lib/usb-buddy/update /etc/usb-buddy
# New copies moved into place, not rewritten: bash may still be reading the running ones
for f in usb-buddy-update usb-buddy-updater; do
  install -m 755 "$D/$f" "/usr/local/bin/$f.new" && mv -f "/usr/local/bin/$f.new" "/usr/local/bin/$f"
done
install -m 755 "$D/usb-buddy-git" /usr/local/lib/usb-buddy/git
install -m 755 "$D/askpass" /usr/local/lib/usb-buddy/askpass
install -m 755 "$D/rollback.sh" /usr/local/bin/usb-buddy-rollback
install -m 644 "$D/usb-buddy.service" /etc/systemd/system/usb-buddy.service
systemctl daemon-reload
