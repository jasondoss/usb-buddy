# 🔌 USB Buddy

A small web page for the USB drives plugged into Picard. Plug a drive in and it shows up: model, serial, size,
SMART health (when the USB adapter passes it through), and every partition with its filesystem, label and
used/free space. Click to mount (read-only by default), browse what's on it, unmount or eject. No more guessing
which `/dev/sdX` is which.

Open it at **http://10.0.7.21:8099** (Picard's address; the installer prints the real one).

## What it does

- **Lists USB drives as they come and go**, with a little party when one is plugged in and a wave goodbye when you eject it.
- **Mount** a partition under `/srv/<name>`: **read-only** by default (journals aren't even replayed), or **read-write** if you ask.
  The name is the drive's nickname (✏️) if you gave it one, else its label (or UUID). A drive with several partitions gets
  `<nickname>` for the first and `<nickname>-<label or partN>` for the rest. The files LXC already shares `/srv`, so a
  mounted drive shows up in the share as `/srv/files/<name>`.
- **Rename a mounted drive and its folder moves too**: if nothing is using it, it's unmounted and mounted again at the new
  name (same read-only/read-write). If something is (Samba, a shell sitting in it), it stays put and moves on its next mount.
- **Browse** a mounted drive in the page: sort by name, size or date, filter, open or download files, and
  "How big is this folder, really?".
- **Unmount** refuses if anything still has a file or folder open on the drive, and shows you who: the process, and
  whether it's on Picard or in a container. Samba in the files LXC gets called out by name.
- **Eject** unmounts every partition, flushes and powers the drive down. Then it's safe to unplug.
- **Odd disks are shown, not mounted**: Linux RAID members (old UniFi/UDM disks), ZFS pool members, LVM disks (with a warning
  if the volume group is called `pve` like Picard's own), LUKS, BitLocker, swap, blank partitions. Where it helps there's a
  **Show commands** button with the read-only commands to peek at it yourself.
- **Drive history (📒)**: every USB drive it has met, how many times, and when last seen. Give each one a nickname and a note
  ("old UDM disk, nothing worth keeping") and you'll know which keys in the drawer you've already been through.
- **Auto-mount, per partition**: the dropdown on a partition can say "Auto-mount read-only/read-write" and it will mount every
  time that drive comes back. Everything else just shows up and waits for you.
- If a drive gets **yanked out while mounted**, it cleans up the dead mount and gives you a hard time about it: the screen
  flashes red and a big angry face stays up (even after a reload, in every open tab) until you apologize. It also keeps
  a "days without a yank" score.
- **Updates itself from GitHub** (⚙ → Updates), like YT Buddy and Fiscus, once it's installed from a GitHub repo.

- **Format (🧹)** wipes a USB drive and gives it one fresh partition: **exFAT** (the default: Windows, Mac and Linux, big
  files fine), **FAT32** (old gear, 4 GB per file max), **NTFS** or **ext4**. You can give it a new name at the same time (it
  becomes the nickname, the folder and the volume label) and have it mounted read-write when it's done. The Format button
  stays grey until you **type the drive's current name exactly** (no pasting). It unmounts the drive first (on Picard and in
  the files LXC), stops if anything still has it open, and refuses outright on internal disks, Picard's own system disk,
  anything mounted outside `/srv`, swap, RAID/LVM members and disks in an imported ZFS pool. Drives up to 2 TB get an MBR
  partition table (friendliest for old gear), bigger ones GPT. exFAT and NTFS need `exfatprogs` and `ntfs-3g` on Picard;
  if one is missing, the dialog shows the `apt install` line.

What it won't do (on purpose): repartition into several partitions, assemble RAID sets, import ZFS pools or activate LVM.

## How it's built

One small Python program (standard library only, nothing to `pip install`) running as a systemd service **on the Picard
host**. It has to live on the host: an unprivileged LXC can't see or mount host disks. Putting the page in the LXC would
still need a root helper on the host, so it's one service instead of two, and the files LXC needs no changes at all.

It listens only on Picard's LAN address (not on any other network Picard joins later). It replaces the udev auto-mount
from Dec 11: the installer switches that rule off (and keeps it), and `usb-buddy-rollback` puts it back.

## Install on Picard

On Picard, as root:

    curl -fsSL https://raw.githubusercontent.com/jasondoss/usb-buddy/main/deploy/install.sh | bash

Then open the address it prints (http://10.0.7.21:8099). Running the same line again is safe; it just updates.

If you ever make the repo private, put a read-only GitHub token on Picard first (fine-grained, just that repo,
Contents: read-only) and fetch the installer with it. Updates use the same token file:

    install -d -m 700 /etc/usb-buddy && nano /etc/usb-buddy/token     # paste the token, save
    curl -fsSL -H "Authorization: token $(cat /etc/usb-buddy/token)" \
      https://raw.githubusercontent.com/jasondoss/usb-buddy/main/deploy/install.sh | bash

No GitHub at all? Copy the folder (or `usb-buddy.tar.gz`) to Picard and run `bash usb-buddy/deploy/install.sh` from it.
In-app updates stay off that way, because it isn't a git checkout.

### The files LXC

Nothing to install. Check it sees the mounts after you mount something:

    pct exec 102 -- ls /srv/files

## After installing: the drives that are already mounted

Drives the old auto-mount mounted (`/srv/PVE-JUNK`, `/srv/USB128`, `/srv/s256`, `/srv/E71F-EF8E`) stay mounted and show up in
the page, where you can unmount them. Nothing gets mounted on its own any more, so for drives you want back after a reboot
or replug (your OneDrive copy on `s256`, say), pick **Auto-mount read-write** in that partition's dropdown.

## Settings

`/etc/usb-buddy/env` (updates never touch it). After a change: `systemctl restart usb-buddy`

| Setting | Default | |
|---|---|---|
| `USBBUDDY_BIND` | Picard's LAN IP | address to listen on |
| `USBBUDDY_PORT` | 8099 | |
| `USBBUDDY_ROOT` | /srv | where drives get mounted |
| `USBBUDDY_LXC_PATH` | /srv/files | where that folder shows up in the files LXC (only for display) |
| `USBBUDDY_UID` / `USBBUDDY_GID` | 100000 | owner for FAT/exFAT/NTFS files (root inside the unprivileged LXC) |
| `USBBUDDY_PASSWORD` | (none) | set it to require a password (any user name) |

If the Proxmox firewall is on for Picard, allow TCP 8099 from your Secure network (Datacenter → Picard → Firewall).

## Updating

- In the app: ⚙ → Updates → **Update now** (it also checks once a day and puts a dot on ⚙ when there's something new).
- On Picard: `usb-buddy-update`

If the new version won't compile or start, it goes back to the one before by itself.

## Going back to the old auto-mount

    usb-buddy-rollback            # stops USB Buddy, restores /etc/udev/rules.d/99-usb-automount.rules
    usb-buddy-rollback --purge    # same, and deletes USB Buddy's files, settings and notes

Mounted drives stay mounted. To have the old rule mount drives that are plugged in right now:

    udevadm trigger --action=add --subsystem-match=block --property-match=ID_BUS=usb

## Where things live (on Picard)

| Path | What |
|---|---|
| `/opt/usb-buddy-src` | the app |
| `/etc/usb-buddy/env` | your settings (and `token`, if the repo is private) |
| `/var/lib/usb-buddy/drives.json` | nicknames, notes, drive history, auto-mount choices |
| `/var/lib/usb-buddy/update/` | update status and last update log |
| `/etc/systemd/system/usb-buddy.service` | the service (`journalctl -u usb-buddy -f` for logs) |

## Notes

- Filesystems mounted: FAT32, exFAT, NTFS (kernel `ntfs3`), ext2/3/4, XFS, Btrfs, F2FS, HFS+, ISO/UDF (read-only).
- NTFS that Windows left "dirty" (Fast Startup or hibernate) won't mount read-write; read-only works.
- Linux filesystems keep their own owners, so in the files LXC some files may show as `nobody`. Reading usually still works.
- Read-only ext4 and XFS are mounted with `noload`/`norecovery`, so even a dirty journal isn't written to.
- SMART needs an adapter that passes it through; cheap ones often don't, and the page says "SMART unavailable".
- The service runs as root without mount sandboxing on purpose: its mounts have to land where the LXC can see them.
