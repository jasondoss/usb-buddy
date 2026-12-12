#!/usr/bin/env bash
# Install (or reinstall) USB Buddy on a Proxmox host, as root. Safe to run again. Two ways:
#   From GitHub:          curl -fsSL https://raw.githubusercontent.com/jasondoss/usb-buddy/main/deploy/install.sh | bash
#   From a copied folder: bash /root/usb-buddy/deploy/install.sh
# Optional settings (environment variables, first install only): USBBUDDY_PORT (default 8099), USBBUDDY_BIND
# (default: this host's main IP), REPO, BRANCH.
set -euo pipefail
REPO="${REPO:-jasondoss/usb-buddy}"
BRANCH="${BRANCH:-main}"
SRC=/opt/usb-buddy-src
RULE=/etc/udev/rules.d/99-usb-automount.rules
say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "Run as root."; exit 1; }
for c in python3 lsblk udevadm mount umount nsenter; do
  command -v "$c" >/dev/null || { echo "Missing $c"; exit 1; }
done
command -v smartctl >/dev/null || { say "Installing smartmontools (for drive health)"; apt-get install -y -qq smartmontools >/dev/null || true; }

# Where did this script come from: a copied folder, or a pipe from GitHub?
HERE=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  [ -f "$HERE/usb_buddy.py" ] || HERE=""
fi

if [ -n "$HERE" ] && [ "$HERE" != "$SRC" ]; then
  say "Copying USB Buddy from $HERE"
  rm -rf "$SRC.new"
  cp -a "$HERE" "$SRC.new"
  rm -rf "$SRC"
  mv "$SRC.new" "$SRC"
elif [ -z "$HERE" ]; then
  command -v git >/dev/null || { say "Installing git"; apt-get update -qq && apt-get install -y -qq git >/dev/null; }
  say "Getting USB Buddy from GitHub ($REPO, $BRANCH)"
  gitc=(git)
  if [ -s /etc/usb-buddy/token ]; then     # private repo: read-only token, never written into git's config
    ap="$(mktemp)"; trap 'rm -f "$ap"' EXIT
    printf '#!/bin/sh\ncase "$1" in Username*) echo x-access-token ;; *) tr -d "\\r\\n" < /etc/usb-buddy/token ;; esac\n' > "$ap"
    chmod 700 "$ap"
    export GIT_ASKPASS="$ap" GIT_TERMINAL_PROMPT=0
    gitc=(git -c credential.helper=)
  fi
  if [ -d "$SRC/.git" ]; then
    "${gitc[@]}" -C "$SRC" fetch -q origin "$BRANCH" && git -C "$SRC" checkout -q "$BRANCH" && git -C "$SRC" merge -q --ff-only "origin/$BRANCH"
  else
    rm -rf "$SRC"
    "${gitc[@]}" clone -q --branch "$BRANCH" "https://github.com/${REPO}.git" "$SRC"
  fi
fi
chown -R root:root "$SRC"
python3 -I -m py_compile "$SRC/usb_buddy.py"

install -d -m 755 /etc/usb-buddy
if [ ! -f /etc/usb-buddy/env ]; then
  ip="${USBBUDDY_BIND:-$( (ip -4 route get 1.1.1.1 2>/dev/null || true) | sed -n 's/.* src \([0-9.]*\).*/\1/p')}"
  [ -n "$ip" ] || ip="$( (hostname -I 2>/dev/null || true) | awk '{print $1}')"
  [ -n "$ip" ] || { echo "Couldn't work out this host's IP. Run again with USBBUDDY_BIND=<ip>."; exit 1; }
  cat > /etc/usb-buddy/env <<ENV
# USB Buddy settings (updates never touch this file). After a change: systemctl restart usb-buddy
# Which address to listen on. This host's LAN IP keeps it off any other network the host is on.
USBBUDDY_BIND=$ip
USBBUDDY_PORT=${USBBUDDY_PORT:-8099}
# Where drives get mounted, and where that folder shows up inside the files LXC
USBBUDDY_ROOT=/srv
USBBUDDY_LXC_PATH=/srv/files
# Owner for FAT/exFAT/NTFS files: 100000 is root inside an unprivileged LXC
USBBUDDY_UID=100000
USBBUDDY_GID=100000
# Set a password to ask for one (any user name works):
#USBBUDDY_PASSWORD=
ENV
  chmod 600 /etc/usb-buddy/env
fi

if [ -f "$RULE" ]; then
  say "Turning off the old udev auto-mount rule (kept as $RULE.disabled-by-usb-buddy)"
  mv -f "$RULE" "$RULE.disabled-by-usb-buddy"
  udevadm control --reload
fi

say "Installing the service"
bash "$SRC/deploy/install-files.sh"
systemctl enable usb-buddy >/dev/null 2>&1
systemctl restart usb-buddy
sleep 2
if ! systemctl is-active --quiet usb-buddy; then
  journalctl -u usb-buddy -n 30 --no-pager
  echo "xx USB Buddy didn't start (output above)."
  exit 1
fi
. /etc/usb-buddy/env
say "USB Buddy is running: http://${USBBUDDY_BIND}:${USBBUDDY_PORT}"
if [ -d "$SRC/.git" ]; then upd="⚙ → Updates in the app, or: usb-buddy-update"; else upd="reinstall from a newer folder (no GitHub checkout yet)"; fi
cat <<DONE
   Updates:   $upd
   Settings:  /etc/usb-buddy/env, then: systemctl restart usb-buddy
   Logs:      journalctl -u usb-buddy -f
   Notes:     /var/lib/usb-buddy/drives.json (nicknames, notes, auto-mount choices)
   Undo:      usb-buddy-rollback   (brings back the old udev auto-mount)
DONE
