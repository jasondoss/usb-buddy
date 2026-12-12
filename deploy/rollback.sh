#!/usr/bin/env bash
# Turn USB Buddy off and bring back the udev auto-mount from before (as root):
#   usb-buddy-rollback            stops USB Buddy, keeps its files and notes
#   usb-buddy-rollback --purge    also deletes USB Buddy's files, settings and notes
# Drives that are mounted right now stay mounted either way.
set -euo pipefail
RULE=/etc/udev/rules.d/99-usb-automount.rules
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
systemctl disable --now usb-buddy 2>/dev/null || true
systemctl stop usb-buddy-updater 2>/dev/null || true
rm -f /etc/systemd/system/usb-buddy.service
systemctl daemon-reload
if [ -f "$RULE.disabled-by-usb-buddy" ]; then
  mv -f "$RULE.disabled-by-usb-buddy" "$RULE"
  udevadm control --reload
  echo "==> Old auto-mount rule is back: $RULE"
  echo "    To auto-mount drives that are already plugged in:"
  echo "    udevadm trigger --action=add --subsystem-match=block --property-match=ID_BUS=usb"
else
  echo "==> No saved auto-mount rule to bring back (USB Buddy didn't find one at install)."
fi
if [ "${1-}" = --purge ]; then
  rm -rf /opt/usb-buddy-src /var/lib/usb-buddy /etc/usb-buddy /usr/local/lib/usb-buddy
  rm -f /usr/local/bin/usb-buddy-update /usr/local/bin/usb-buddy-updater /usr/local/bin/usb-buddy-rollback
  echo "==> USB Buddy removed."
else
  echo "==> USB Buddy is off. Its files are still in /opt/usb-buddy-src; run deploy/install.sh to turn it back on."
fi
